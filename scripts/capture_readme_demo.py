"""Run the README demonstrations through the real CLI and record every command with its output.

Uses a fresh store (``.demo_home``, git-ignored) so no other experiment data appears. Output:
``docs/assets/captures/cli_demo.json`` (commands + raw JSON envelopes, with local paths and PCI
addresses redacted) and ``.demo_home/terrain_u0.bin`` (the GPU-computed heightmap, used by
``scripts/render_readme_assets.py``). Runs on WARP and hw:0 only, within the normal safety policy.

    uv run python scripts/capture_readme_demo.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = REPO / ".demo_home"
OUT = REPO / "docs" / "assets" / "captures" / "cli_demo.json"


def sanitize(text: str) -> str:
    for p in {str(HOME), str(REPO), str(Path.home())}:
        text = text.replace(p, "<repo>" if p == str(REPO) else ("<home>" if p == str(Path.home()) else ".demo_home"))
        text = text.replace(p.replace("\\", "\\\\"), "<repo>" if p == str(REPO) else ("<home>" if p == str(Path.home()) else ".demo_home"))
    return re.sub(r"\b[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]\b", "pci-redacted", text)


def run(steps: list, label: str, *args: str, home: Path = HOME) -> dict:
    argv = ["uv", "run", "shaderlab", *args]
    env = dict(os.environ, SHADERLAB_HOME=str(home))
    p = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8")
    out = p.stdout.strip()
    steps.append({"label": label, "cmd": sanitize("shaderlab " + " ".join(args)), "exit": p.returncode, "output": sanitize(out)})
    env_ = json.loads(out)
    print(f"{label:>28}: {env_.get('verdict') or env_.get('status')}  {env_.get('summary', '')[:90]}")
    return env_


def main() -> None:
    if HOME.exists():
        shutil.rmtree(HOME)
    HOME.mkdir()
    subprocess.run([sys.executable, str(REPO / "examples/terrain/make_terrain_case.py")], check=True)
    subprocess.run([sys.executable, str(REPO / "examples/terrain/make_terrain_case.py"), "--inject-mismatch", "20000"], check=True)
    s: list = []
    run(s, "capabilities", "get_capabilities")
    # 1. Generated program with an independent reference interpreter.
    tc = run(s, "generate", "generate_test_case", "--seed", "7")["obs"]["testcase_id"]
    run(s, "quickstart (warp)", "execute_test_case", "--testcase-id", tc, "--adapter", "warp")
    run(s, "execute (hw:0)", "execute_test_case", "--testcase-id", tc, "--iterations", "3")
    run(s, "differential", "run_differential_test", "--testcase-id", tc)
    # 2. Terrain workload: agent-written shader, independent Python oracle. WARP first (enforced).
    tt = run(s, "create terrain", "create_test_case", "--testcase", "@examples/terrain/terrain_case.json")["obs"]["testcase_id"]
    run(s, "terrain on hw:0 first", "execute_test_case", "--testcase-id", tt)
    run(s, "terrain (warp)", "execute_test_case", "--testcase-id", tt, "--adapter", "warp", "--iterations", "2")
    hw = run(s, "terrain (hw:0)", "execute_test_case", "--testcase-id", tt, "--iterations", "3", "--mode", "standard")
    run(s, "terrain differential", "run_differential_test", "--testcase-id", tt)
    # 3. SYNTHETIC mismatch: one expected value deliberately wrong.
    tm = run(s, "create synthetic", "create_test_case", "--testcase", "@examples/terrain/terrain_synthetic_mismatch.json")["obs"]["testcase_id"]
    mm = run(s, "synthetic (warp)", "execute_test_case", "--testcase-id", tm, "--adapter", "warp")
    run(s, "mismatch detail", "get_run", "--run-id", mm["op"], "--section", "mismatches", "--limit", "4")
    # 4. Evidence: experiment, hypothesis, result, reproducer, replay.
    exp = run(s, "start experiment", "start_experiment", "--title", "terrain heightmap: GPU vs Python oracle",
              "--question", "Does the integer value-noise shader match the Python model on hw:0 and WARP?")["obs"]["experiment_id"]
    hyp = run(s, "hypothesis", "record_hypothesis", "--experiment-id", exp,
              "--statement", "hw:0 and WARP produce the Python heightmap exactly")["obs"]["hypothesis_id"]
    d = run(s, "differential (linked)", "run_differential_test", "--testcase-id", tt, "--experiment-id", exp)
    run(s, "record result", "record_result", "--hypothesis-id", hyp, "--status", "supported", "--run-ids", json.dumps([d["op"]]),
        "--note", "3 configs agree with the Python oracle on 65536 lanes")
    bundle = run(s, "export reproducer", "export_reproducer", "--run-id", d["op"])["obs"]["path"]
    # A second, empty store replays the bundle: nothing is shared except the bundle file.
    run(s, "reproduce (fresh store)", "reproduce_run", "--bundle", bundle, home=HOME / "replica")
    run(s, "recall", "find_related_experiments", "--query", "terrain heightmap")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"captured_with": "scripts/capture_readme_demo.py", "steps": s}, indent=1, ensure_ascii=False),
                   encoding="utf-8")
    # The GPU output buffer of the hw:0 terrain run, for the heightmap image.
    sys.path.insert(0, str(REPO / "src"))
    from shaderlab.api import ShaderLab

    lab = ShaderLab(home=HOME)
    try:
        rec = lab.store.get_run(hw["op"])
        (HOME / "terrain_u0.bin").write_bytes(lab.store.get_bytes(rec["outputs"]["u0"]))
    finally:
        lab.close()
    print(f"wrote {OUT.relative_to(REPO)} ({len(s)} steps)")


if __name__ == "__main__":
    main()
