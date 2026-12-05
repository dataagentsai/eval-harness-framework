"""Write the content packs under packs/ from the definitions.

.venv/bin/python scripts/build_packs.py          # write
.venv/bin/python scripts/build_packs.py --check  # exit 1 if any file is stale
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from evalharness.packs import build

PACKS = Path(__file__).resolve().parent.parent / "packs"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    stale = []
    for rel, text in build().items():
        path = PACKS / rel
        if a.check:
            if not path.exists() or path.read_text() != text:
                stale.append(rel)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        print(f"wrote packs/{rel}")
    if stale:
        print("stale: " + ", ".join(stale) + " (run scripts/build_packs.py)")
        sys.exit(1)


if __name__ == "__main__":
    main()
