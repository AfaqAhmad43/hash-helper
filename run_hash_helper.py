"""Launch Hash-Helper from a source checkout: ``python run_hash_helper.py``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from hash_helper.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
