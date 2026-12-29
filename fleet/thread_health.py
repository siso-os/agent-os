#!/usr/bin/env python3
"""Backwards-compatible re-export and CLI wrapper for fleet/tools/fleet_watchdog/thread_health.py."""
import sys
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parent / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from fleet_watchdog import thread_health as _impl  # noqa: E402

if __name__ == "__main__":
    sys.exit(_impl.main())
sys.modules[__name__] = _impl
