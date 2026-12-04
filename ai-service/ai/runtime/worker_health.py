"""Container readiness based on successful RuntimeWorker polls or lease renewals."""
from pathlib import Path
import sys
import time


def poll_is_recent(marker: Path, *, now: float) -> bool:
    try:
        age = now - marker.stat().st_mtime
    except OSError:
        return False
    return 0 <= age <= 45


if __name__ == "__main__":
    raise SystemExit(0 if len(sys.argv) == 2 and poll_is_recent(Path(sys.argv[1]), now=time.time()) else 1)
