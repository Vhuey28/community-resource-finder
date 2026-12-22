import os
import sys
from pathlib import Path

os.environ.setdefault("HARVESTER_ENABLED", "0")

# Make the project root (where app.py lives) importable when pytest runs
# from any directory, locally and in CI.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
