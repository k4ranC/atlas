"""Desktop control, dispatched to the platform that can actually do it.

Windows and macOS share almost nothing here -- windows, launching, clipboard and screen
geometry are different APIs entirely -- so each has its own module and this picks one. Both
expose the same names, so the rest of Atlas never asks which machine it is on.

Module-level __getattr__ forwards every lookup, so the two implementations can add helpers
without this file needing to know about them.
"""
from __future__ import annotations
import sys

if sys.platform == "darwin":
    from . import desktop_mac as _impl
else:
    from . import desktop_win as _impl

PLATFORM = "mac" if sys.platform == "darwin" else "windows"


def __getattr__(name: str):
    return getattr(_impl, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_impl)))
