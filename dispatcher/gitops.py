"""Fixed Git operations and path validation; never invokes a shell."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tarfile

from .db import Error, digest, require, uid


def inside(path, root):
    return path == root or root in path.parents


def git(path, *args, check=True):
    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull,
                             "-c", "protocol.file.allow=never", "-C", str(path), *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=30)
    if check and result.returncode:
        raise Error("git operation rejected: " + result.stderr.decode("utf-8", "replace").strip())
    return result.stdout.decode("utf-8", "surrogateescape").strip() if check else result


def commit(path, ref):
    require(isinstance(ref, str) and ref and not ref.startswith("-"), "invalid commit reference")
    return git(path, "rev-parse", "--verify", ref + "^{commit}")


def clean(path):
    require(not git(path, "status", "--porcelain=v1", "--untracked-files=all"), "worktree is dirty")


def ancestor(path, base, head):
    require(git(path, "merge-base", "--is-ancestor", base, head, check=False).returncode == 0,
            "candidate does not descend from required commit")


def safe_relative(path, text):
    require(isinstance(text, str) and text and not Path(text).is_absolute(), "expected relative file path")
    target = path / text
    require(".." not in Path(text).parts and inside(target.resolve(), path.resolve()), "file path escapes worktree")
    current = target
    while current != path:
        require(not current.is_symlink() and not current.is_junction(), "symlink/junction in protected file path")
        current = current.parent
    return target


def validate_test_configs(path, config):
    """Check every explicitly declared test config; never choose a fallback."""
    for name in config["test_configs"]:
        p = safe_relative(path, name)
        require(p.exists(), f"missing test configuration: {name}")
        require(stat.S_ISREG(p.lstat().st_mode), f"test configuration must be a regular file: {name}")


def fingerprint(path, config):
    validate_test_configs(path, config)
    items = {}
    for name in sorted(set(config["test_configs"] + config.get("lock_files", []))):
        p = safe_relative(path, name)
        require(not p.exists() or p.is_file(), "fingerprint entry must be a file")
        items[name] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
    return items


def validate_worktree(config, directory, path):
    p = Path(path).absolute()
    resolved = p.resolve()
    roots = [Path(x).resolve() for x in config["allowed_roots"]]
    require(any(inside(resolved, r) and resolved != r for r in roots), "worktree outside allowed roots")
    repo = Path(config["repo"])
    require(not inside(resolved, repo) and not inside(repo, resolved), "task worktree overlaps main repository")
    require(not inside(directory, resolved) and not inside(resolved, directory), "worktree overlaps shared state")
    # Reject aliases even when their resolved destination is inside the whitelist.
    current = p
    while current != current.parent:
        require(not current.is_symlink() and not current.is_junction(), "symlink/junction in worktree path")
        current = current.parent
    require(str(resolved) == str(p), "worktree path must be canonical")
    return resolved


def ensure_worktree(config, path, base):
    if path.exists():
        require((path / ".git").is_file(), "existing directory is not a linked worktree")
        common = Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        expected = Path(git(config["repo"], "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        require(common == expected, "worktree belongs to another repository")
        require(Path(git(path, "rev-parse", "--show-toplevel")).resolve() == path, "invalid worktree root")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        git(config["repo"], "worktree", "add", "--detach", str(path), base)


def archive_reset(path, directory, task, run, target):
    # Snapshot all contents (including ignored files) before any destructive reset.
    # No dereferencing: a link itself is archived, never its external destination.
    archive_dir = directory / "archives" / task / run
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive = archive_dir / (uid() + ".tar")
    try:
        with tarfile.open(archive, "w", dereference=False) as tar:
            def add(entry, relative):
                require(not entry.is_junction(), "cannot archive Windows junction safely")
                tar.add(entry, arcname=relative, recursive=False)
                if entry.is_dir() and not entry.is_symlink():
                    for child in entry.iterdir():
                        add(child, str(Path(relative) / child.name))
            for entry in path.iterdir():
                if entry.name != ".git":
                    add(entry, entry.name)
        # Preserve the staged/unstaged patch and metadata separately in the tar.
        patch = subprocess.run(["git", "-C", str(path), "diff", "--binary", "HEAD"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30).stdout
        patch_file = archive.with_suffix(".patch")
        patch_file.write_bytes(patch)
        metadata = archive.with_suffix(".json")
        metadata.write_text(json.dumps({"head": commit(path, "HEAD"), "target": target,
                                       "status": git(path, "status", "--porcelain=v1")}), encoding="utf-8")
        with archive.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
        raise Error(f"archive failed; worktree was not reset: {exc}") from exc
    # Avoid redirecting reset through a branch changed by an executor.
    git(path, "checkout", "--detach", "--force", target)
    git(path, "reset", "--hard", target)
    git(path, "clean", "-ffdqx")
    return {"archive": str(archive.relative_to(directory)), "sha256": sha,
            "patch_sha256": hashlib.sha256(patch).hexdigest()}
