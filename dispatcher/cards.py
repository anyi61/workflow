"""Strict task-card shape, stable criterion identifiers, explicit verification."""

from .db import require

SECTIONS = ("main_path", "boundaries", "non_goals")
VAGUE = ("美观", "合理", "高性能", "优雅")


def validate(card, config, requirement_ids):
    require(isinstance(card, dict), "card must be an object")
    for field in ("title", "task_type"):
        require(isinstance(card.get(field), str) and card[field].strip(), f"missing {field}")
    require(isinstance(card.get("dependencies", []), list), "dependencies must be a list")
    require(all(isinstance(x, str) and x for x in card.get("dependencies", [])), "invalid dependency")
    require(isinstance(card.get("acceptance"), dict), "missing acceptance object")
    ids = set()
    for section in SECTIONS:
        rows = card["acceptance"].get(section)
        require(isinstance(rows, list) and rows, f"missing/nonempty acceptance.{section}")
        for row in rows:
            require(isinstance(row, dict), "criterion must be an object")
            for field in ("id", "text"):
                require(isinstance(row.get(field), str) and row[field].strip(), f"missing criterion {field}")
            require(row["id"] not in ids, "duplicate criterion id")
            ids.add(row["id"])
            require(not any(word in row["text"] for word in VAGUE), "vague acceptance wording")
            reqs = row.get("requirement_ids")
            require(isinstance(reqs, list) and reqs and all(isinstance(x, str) and x in requirement_ids for x in reqs),
                    "criterion needs registered requirement ids")
            v = row.get("verification")
            require(isinstance(v, dict) and v.get("method") in ("program", "ai_review", "human"),
                    "invalid/missing verification method")
            require(isinstance(v.get("details"), str) and v["details"].strip(), "missing verification details")
            if v["method"] == "program":
                require(v.get("check_id") in config["checks"], "unknown fixed check_id")


def criteria(card):
    return {row["id"]: (section, row) for section in SECTIONS for row in card["acceptance"][section]}
