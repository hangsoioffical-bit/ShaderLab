"""Render the README visuals from recorded ShaderLab runs (standard library only).

Inputs (produced by real executions):
  docs/assets/captures/cli_demo.json          scripts/capture_readme_demo.py
  docs/assets/captures/agent_session_*.json   scripts/agent_session_log.py (via export below)
  .demo_home/terrain_u0.bin                   GPU output buffer of the terrain run on hw:0

Outputs in docs/assets/: hero.svg, terrain.png, verification.svg, evidence.svg,
agent-session.svg, architecture-dark.svg, architecture-light.svg.

Terminal figures show the command and the `verdict` / `summary` fields (plus the fields named
in each figure) of the real JSON envelope, wrapped for width. Nothing is retyped by hand.

    uv run python scripts/render_readme_assets.py
"""

from __future__ import annotations

import base64
import json
import math
import struct
import textwrap
import zlib
from pathlib import Path
from xml.sax.saxutils import escape

REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / "docs" / "assets"
CAPTURES = ASSETS / "captures"

MONO = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Helvetica Neue', Arial, sans-serif"
DARK = {"bg": "#0e1115", "panel": "#14181e", "line": "#262c35", "fg": "#d8dde3", "muted": "#7f8995",
        "accent": "#5cc8a8", "bad": "#ef7a73", "warn": "#e2b04f", "cmd": "#aab8c6"}
LIGHT = {"bg": "#ffffff", "panel": "#f6f8fa", "line": "#d4d9df", "fg": "#1f2328", "muted": "#59636e",
         "accent": "#1a7f64", "bad": "#cf222e", "warn": "#9a6700", "cmd": "#3b4754"}
CHAR_W, LINE_H, FONT = 7.85, 19, 13  # monospace metrics (conservative across platforms)
WRAP = 96


# ----------------------------------------------------------------- PNG (heightmap)
def png_bytes(w: int, h: int, rgb: list[tuple[int, int, int]]) -> bytes:
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend(rgb[y * w + x])
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


RAMP = [(0, (22, 44, 66)), (96, (40, 86, 112)), (104, (196, 182, 136)), (112, (98, 130, 78)),
        (150, (72, 104, 62)), (178, (118, 110, 98)), (206, (158, 152, 144)), (226, (236, 238, 240)), (256, (250, 250, 252))]


def ramp(h: float) -> tuple[float, float, float]:
    for (a, ca), (b, cb) in zip(RAMP, RAMP[1:]):
        if h < b:
            t = (h - a) / (b - a)
            return tuple(ca[i] + (cb[i] - ca[i]) * t for i in range(3))  # type: ignore[return-value]
    return RAMP[-1][1]


