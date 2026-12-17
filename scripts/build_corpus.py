"""Regenerate the public synthetic corpus deterministically (corpus/generated/*.json).

    uv run python scripts/build_corpus.py

Generated cases are a pure function of (generator version, seed, params); rerunning
this script must produce byte-identical files.
"""

from __future__ import annotations

import json
from pathlib import Path

from shaderlab.gen_uint import make_testcase

ROOT = Path(__file__).resolve().parents[1] / "corpus" / "generated"
SPECS = [  # (seed, ops, threads, branchy)
    *[(seed, 16, 256, True) for seed in range(8)],
    (100, 48, 256, True),
    (101, 8, 64, False),
]


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    for seed, ops, threads, branchy in SPECS:
        tc = make_testcase(seed, ops, threads, 64, branchy)
        tc["origin"]["corpus"] = True
        path = ROOT / f"uint_expr_s{seed:04d}_ops{ops}.json"
        path.write_text(json.dumps(tc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(path.relative_to(ROOT.parents[1]))


if __name__ == "__main__":
    main()
