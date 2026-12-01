"""Shim: the scanner lives in `hyxlab.blockscan` (same arguments).

hyxrestration-stable/.venv/bin/python scripts/blockscan.py FILE [FIRST [LAST]]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyxlab.blockscan import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
