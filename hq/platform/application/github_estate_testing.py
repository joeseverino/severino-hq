"""A commit's checks as the controller reports them, for a test or a seed."""

from typing import Any


def check_runs(**ended: str) -> list[dict[str, Any]]:
    """Each check by its name and what it came to, still running where ""."""

    return [
        {"name": name, "status": "completed" if came_to else "in_progress", "conclusion": came_to}
        for name, came_to in ended.items()
    ]
