"""Conformance setup for the AWS provider: reuses the engine repository's suite
helpers (``adapter``, ``ownership``…) from the sibling checkout ``../buldoz``
(or ``BULDOZ_REPO``), at the commit pinned in ``BULDOZ_REV``."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "conformance" / "fixtures"
BULDOZ_REPO = Path(os.environ.get("BULDOZ_REPO", ROOT.parent / "buldoz")).resolve()

_suite = BULDOZ_REPO / "conformance"
if not (_suite / "adapter.py").is_file():
    raise RuntimeError(f"engine conformance helpers not found in {_suite}: check out buldoz next to this "
                       "repository or set BULDOZ_REPO")
sys.path.insert(0, str(_suite))
