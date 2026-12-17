"""Build a shaderlab.testcase/1 for a procedural terrain heightmap (integer value noise).

The GPU computes a 256x256 heightmap (one uint32 height 0..255 per cell) with four octaves of
hash-based value noise and smoothstep interpolation, all in unsigned 32-bit integer arithmetic.
This script computes the same heightmap independently in Python, so the test case carries an
independent (agent-supplied) oracle. The arithmetic is UB-free: unsigned wrap-around only,
shift amounts are constants below 32, and the only division is by the constant 15.

    uv run python examples/terrain/make_terrain_case.py            # writes terrain_case.json
    uv run python examples/terrain/make_terrain_case.py --inject-mismatch 20000
        # SYNTHETIC: flips one bit of one expected value, to demonstrate mismatch detection
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIZE = 256  # heightmap is SIZE x SIZE
SEED = 1337
OCTAVES = ((6, 8), (5, 4), (4, 2), (3, 1))  # (log2 of lattice spacing, weight); weights sum to 15
M32 = 0xFFFFFFFF


def hash2(x: int, y: int, seed: int) -> int:
    v = ((x * 0x8DA6B343) ^ (y * 0xD8163841) ^ (seed * 0xCB1AB31F)) & M32
    v ^= v >> 13
    v = (v * 0x5BD1E995) & M32
    v ^= v >> 15
    return v


def smooth(t: int, k: int) -> int:
    s = 1 << k
    return (t * t * (3 * s - 2 * t)) >> (2 * k)  # smoothstep on 0..s, result 0..s


def lerp(a: int, b: int, t: int, k: int) -> int:
    return (a * ((1 << k) - t) + b * t) >> k


def height(x: int, y: int) -> int:
    total = 0
    for k, w in OCTAVES:
        cx, cy = x >> k, y >> k
        fx, fy = smooth(x & ((1 << k) - 1), k), smooth(y & ((1 << k) - 1), k)
        h00 = hash2(cx, cy, SEED) & 255
        h10 = hash2(cx + 1, cy, SEED) & 255
        h01 = hash2(cx, cy + 1, SEED) & 255
        h11 = hash2(cx + 1, cy + 1, SEED) & 255
        top, bot = lerp(h00, h10, fx, k), lerp(h01, h11, fx, k)
        total += lerp(top, bot, fy, k) * w
    return total // 15


SHADER = """// Procedural terrain: 4 octaves of integer value noise, one height (0..255) per cell.
RWStructuredBuffer<uint> Height : register(u0);

uint Hash2(uint x, uint y, uint seed)
{
    uint v = (x * 0x8DA6B343u) ^ (y * 0xD8163841u) ^ (seed * 0xCB1AB31Fu);
    v ^= v >> 13;
    v *= 0x5BD1E995u;
    v ^= v >> 15;
    return v;
}

uint Smooth(uint t, uint k) { uint s = 1u << k; return (t * t * (3u * s - 2u * t)) >> (2u * k); }
uint Lerp(uint a, uint b, uint t, uint k) { return (a * ((1u << k) - t) + b * t) >> k; }

uint Octave(uint x, uint y, uint k)
{
    uint cx = x >> k, cy = y >> k;
    uint m = (1u << k) - 1u;
    uint fx = Smooth(x & m, k), fy = Smooth(y & m, k);
    uint h00 = Hash2(cx, cy, SEED) & 255u;
    uint h10 = Hash2(cx + 1u, cy, SEED) & 255u;
    uint h01 = Hash2(cx, cy + 1u, SEED) & 255u;
    uint h11 = Hash2(cx + 1u, cy + 1u, SEED) & 255u;
    return Lerp(Lerp(h00, h10, fx, k), Lerp(h01, h11, fx, k), fy, k);
}

[numthreads(64, 1, 1)]
void main(uint3 id : SV_DispatchThreadID)
{
    uint x = id.x % SIZE, y = id.x / SIZE;
    uint h = Octave(x, y, 6u) * 8u + Octave(x, y, 5u) * 4u + Octave(x, y, 4u) * 2u + Octave(x, y, 3u);
    Height[id.x] = h / 15u;
}
""".replace("SEED", f"{SEED}u").replace("SIZE", f"{SIZE}u")


def build(inject_lane: int | None = None) -> dict:
    expected = [height(i % SIZE, i // SIZE) for i in range(SIZE * SIZE)]
    title = "procedural terrain heightmap 256x256 (integer value noise)"
    notes = ["unsigned 32-bit arithmetic only; constant shifts < 32; division by constant 15",
             "expected values computed independently by examples/terrain/make_terrain_case.py"]
    if inject_lane is not None:
        expected[inject_lane] ^= 1
        title = f"SYNTHETIC mismatch demo: terrain with a wrong expected value at lane {inject_lane}"
        notes.append(f"SYNTHETIC: expected value at lane {inject_lane} deliberately flipped by 1 bit")
    return {
        "schema": "shaderlab.testcase/1",
        "title": title,
        "shader": {"source": SHADER, "entry": "main", "profile": "cs_6_0"},
        "dispatch": [SIZE * SIZE // 64, 1, 1],
        "buffers": [{"slot": 0, "count": SIZE * SIZE, "init": "zero"}],
        "expect": [{"slot": 0, "values": expected}],
        "semantics": {"ub_free": True, "notes": notes},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inject-mismatch", type=int, metavar="LANE", help="SYNTHETIC: corrupt one expected value")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    case = build(a.inject_mismatch)
    out = a.out or HERE / ("terrain_case.json" if a.inject_mismatch is None else "terrain_synthetic_mismatch.json")
    out.write_text(json.dumps(case, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {out.name}: {len(case['expect'][0]['values'])} expected heights")


if __name__ == "__main__":
    main()