def terrain_png(heights: list[int], n: int = 256, scale: int = 2) -> bytes:
    """Colour by height, shade by slope (light from the north-west). Water is drawn flat."""
    water = 100
    # Shading only: a 5x5 box blur of the heights hides the 1-unit integer terraces. Colour uses raw values.
    def at(a, x, y):
        return a[min(max(y, 0), n - 1) * n + min(max(x, 0), n - 1)]
    rows = [[sum(at(heights, x + d, y) for d in range(-2, 3)) / 5 for x in range(n)] for y in range(n)]
    flat = [v for r in rows for v in r]
    sm = [sum(at(flat, x, y + d) for d in range(-2, 3)) / 5 for y in range(n) for x in range(n)]
    out = []
    for y in range(n * scale):
        for x in range(n * scale):
            x0, y0 = min(x // scale, n - 1), min(y // scale, n - 1)
            h = heights[y0 * n + x0]
            hx = (at(sm, x0 + 2, y0) - at(sm, x0 - 2, y0)) / 4
            hy = (at(sm, x0, y0 + 2) - at(sm, x0, y0 - 2)) / 4
            nx, ny, nz = -hx, -hy, 1.2
            ln = math.sqrt(nx * nx + ny * ny + nz * nz)
            shade = max(0.0, (nx * -0.6 + ny * -0.6 + nz * 0.53) / ln)
            r, g, b = ramp(max(h, water) if h < water else h)
            k = 1.0 if h < water else 0.55 + 0.6 * shade
            out.append(tuple(max(0, min(255, int(c * k))) for c in (r, g, b)))
    return png_bytes(n * scale, n * scale, out)  # type: ignore[arg-type]


# ----------------------------------------------------------------- terminal figures
def clean(text: str) -> str:
    return text.replace("pci pci-redacted, ", "").replace("pci n/a, ", "").replace("<repo>\\", "").replace("<repo>/", "")


def wrap(text: str, width: int = WRAP, indent: str = "  ") -> list[str]:
    return textwrap.wrap(text, width=width, initial_indent=indent, subsequent_indent=indent + "  ",
                         break_long_words=False, break_on_hyphens=False) or [indent]


VERDICT_COLOR = {"pass": "accent", "agree_pass": "accent", "reproduced": "accent", "supported": "accent",
                 "mismatch": "bad", "error": "bad", "created": "muted", "open": "muted", "exported": "muted",
                 "ok": "muted"}


def env_lines(env: dict, extra: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    """(text, colour) lines for one envelope: verdict + summary, then selected extras."""
    v = env.get("verdict") or (env.get("error") or {}).get("code") or env.get("status")
    col = VERDICT_COLOR.get(v, "bad" if env.get("status") == "error" else "fg")
    lines = [(f"  {v}", col)]
    lines += [(l, "fg") for l in wrap(clean(env.get("summary", "")), indent="  ")]
    for text, c in extra or []:
        lines += [(l, c) for l in wrap(clean(text), indent="  ")]
    return lines


def cmd_lines(cmd: str) -> list[tuple[str, str]]:
    return [(l, "cmd") for l in wrap("$ " + clean(cmd), indent="")]


def terminal_svg(title: str, blocks: list[list[tuple[str, str]]], theme: dict, note: str) -> str:
    lines: list[tuple[str, str]] = []
    for b in blocks:
        lines += b + [("", "fg")]
    lines = lines[:-1]
    width = int(48 + CHAR_W * max([WRAP + 2] + [len(t) for t, _ in lines]))
    top = 54
    height = top + LINE_H * len(lines) + 46
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">',
           f'<rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" fill="{theme["panel"]}" stroke="{theme["line"]}"/>',
           f'<text x="24" y="32" font-family="{SANS}" font-size="13" font-weight="600" fill="{theme["fg"]}">{escape(title)}</text>',
           f'<line x1="0.5" y1="44" x2="{width - 0.5}" y2="44" stroke="{theme["line"]}"/>']
    y = top + 14
    for text, col in lines:
        if text:
            if text.startswith("$ "):
                out.append(f'<text x="24" y="{y}" font-family="{MONO}" font-size="{FONT}" xml:space="preserve">'
                           f'<tspan fill="{theme["accent"]}">$</tspan><tspan fill="{theme[col]}">{escape(text[1:])}</tspan></text>')
            else:
                weight = ' font-weight="700"' if col in ("accent", "bad", "warn") and text.strip() and len(text.strip().split()) == 1 else ""
                out.append(f'<text x="24" y="{y}" font-family="{MONO}" font-size="{FONT}" fill="{theme[col]}"{weight} xml:space="preserve">{escape(text)}</text>')
        y += LINE_H
    out.append(f'<text x="24" y="{height - 18}" font-family="{SANS}" font-size="11.5" fill="{theme["muted"]}">{escape(note)}</text>')
    out.append("</svg>")
    return "\n".join(out)


def load_steps() -> dict[str, dict]:
    data = json.loads((CAPTURES / "cli_demo.json").read_text(encoding="utf-8"))
    return {s["label"]: s | {"env": json.loads(s["output"])} for s in data["steps"]}


def verification_svg(st: dict) -> str:
    def blk(label, extra=None):
        s = st[label]
        return cmd_lines(s["cmd"]) + env_lines(s["env"], extra)
    terrain_create = st["create terrain"]["env"]
    pol = st["terrain on hw:0 first"]["env"]["error"]
    blocks = [
        blk("generate"),
        blk("execute (hw:0)"),
        blk("create terrain", [(f"lim: {terrain_create['lim'][0]}", "muted")]),
        blk("terrain on hw:0 first", [(f"hint: {pol['hint']}", "muted")]),
        blk("terrain (warp)"),
        blk("terrain (hw:0)"),
    ]
    return terminal_svg("Compile → validate → execute → verify (real CLI output)", blocks, DARK,
                        "Excerpt: command, verdict and summary of each JSON envelope. Full output: docs/assets/captures/cli_demo.json")


def evidence_svg(st: dict) -> str:
    mm = st["mismatch detail"]["env"]["obs"]["data"]["items"][0]
    diff = st["terrain differential"]["env"]["obs"]
    rows = [(f"{c['cfg']:<18} {c['verdict']:<6} mismatches={c['mismatch']}  output={c['out']}", "fg") for c in diff["configs"]]
    rep = st["reproduce (fresh store)"]["env"]["obs"]["rows"]
    reprows = [(f"{r['cfg']:<18} {r['verdict']:<6} reproduced={r['reproduced']}  drift={json.dumps(r['drift'])}", "fg") for r in rep]
    recall = st["recall"]["env"]["obs"]["experiments"][0]["conclusions"][0]
    blocks = [
        [("# SYNTHETIC: one expected height deliberately flipped by one bit (lane 20000)", "warn")]
        + cmd_lines(st["synthetic (warp)"]["cmd"]) + env_lines(st["synthetic (warp)"]["env"]),
        cmd_lines(st["mismatch detail"]["cmd"])
        + [(f"  lane {mm['lane']}  expected {mm['expected']}  actual {mm['actual']}  xor {mm['xor']}", "bad")],
        cmd_lines(st["terrain differential"]["cmd"]) + env_lines(st["terrain differential"]["env"]) + [("  " + t, c) for t, c in rows],
        cmd_lines(st["export reproducer"]["cmd"]) + env_lines(st["export reproducer"]["env"]),
        [("# a second, empty ShaderLab store replays the bundle", "muted")]
        + cmd_lines(st["reproduce (fresh store)"]["cmd"]) + env_lines(st["reproduce (fresh store)"]["env"]) + [("  " + t, c) for t, c in reprows],
        cmd_lines(st["recall"]["cmd"])
        + [(l, "fg") for l in wrap(f"{recall['status']}: {recall['statement']} ({recall['note']}; evidence runs: {recall['evidence']})")],
    ]
    return terminal_svg("Mismatch detection, differential testing and replay (real CLI output)", blocks, DARK,
                        "Excerpt of real JSON envelopes. Full output: docs/assets/captures/cli_demo.json")


def agent_session_svg() -> str | None:
    files = sorted(CAPTURES.glob("agent_session_*.json"))
    if not files:
        return None
    blocks: list[list[tuple[str, str]]] = []
    shown = total = 0
    skip = ("shaderlab get_capabilities", "shaderlab get_run ")  # orientation / detail fetches, left out of the figure
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        blocks.append([(f"── {data['title']}", "warn")])
        if data.get("task"):
            blocks[-1] += [(l, "muted") for l in wrap("task: " + data["task"], indent="")]
        for e in data["entries"]:
            if "note" in e:
                blocks[-1] += [(l, "accent") for l in wrap("agent: " + e["note"], indent="")]
            else:
                try:
                    env = json.loads(e["output"])
                except ValueError:
                    continue
                total += 1
                if e["cmd"].startswith(skip):
                    continue
                shown += 1
                blocks[-1] += cmd_lines(e["cmd"]) + env_lines(env)
    return terminal_svg("Two Claude agents using ShaderLab (recorded sessions)", blocks, DARK,
                        f"{shown} of {total} tool calls shown (get_capabilities / get_run omitted). \"agent:\" lines are the agents' own notes. "
                        "Full logs: docs/assets/captures/")


# ----------------------------------------------------------------- hero + architecture
def hero_svg(terrain_b64: str, st: dict) -> str:
    t = DARK
    hw = st["terrain (hw:0)"]["env"]
    run_id = hw["op"]
    W, H = 1280, 580
    steps = ["compile", "validate", "execute", "verify", "record"]
    chips = []
    x = 64
    for i, s in enumerate(steps):
        w = 14 + 9.2 * len(s) + 14
        chips.append(f'<rect x="{x}" y="356" width="{w:.0f}" height="34" rx="17" fill="none" stroke="{t["line"]}"/>'
                     f'<text x="{x + w / 2:.0f}" y="378" text-anchor="middle" font-family="{MONO}" font-size="14" fill="{t["fg"]}">{s}</text>')
        x += w
        if i < len(steps) - 1:
            chips.append(f'<text x="{x + 12:.0f}" y="378" text-anchor="middle" font-family="{SANS}" font-size="15" fill="{t["muted"]}">→</text>')
            x += 24
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="ShaderLab: give your AI agent a GPU laboratory">
<rect width="{W}" height="{H}" rx="14" fill="{t["bg"]}"/>
<text x="64" y="128" font-family="{SANS}" font-size="58" font-weight="700" fill="{t["fg"]}" letter-spacing="-1">ShaderLab</text>
<text x="64" y="186" font-family="{SANS}" font-size="30" fill="{t["fg"]}">Give your AI agent a GPU laboratory.</text>
<text font-family="{SANS}" font-size="19" fill="{t["muted"]}">
<tspan x="64" y="240">Agents compile and run HLSL compute shaders on Direct3D 12, compare</tspan>
<tspan x="64" y="268">every output value with a reference interpreter or expected values,</tspan>
<tspan x="64" y="296">and keep each result as evidence another agent can find and replay.</tspan>
</text>
{"".join(chips)}
<text x="64" y="452" font-family="{MONO}" font-size="16" fill="{t["muted"]}">CLI · MCP server · Python API   —   Windows x64 · D3D12 GPU or WARP</text>
<rect x="760" y="56" width="448" height="448" rx="8" fill="{t["panel"]}" stroke="{t["line"]}"/>
<image x="776" y="72" width="416" height="416" href="data:image/png;base64,{terrain_b64}" style="image-rendering:pixelated"/>
<text x="984" y="530" text-anchor="middle" font-family="{SANS}" font-size="16" fill="{t["muted"]}">GPU output: 65,536 terrain heights, exact match with a Python model</text>
<text x="984" y="552" text-anchor="middle" font-family="{MONO}" font-size="13" fill="{t["muted"]}">{escape(run_id)} · hw:0 · 3/3 iterations identical</text>
</svg>'''


def architecture_svg(t: dict) -> str:
    W, H = 960, 432
    def box(x, y, w, h, title, sub="", strong=False):
        stroke = t["accent"] if strong else t["line"]
        s = (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{t["panel"]}" stroke="{stroke}"/>'
             f'<text x="{x + w / 2}" y="{y + (h / 2 if not sub else h / 2 - 6)}" text-anchor="middle" dominant-baseline="middle" font-family="{SANS}" font-size="15" font-weight="600" fill="{t["fg"]}">{escape(title)}</text>')
        if sub:
            s += f'<text x="{x + w / 2}" y="{y + h / 2 + 14}" text-anchor="middle" dominant-baseline="middle" font-family="{MONO}" font-size="11.5" fill="{t["muted"]}">{escape(sub)}</text>'
        return s
    def arrow(x1, y1, x2, y2):
        return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{t["muted"]}" stroke-width="1.4" marker-end="url(#a)"/>'
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="ShaderLab architecture">',
        f'<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="{t["muted"]}"/></marker></defs>',
        f'<rect width="{W}" height="{H}" rx="12" fill="{t["bg"]}"/>',
        box(40, 30, 880, 52, "AI agent or human", "Claude Code · Codex · any MCP client · scripts"),
        box(40, 116, 280, 52, "MCP server (stdio)", "shaderlab-mcp"),
        box(340, 116, 280, 52, "CLI", "uv run shaderlab <tool>"),
        box(640, 116, 280, 52, "Python API", "ShaderLab().<tool>()"),
        box(40, 202, 880, 58, "ShaderLab tools — one implementation", "input validation · safety policy · compact JSON envelope with a byte budget", strong=True),
        box(40, 296, 200, 58, "DXC", "compile HLSL → DXIL"),
        box(260, 296, 200, 58, "DXIL validator", "validate + sign"),
        box(480, 296, 200, 58, "D3D12 runner", "hw:0 · WARP"),
        box(700, 296, 220, 58, "Oracle", "interpreter / expected"),
        box(40, 370, 880, 44, "Evidence store", "SQLite + content-addressed artifacts · experiments · reproducer bundles"),
    ]
    for x in (180, 480, 780):
        parts.append(arrow(x, 82, x, 114))
        parts.append(arrow(x, 168, x, 200))
    for x in (140, 360, 580, 810):
        parts.append(arrow(x, 260, x, 294))
    for x in (140, 360, 580, 810):
        parts.append(arrow(x, 354, x, 368))
    parts.append("</svg>")
    return "\n".join(parts)


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    st = load_steps()
    raw = (REPO / ".demo_home" / "terrain_u0.bin").read_bytes()
    heights = list(struct.unpack(f"<{len(raw) // 4}I", raw))
    small = terrain_png(heights, scale=1)
    (ASSETS / "hero.svg").write_text(hero_svg(base64.b64encode(small).decode(), st), encoding="utf-8")
    (ASSETS / "verification.svg").write_text(verification_svg(st), encoding="utf-8")
    (ASSETS / "evidence.svg").write_text(evidence_svg(st), encoding="utf-8")
    a = agent_session_svg()
    if a:
        (ASSETS / "agent-session.svg").write_text(a, encoding="utf-8")
    (ASSETS / "architecture-dark.svg").write_text(architecture_svg(DARK), encoding="utf-8")
    (ASSETS / "architecture-light.svg").write_text(architecture_svg(LIGHT), encoding="utf-8")
    for p in sorted(ASSETS.glob("*.*")):
        print(f"{p.name:<26} {p.stat().st_size / 1024:7.1f} KiB")


if __name__ == "__main__":
    main()
