"""Run one ShaderLab CLI tool and append the call and its result to a session log (JSONL).

Used to record real agent sessions for the README: the agent calls ShaderLab through this
wrapper instead of `uv run shaderlab`, and can add a short note explaining its next step.

    uv run python scripts/agent_session_log.py --session NAME <tool> [args...]
    uv run python scripts/agent_session_log.py --session NAME --note "why I am doing this"
    uv run python scripts/agent_session_log.py --export NAME "Figure title" [@task.json]
        # task.json (optional): {"agent": "...", "task": "the exact task text the agent was given"}
        # writes docs/assets/captures/agent_session_NAME.json with local paths and PCI ids redacted

The store is `.demo_home/agent` (git-ignored); logs go to `.demo_home/sessions/NAME.jsonl`.
The tool's JSON output is printed unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = REPO / ".demo_home" / "agent"


def export(session: str, title: str, meta: dict | None = None) -> int:
    import re

    log = REPO / ".demo_home" / "sessions" / f"{session}.jsonl"
    out = REPO / "docs" / "assets" / "captures" / f"agent_session_{session}.json"

    def red(s: str) -> str:
        for p, r in ((str(REPO), "<repo>"), (str(Path.home()), "<home>")):
            s = s.replace(p, r).replace(p.replace("\\", "\\\\"), r)
        return re.sub(r"\b[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]\b", "pci-redacted", s)

    entries = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
    for e in entries:
        e.pop("t", None)
        for k in ("cmd", "output", "note"):
            if k in e:
                e[k] = red(e[k])
    out.write_text(json.dumps({"title": title, **(meta or {}), "recorded_with": "scripts/agent_session_log.py", "entries": entries},
                              indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {out.name}: {len(entries)} entries")
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if len(argv) in (3, 4) and argv[0] == "--export":
        meta = json.loads(Path(argv[3][1:]).read_text(encoding="utf-8")) if len(argv) == 4 else None
        return export(argv[1], argv[2], meta)
    if len(argv) < 2 or argv[0] != "--session":
        print(__doc__)
        return 2
    session, rest = argv[1], argv[2:]
    if not session.replace("-", "").isalnum():
        print("session name: letters, digits and '-' only")
        return 2
    log = REPO / ".demo_home" / "sessions" / f"{session}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    HOME.mkdir(parents=True, exist_ok=True)
    if rest[:1] == ["--note"]:
        entry = {"t": time.time(), "note": " ".join(rest[1:])[:400]}
        out, code = "", 0
    else:
        env = dict(os.environ, SHADERLAB_HOME=str(HOME))
        p = subprocess.run(["uv", "run", "shaderlab", *rest], cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8")
        out, code = p.stdout.strip(), p.returncode
        entry = {"t": time.time(), "cmd": "shaderlab " + subprocess.list2cmdline(rest), "exit": code, "output": out}
        print(out)
        if p.stderr.strip() and code == 2:
            print(p.stderr.strip()[-2000:], file=sys.stderr)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
