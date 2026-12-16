"""For tests about something other than repository trust: approve every registered repository's current command
surface, exactly as the operator would with `esc-exec trust <repository>` (esc_exec.trust). Call it once the
repository's content is final, right before submitting the task."""
from pathlib import Path

from esc_exec.registry import read_registry
from esc_exec.trust import approve, command_surface


def approve_all(registry: Path) -> None:
    for repository_id, route in (read_registry(registry).get("repositories") or {}).items():
        repository = Path(route["path"])
        try:
            approve(registry, repository_id, repository, command_surface(repository))
        except (OSError, ValueError, KeyError):
            continue  # no manifest yet: nothing of it can run, and the test is not about that
