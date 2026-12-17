"""uint_expr/1: random straight-line + branchy uint32 compute programs.

The generator produces a small JSON program. Two *separate* consumers read it:

* ``emit_hlsl``  turns it into HLSL for DXC + the GPU.
* ``evaluate``   is an independent reference interpreter written directly
                 against mod-2^32 arithmetic. It shares no code with DXC,
                 the D3D12 runtime or the driver.

Only operations whose result is fully defined for every input are generated:
shift amounts are masked to 0..31 *in the source*, divisors are forced odd
(never zero), signed arithmetic is not used, and loops have a small,
data-dependent but bounded trip count. A mismatch therefore cannot be
explained by undefined behaviour in the test itself.
"""

from __future__ import annotations

from typing import Any

GENERATOR = "uint_expr/1"
M32 = 0xFFFFFFFF
M64 = 0xFFFFFFFFFFFFFFFF
EDGE_VALUES = (0, 1, 2, 3, 31, 32, 33, 0x7FFFFFFF, 0x80000000, 0x80000001, 0xFFFFFFFE, 0xFFFFFFFF, 0x55555555, 0xAAAAAAAA)

BINARY = ("add", "sub", "mul", "and", "or", "xor", "min", "max", "shl", "shr", "udiv", "urem")
UNARY = ("not", "countbits", "reversebits")
CMPS = ("lt", "le", "eq", "ne", "gt", "ge")


