import sys
from pathlib import Path

# Make ``skills`` and ``examples`` importable whether pytest runs from the repo root or here.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
