"""Freigabe der Musterlösung für Studenten (Task.solution_release)."""
from typing import Optional

from services.timeutil import deadline_expired

SOLUTION_RELEASE_MODES = ("never", "closed", "always")


def solution_release_value(value: Optional[str]) -> str:
    """Unbekannte/leere Werte → 'never' (sicherer Default)."""
    return value if value in SOLUTION_RELEASE_MODES else "never"


def solution_released(task, attempts_used: int) -> bool:
    """Darf der Student die Musterlösung sehen?

    'closed': nicht mehr bearbeitbar = Deadline verstrichen ODER alle Versuche verbraucht.
    """
    if not task.model_solution or not task.model_solution.strip():
        return False
    mode = solution_release_value(task.solution_release)
    if mode == "always":
        return True
    if mode == "closed":
        return deadline_expired(task.deadline) or (
            bool(task.max_attempts) and attempts_used >= task.max_attempts)
    return False
