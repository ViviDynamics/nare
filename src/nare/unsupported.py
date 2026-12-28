"""The one refusal for a feature that needs a Unix system."""

from __future__ import annotations

import sys


def refuse_on_windows(feature: str) -> None:
    """Raise on Windows, before `feature` starts anything or takes a lock."""
    if sys.platform == "win32":
        raise ValueError(f"{feature} is not supported on Windows")
