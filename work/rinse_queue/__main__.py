"""Module entrypoint for `python3 -m work.rinse_queue`."""
from __future__ import annotations

from work.rinse_queue.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
