"""Lyfta muscle ids -> training muscle groups.

The Lyfta API gives an exercise's muscles only as numeric ids, with no endpoint
that names them. The names below were decoded from the exercise catalogue
(e.g. every lat pulldown targets 20, every triceps pushdown 44); ids we have not
seen in use fall into "other". Adjust here if Lyfta's app shows otherwise.
"""
from __future__ import annotations

import json
from typing import Any

# target-muscle id -> group used for weekly set counts
MUSCLE_GROUP: dict[int, str] = {
    24: "chest", 25: "chest",
    8: "front delts", 9: "side delts", 10: "rear delts",
    20: "lats", 19: "upper back", 37: "upper back", 38: "upper back", 41: "upper back", 42: "upper back",
    43: "upper back", 11: "lower back",
    4: "biceps", 5: "biceps", 6: "biceps", 44: "triceps",
    28: "abs", 22: "abs", 18: "abs",
    13: "glutes", 27: "quads", 17: "hamstrings", 12: "calves", 32: "calves",
    14: "hips", 15: "hips", 16: "hips", 3: "hips",
}

GROUP_ORDER = ["chest", "front delts", "side delts", "rear delts", "lats", "upper back", "lower back",
               "biceps", "triceps", "abs", "glutes", "quads", "hamstrings", "calves", "hips", "other"]
LEG_GROUPS = frozenset({"glutes", "quads", "hamstrings", "calves"})

# For the dashboard: which part of a session a group belongs to (3 categorical colours)
REGION = {"chest": "push", "front delts": "push", "side delts": "push", "triceps": "push",
          "lats": "pull", "upper back": "pull", "rear delts": "pull", "biceps": "pull", "lower back": "pull",
          "abs": "legs", "glutes": "legs", "quads": "legs", "hamstrings": "legs", "calves": "legs", "hips": "legs"}

# Recovery model: hours for one hard session's fatigue to fall to ~10 %.
# Bigger muscles and the ones running also loads take longer. Rough, not physiology.
RECOVERY_HOURS = {"quads": 72, "hamstrings": 72, "glutes": 72, "lower back": 72, "lats": 60, "upper back": 60,
                  "chest": 60, "front delts": 48, "side delts": 48, "rear delts": 48, "biceps": 48,
                  "triceps": 48, "calves": 48, "abs": 36, "hips": 48}


def id_list(value: Any) -> list[int]:
    """Lyfta sends '["2","5"]' (a JSON string), sometimes a real list."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    out = []
    for v in value or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


def groups_for(target_ids: Any) -> list[str]:
    """Distinct muscle groups an exercise trains as its target, in GROUP_ORDER."""
    found = {MUSCLE_GROUP.get(i, "other") for i in id_list(target_ids)}
    return [g for g in GROUP_ORDER if g in found]
