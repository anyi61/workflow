"""Detached supervisor; it alone owns and terminates executor/check process trees."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .db import Error, encode, event, one, require
from .lifecycle import Hub


class CleanupError(Error):
    """The next run must remain blocked until process cleanup is confirmed."""


class Tree:
    """POSIX session or Windows kill-on-close Job, assigned before child resumes."""

    def __init__(self):
        self.process = None
        self.job = None
        if os.name == "nt":
            from ctypes import wintypes as w
            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel.CreateJobObjectW.restype = w.HANDLE
            self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
            self.kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
            self.kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
            self.kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
            self.kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
            self.kernel.CloseHandle.argtypes = [w.HANDLE]

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(x, ctypes.c_uint64) for x in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                          "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class Extended(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            self.job = self.kernel.CreateJobObjectW(None, None)
            require(self.job, "CreateJobObject failed")
            if not self.kernel.SetInformationJobObject(self.job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self.kernel.CloseHandle(self.job)
                self.job = None
                raise Error("cannot configure Windows process job")

    def spawn(self, argv, cwd, env, output):
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW | 0x4} if os.name == "nt" else {"start_new_session": True}
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                        stdout=output, stderr=output, **kwargs)
        if os.name == "nt":
            if not self.kernel.AssignProcessToJobObject(self.job, int(self.process._handle)):
                self.process.kill()
                self.process.wait()
                raise Error("cannot assign child to Windows job; execution refused")
            # Resume suspended primary thread through documented thread APIs. The child
            # cannot spawn a descendant before assignment to its non-breakaway job.
            from ctypes import wintypes as w

            class ThreadEntry(ctypes.Structure):
                _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ThreadID", w.DWORD),
                            ("th32OwnerProcessID", w.DWORD), ("tpBasePri", w.LONG),
                            ("tpDeltaPri", w.LONG), ("dwFlags", w.DWORD)]

            self.kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
            self.kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
            self.kernel.Thread32First.argtypes = [w.HANDLE, ctypes.c_void_p]
            self.kernel.Thread32Next.argtypes = [w.HANDLE, ctypes.c_void_p]
            self.kernel.OpenThread.restype = w.HANDLE
            self.kernel.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
            self.kernel.ResumeThread.argtypes = [w.HANDLE]
            self.kernel.ResumeThread.restype = w.DWORD
            snapshot = self.kernel.CreateToolhelp32Snapshot(4, 0)
            require(snapshot != ctypes.c_void_p(-1).value, "thread enumeration failed")
            found = False
            try:
                entry = ThreadEntry()
                entry.dwSize = ctypes.sizeof(entry)
                ok = self.kernel.Thread32First(snapshot, ctypes.byref(entry))
                while ok:
                    if entry.th32OwnerProcessID == self.process.pid:
                        thread = self.kernel.OpenThread(2, False, entry.th32ThreadID)
                        require(thread, "OpenThread failed")
                        try:
                            require(self.kernel.ResumeThread(thread) != 0xFFFFFFFF, "ResumeThread failed")
                        finally:
                            self.kernel.CloseHandle(thread)
                        found = True
                        break
                    ok = self.kernel.Thread32Next(snapshot, ctypes.byref(entry))
                require(found, "suspended process primary thread not found")
            finally:
                self.kernel.CloseHandle(snapshot)
        return self.process

    def stop(self):
        if self.job:
            require(self.kernel.TerminateJobObject(self.job, 1), "TerminateJobObject failed; cleanup unconfirmed")
            # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION has four LARGE_INTEGERs + 4 DWORDs.
            data = ctypes.create_string_buffer(48)
            for _ in range(200):
                require(self.kernel.QueryInformationJobObject(self.job, 1, data, 48, None), "cannot confirm process job empty")
                active = ctypes.c_uint32.from_buffer(data, 40).value
                if active == 0:
                    break
                time.sleep(.01)
            else:
                raise Error("process job did not empty; cleanup unconfirmed")
            self.kernel.CloseHandle(self.job)
            self.job = None
        elif self.process and os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.process:
            self.process.wait(timeout=5)


def execute(hub, run, profile, name):
    tree = Tree()
    started = time.monotonic()
    log = hub.directory / "logs" / run / (name + ".log")
    result = None
    try:
        with log.open("wb") as output:
            with hub.ledger.tx() as db:
                r = one(db, "runs", run)
                if not hub._live(db, r):
                    return None
                t = one(db, "tasks", r["task_id"])
                env = os.environ.copy()
                env.update(AGENT_RUN_ID=run, AGENT_TASK_ID=t["id"],
                           AGENT_CONTEXT_PATH=str(log.parent / "context.json"), PYTHONDONTWRITEBYTECODE="1")
                proc = tree.spawn(profile["argv"], t["worktree"], env, output)
                db.execute("UPDATE runs SET child_pid=? WHERE id=?", (proc.pid, run))
                event(db, t["id"], run, "process_started", {"profile": name, "pid": proc.pid})
            while True:
                with hub.ledger.tx() as db:
                    r = one(db, "runs", run)
                    if not hub._live(db, r):
                        return None
                    if time.monotonic() - started >= profile["timeout"]:
                        hub._pause(db, r["task_id"], run, "command_timeout")
                        return None
                code = proc.poll()
                if code is not None:
                    result = {"profile": name, "exit_code": code, "log": str(log.relative_to(hub.directory)),
                              "elapsed": round(time.monotonic() - started, 3)}
                    return result
                time.sleep(.05)
    finally:
        try:
            tree.stop()
        except BaseException as exc:
            raise CleanupError(f"process cleanup unconfirmed: {exc}") from exc
        if result is not None:
            with log.open("rb") as stream:
                result["log_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        with hub.ledger.tx() as db:
            db.execute("UPDATE runs SET child_pid=NULL WHERE id=?", (run,))


def worker_main():
    root, project, run, token, executor = sys.argv[1:]
    hub = Hub(root, project)
    cleanup_safe = False
    authenticated = False
    try:
        with hub.ledger.tx() as db:
            r = one(db, "runs", run)
            require(r["token"] == token and not r["ready"], "invalid supervisor token or duplicate supervisor")
            authenticated = True
            cleanup_safe = True
            require(hub._live(db, r), "run revoked before worker startup")
            config = hub.config(db)
            task = r["task_id"]
            context = hub.build_context(task, run)
            (hub.directory / "logs" / run / "context.json").write_text(encode(context), encoding="utf-8")
            db.execute("UPDATE runs SET pid=?,ready=1 WHERE id=?", (os.getpid(), run))
        result = execute(hub, run, config["executors"][executor], "executor")
        with hub.ledger.tx() as db:
            r = one(db, "runs", run)
            if not hub._live(db, r):
                return
            if result is None or result["exit_code"]:
                hub._infra_failure(db, task, run, encode(result))
                return
            db.execute("UPDATE runs SET executor_done=1 WHERE id=?", (run,))
            event(db, task, run, "executor_finished", result)
        while True:
            with hub.ledger.tx() as db:
                r = one(db, "runs", run)
                if not hub._live(db, r):
                    break
                requested, key = r["verify_requested"], r["verify_key"]
            if requested:
                results = []
                for check_id, profile in config["checks"].items():
                    result = execute(hub, run, profile, "check-" + check_id)
                    if result is None:
                        break
                    results.append(result)
                else:
                    hub.finish_verify(run, key, {"passed": all(x["exit_code"] == 0 for x in results), "checks": results})
                with hub.ledger.tx() as db:
                    db.execute("UPDATE runs SET verify_requested=0 WHERE id=?", (run,))
            time.sleep(.05)
    except BaseException as exc:
        # An unconfirmed tree termination must never release the next attempt.
        cleanup_safe = authenticated and not isinstance(exc, CleanupError)
        if authenticated:
            with hub.ledger.tx() as db:
                r = one(db, "runs", run)
                if r["active"]:
                    hub._pause(db, r["task_id"], run, "supervisor_failure")
                event(db, r["task_id"], run, "supervisor_error", {"error": str(exc)}, True)
        raise
    finally:
        if cleanup_safe:
            with hub.ledger.tx() as db:
                db.execute("UPDATE runs SET cleanup=1 WHERE id=?", (run,))
                r = one(db, "runs", run)
                event(db, r["task_id"], run, "process_cleanup_confirmed")
