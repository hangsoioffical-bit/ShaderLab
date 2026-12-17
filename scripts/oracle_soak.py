"""Oracle/generator soak: many uint_expr seeds x differential configs, recorded as an experiment.

    uv run python scripts/oracle_soak.py --first 0 --count 40 --ops 24

Prints one JSON summary. Every run is persisted in the ShaderLab store (SHADERLAB_HOME
or ./.shaderlab) under a new experiment, so the result is traceable and reproducible.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter

from shaderlab.api import ShaderLab


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--first", type=int, default=0)
    ap.add_argument("--count", type=int, default=40)
    ap.add_argument("--ops", type=int, default=24)
    ap.add_argument("--threads", type=int, default=1024)
    args = ap.parse_args()

    lab = ShaderLab()
    t0 = time.perf_counter()
    exp = lab.start_experiment(
        title=f"oracle soak uint_expr seeds {args.first}..{args.first + args.count - 1} ops={args.ops}",
        question="Do hw:0 -O3, warp -O3 and hw:0 -O0 all agree with the reference interpreter on generated uint programs?",
    )["obs"]["experiment_id"]
    hyp = lab.record_hypothesis(experiment_id=exp, statement="All three configs match the oracle exactly for every seed.")["obs"]["hypothesis_id"]
    verdicts: Counter[str] = Counter()
    non_pass = []
    diff_ids = []
    for seed in range(args.first, args.first + args.count):
        tc = lab.generate_test_case(seed=seed, ops=args.ops, threads=args.threads)["obs"]["testcase_id"]
        d = lab.run_differential_test(testcase_id=tc, experiment_id=exp)
        verdicts[d.get("verdict", d["status"])] += 1
        diff_ids.append(d.get("op"))
        if d.get("verdict") != "agree_pass":
            non_pass.append({"seed": seed, "tc": tc, "diff": d.get("op"), "summary": d["summary"]})
    status = "supported" if not non_pass else "rejected"
    lab.record_result(hypothesis_id=hyp, status=status, run_ids=[i for i in diff_ids if i],
                      note=f"{verdicts}; non-pass: {[n['seed'] for n in non_pass]}")
    print(json.dumps({"experiment": exp, "hypothesis": hyp, "status": status, "verdicts": dict(verdicts),
                      "non_pass": non_pass, "seconds": round(time.perf_counter() - t0, 1)}, indent=1))
    lab.close()


if __name__ == "__main__":
    main()