class SplitMix64:
    """Fully specified PRNG so seeds reproduce across Python versions/languages."""

    def __init__(self, seed: int):
        self.state = seed & M64

    def next(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & M64
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & M64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & M64
        return z ^ (z >> 31)

    def below(self, n: int) -> int:
        return self.next() % n

    def u32(self) -> int:
        return self.next() & M32

    def choice(self, seq):
        return seq[self.below(len(seq))]


# ---------------------------------------------------------------- generation

def generate_program(rng: SplitMix64, n_ops: int, branchy: bool) -> dict:
    names = ["a", "b", "i"]
    stmts: list[dict] = []
    for k in range(n_ops):
        def operand() -> Any:
            r = rng.below(10)
            if r < 2:
                return rng.choice(EDGE_VALUES) if rng.below(2) else rng.u32()
            # Prefer recent values so few statements are dead.
            window = names[-4:] if rng.below(3) else names
            return rng.choice(window)

        kind = rng.below(10)
        if branchy and kind == 0:
            stmt = {"op": "select", "cmp": rng.choice(CMPS), "style": rng.choice(("branch", "ternary")),
                    "args": [operand(), operand(), operand(), operand()]}
        elif branchy and kind == 1:
            stmt = {"op": "loop", "args": [operand(), operand()]}
        elif kind in (2, 3):
            stmt = {"op": rng.choice(UNARY), "args": [operand()]}
        else:
            stmt = {"op": rng.choice(BINARY), "args": [operand(), operand()]}
        stmts.append(stmt)
        names.append(f"t{k}")
    # Fold the last few temporaries into the output so they are live.
    tail = [f"t{k}" for k in range(max(0, n_ops - 3), n_ops)]
    return {"version": GENERATOR, "stmts": stmts, "out": tail}


# ---------------------------------------------------------------- reference

def _val(env: dict, x: Any) -> int:
    return x & M32 if isinstance(x, int) else env[x]


def _reverse32(x: int) -> int:
    return int(f"{x:032b}"[::-1], 2)


def evaluate(program: dict, a: int, b: int, i: int) -> int:
    env = {"a": a & M32, "b": b & M32, "i": i & M32}
    for k, s in enumerate(program["stmts"]):
        op, args = s["op"], [_val(env, x) for x in s["args"]]
        if op == "add":
            r = args[0] + args[1]
        elif op == "sub":
            r = args[0] - args[1]
        elif op == "mul":
            r = args[0] * args[1]
        elif op == "and":
            r = args[0] & args[1]
        elif op == "or":
            r = args[0] | args[1]
        elif op == "xor":
            r = args[0] ^ args[1]
        elif op == "min":
            r = min(args[0], args[1])
        elif op == "max":
            r = max(args[0], args[1])
        elif op == "shl":
            r = args[0] << (args[1] & 31)
        elif op == "shr":
            r = args[0] >> (args[1] & 31)
        elif op == "udiv":
            r = args[0] // (args[1] | 1)
        elif op == "urem":
            r = args[0] % (args[1] | 1)
        elif op == "not":
            r = ~args[0]
        elif op == "countbits":
            r = bin(args[0]).count("1")
        elif op == "reversebits":
            r = _reverse32(args[0])
        elif op == "select":
            x, y = args[0], args[1]
            c = {"lt": x < y, "le": x <= y, "eq": x == y, "ne": x != y, "gt": x > y, "ge": x >= y}[s["cmp"]]
            r = args[2] if c else args[3]
        elif op == "loop":
            r = args[0]
            for j in range(args[1] & 7):
                r = (r * 31 + j) & M32
        else:
            raise ValueError(f"unknown op {op}")
        env[f"t{k}"] = r & M32
    out = 0
    for name in program["out"]:
        out = (out * 0x9E3779B1 + env[name]) & M32
    return out


# ---------------------------------------------------------------- HLSL

def _lit(env_names: set, x: Any) -> str:
    if isinstance(x, int):
        return f"{x & M32}u"
    if x not in env_names:
        raise ValueError(f"undefined operand {x}")
    return x


_BIN_HLSL = {
    "add": "({0} + {1})", "sub": "({0} - {1})", "mul": "({0} * {1})", "and": "({0} & {1})",
    "or": "({0} | {1})", "xor": "({0} ^ {1})", "min": "min({0}, {1})", "max": "max({0}, {1})",
    "shl": "({0} << ({1} & 31u))", "shr": "({0} >> ({1} & 31u))",
    "udiv": "({0} / ({1} | 1u))", "urem": "({0} % ({1} | 1u))",
}
_UN_HLSL = {"not": "(~{0})", "countbits": "countbits({0})", "reversebits": "reversebits({0})"}
_CMP_HLSL = {"lt": "<", "le": "<=", "eq": "==", "ne": "!=", "gt": ">", "ge": ">="}


def emit_hlsl(program: dict, group_size: int, comment: str = "") -> str:
    lines = [
        f"// Generated by ShaderLab {GENERATOR}. {comment}".rstrip(),
        "// UB-free by construction: shift amounts masked, divisors forced odd, unsigned only.",
        "RWStructuredBuffer<uint> In : register(u0);",
        "RWStructuredBuffer<uint> Out : register(u1);",
        "",
        f"[numthreads({group_size}, 1, 1)]",
        "void main(uint3 dtid : SV_DispatchThreadID)",
        "{",
        "    uint i = dtid.x;",
        "    uint a = In[2u * i];",
        "    uint b = In[2u * i + 1u];",
    ]
    names = {"a", "b", "i"}
    for k, s in enumerate(program["stmts"]):
        t = f"t{k}"
        args = [_lit(names, x) for x in s["args"]]
        op = s["op"]
        if op in _BIN_HLSL:
            lines.append(f"    uint {t} = {_BIN_HLSL[op].format(*args)};")
        elif op in _UN_HLSL:
            lines.append(f"    uint {t} = {_UN_HLSL[op].format(*args)};")
        elif op == "select":
            cond = f"{args[0]} {_CMP_HLSL[s['cmp']]} {args[1]}"
            if s.get("style") == "branch":
                lines += [f"    uint {t};", f"    if ({cond}) {{ {t} = {args[2]}; }} else {{ {t} = {args[3]}; }}"]
            else:
                lines.append(f"    uint {t} = ({cond}) ? {args[2]} : {args[3]};")
        elif op == "loop":
            lines += [
                f"    uint {t} = {args[0]};",
                f"    for (uint j{k} = 0u; j{k} < ({args[1]} & 7u); ++j{k}) {{ {t} = {t} * 31u + j{k}; }}",
            ]
        else:
            raise ValueError(f"unknown op {op}")
        names.add(t)
    acc = "0u"
    for name in program["out"]:
        acc = f"({acc} * 2654435761u + {name})"
    lines += [f"    Out[i] = {acc};", "}", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- test case

def make_testcase(seed: int, n_ops: int = 12, threads: int = 256, group_size: int = 64, branchy: bool = True) -> dict:
    if threads % group_size:
        raise ValueError("threads must be a multiple of group_size")
    rng = SplitMix64(seed)
    program = generate_program(rng, n_ops, branchy)
    inputs = []
    for _ in range(2 * threads):
        inputs.append(rng.choice(EDGE_VALUES) if rng.below(4) == 0 else rng.u32())
    expected = [evaluate(program, inputs[2 * t], inputs[2 * t + 1], t) for t in range(threads)]
    return {
        "schema": "shaderlab.testcase/1",
        "title": f"{GENERATOR} seed={seed} ops={n_ops}",
        "origin": {"kind": "generated", "generator": GENERATOR, "seed": seed,
                   "params": {"n_ops": n_ops, "threads": threads, "group_size": group_size, "branchy": branchy},
                   "program": program},
        "shader": {"lang": "hlsl", "entry": "main", "profile": "cs_6_0",
                   "source": emit_hlsl(program, group_size, f"seed={seed}")},
        "dispatch": [threads // group_size, 1, 1],
        "buffers": [
            {"slot": 0, "count": 2 * threads, "init": {"values": inputs}},
            {"slot": 1, "count": threads, "init": "zero"},
        ],
        "expect": [{"slot": 1, "values": expected, "compare": "exact"}],
        "oracle": {"kind": "reference_interpreter", "name": GENERATOR,
                   "independent_of": ["dxc", "dxil_validator", "d3d12_runtime", "gpu_driver"]},
        "semantics": {"ub_free": True, "notes": ["unsigned mod 2^32 arithmetic", "shift amounts masked to 0..31 in source",
                                                  "divisors forced odd", "loop trip count <= 7"]},
    }


def recompute_expected(tc: dict) -> list[int]:
    """Re-run the reference interpreter from the stored program (oracle self-check)."""
    origin = tc["origin"]
    program = origin["program"]
    threads = origin["params"]["threads"]
    inputs = tc["buffers"][0]["init"]["values"]
    return [evaluate(program, inputs[2 * t], inputs[2 * t + 1], t) for t in range(threads)]
