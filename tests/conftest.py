import sys
from pathlib import Path

# Make ``foundry_exec`` and ``tests.fakes`` importable whether pytest runs from the repo
# root or from here.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
