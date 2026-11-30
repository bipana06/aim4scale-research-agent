"""The local research app (FastAPI). Run from backend/: uvicorn app.main:app --reload

The pipeline steps live in backend/src as standalone scripts that import each other by
module name, so backend/src is put on the import path here, once, for the whole app.
"""

import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
