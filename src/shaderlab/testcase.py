"""Test case schema (shaderlab.testcase/1): validation, identity and buffer encoding.

A test case is plain JSON:

{
  "schema": "shaderlab.testcase/1",
  "title": "...",
  "origin": {"kind": "generated" | "agent_supplied" | "corpus", ...},
  "shader": {"lang": "hlsl", "entry": "main", "profile": "cs_6_0", "source": "..."},
  "dispatch": [x, y, z],                       # thread groups
  "constants": [u32, ...],                     # optional root constants at b0
  "buffers": [{"slot": 0, "count": N, "init": "zero" | {"values": [...]} | {"fill": v}}],
  "expect": [{"slot": 1, "values": [...], "compare": "exact"}],
  "oracle": {"kind": "reference_interpreter" | "agent_supplied" | "none", ...},
  "semantics": {"ub_free": bool, "notes": [...]}
}

Every buffer is a uint32 array bound at register u<slot> through a descriptor-table
UAV view sized to the buffer (out-of-range reads return 0, writes are dropped).
"""

from __future__ import annotations

import hashlib
import struct
from typing import Any

from .config import Limits
from .errors import E_INPUT, E_LIMIT, ShaderLabError
from .store import canonical_json
from .toolchain import ENTRY_RE, PROFILE_RE, check_source

SCHEMA = "shaderlab.testcase/1"
ORIGINS = {"generated", "agent_supplied", "corpus"}
ORACLES = {"reference_interpreter", "agent_supplied", "none"}


def testcase_id(tc: dict) -> str:
    return "tc_" + hashlib.sha256(canonical_json(tc).encode("utf-8")).hexdigest()[:16]


def _fail(msg: str) -> None:
    raise ShaderLabError(E_INPUT, f"invalid test case: {msg}")


def _u32_list(values: Any, what: str, n: int | None = None) -> list[int]:
    if not isinstance(values, list):
        _fail(f"{what} must be a list of uint32")
    for v in values:
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 0xFFFFFFFF:
            _fail(f"{what} contains a non-uint32 value")
    if n is not None and len(values) != n:
        _fail(f"{what} has {len(values)} values, expected {n}")
    return values


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


MAX_ORIGIN_JSON = 256 * 1024


def validate(tc: Any, limits: Limits) -> dict:
    """Return a normalised copy of ``tc`` or raise E_INPUT / E_LIMIT."""
    if not isinstance(tc, dict):
        _fail("must be a JSON object")
    if tc.get("schema") != SCHEMA:
        _fail(f"schema must be {SCHEMA!r}")
    sh = tc.get("shader")
    if not isinstance(sh, dict) or sh.get("lang", "hlsl") != "hlsl":
        _fail("shader must be an object with lang 'hlsl'")
    entry = sh.get("entry", "main")
    profile = sh.get("profile", "cs_6_0")
    if not isinstance(entry, str) or not ENTRY_RE.match(entry):
        _fail("bad shader.entry")
    if not isinstance(profile, str) or not PROFILE_RE.match(profile):
        _fail("shader.profile must be cs_6_0..cs_6_9")
    check_source(sh.get("source"), limits.source_max_bytes)

    dispatch = tc.get("dispatch")
    if not (isinstance(dispatch, list) and len(dispatch) == 3 and all(_is_int(g) and g >= 1 for g in dispatch)):
        _fail("dispatch must be [x, y, z] with positive ints")
    if any(g > limits.max_groups_per_dim for g in dispatch):
        raise ShaderLabError(E_LIMIT, f"dispatch exceeds {limits.max_groups_per_dim} groups per dimension")
    if dispatch[0] * dispatch[1] * dispatch[2] > limits.max_total_groups:
        raise ShaderLabError(E_LIMIT, f"dispatch exceeds {limits.max_total_groups} total groups")

    constants = tc.get("constants", [])
    _u32_list(constants, "constants")
    if len(constants) > limits.max_constants:
        raise ShaderLabError(E_LIMIT, f"at most {limits.max_constants} root constants")

    buffers = tc.get("buffers")
    if not isinstance(buffers, list) or not buffers:
        _fail("buffers must be a non-empty list")
    if len(buffers) > limits.max_buffers:
        raise ShaderLabError(E_LIMIT, f"at most {limits.max_buffers} buffers")
    slots: dict[int, int] = {}
    total = 0
    norm_buffers = []
    for b in buffers:
        if not isinstance(b, dict):
            _fail("buffer must be an object")
        slot, count = b.get("slot"), b.get("count")
        if not _is_int(slot) or not 0 <= slot < 8 or slot in slots:
            _fail("buffer slot must be a unique int in 0..7")
        if not _is_int(count) or count < 1:
            _fail("buffer count must be a positive int")
        if not isinstance(b.get("readback", False), bool):
            _fail("buffer readback must be true or false")
        nbytes = 4 * count
        if nbytes > limits.max_buffer_bytes:
            raise ShaderLabError(E_LIMIT, f"buffer u{slot} exceeds {limits.max_buffer_bytes} bytes")
        total += nbytes
        init = b.get("init", "zero")
        # Exactly one form; a dict carrying both "values" and "fill" would be
        # validated one way and uploaded the other.
        if init == "zero":
            pass
        elif isinstance(init, dict) and set(init) == {"values"}:
            _u32_list(init["values"], f"u{slot} init", count)
        elif isinstance(init, dict) and set(init) == {"fill"}:
            _u32_list([init["fill"]], f"u{slot} fill")
        else:
            _fail(f"u{slot} init must be exactly one of 'zero', {{'values': [...]}} or {{'fill': v}}")
        slots[slot] = count
        norm_buffers.append({"slot": slot, "count": count, "init": init, **({"readback": True} if b.get("readback") else {})})
    if total > limits.max_total_buffer_bytes:
        raise ShaderLabError(E_LIMIT, f"buffers exceed {limits.max_total_buffer_bytes} bytes in total")

    expect = tc.get("expect", [])
    if not isinstance(expect, list):
        _fail("expect must be a list")
    seen = set()
    for e in expect:
        if not isinstance(e, dict) or e.get("slot") not in slots or e["slot"] in seen:
            _fail("each expect entry needs a unique slot that exists in buffers")
        if e.get("compare", "exact") != "exact":
            _fail("only compare='exact' is supported for uint32 buffers in v0.1")
        _u32_list(e.get("values"), f"expect u{e['slot']}", slots[e["slot"]])
        seen.add(e["slot"])

    origin = tc.get("origin") or {"kind": "agent_supplied"}
    if not isinstance(origin, dict) or origin.get("kind") not in ORIGINS:
        _fail(f"origin.kind must be one of {sorted(ORIGINS)}")
    if len(canonical_json(origin)) > MAX_ORIGIN_JSON:
        raise ShaderLabError(E_LIMIT, f"origin exceeds {MAX_ORIGIN_JSON} bytes of JSON")
    oracle = tc.get("oracle") or {"kind": "agent_supplied" if expect else "none"}
    if not isinstance(oracle, dict) or oracle.get("kind") not in ORACLES or len(canonical_json(oracle)) > 4096:
        _fail(f"oracle must be an object with kind in {sorted(ORACLES)}")
    if expect and oracle["kind"] == "none":
        _fail("expect values given but oracle.kind is 'none'")
    title = tc.get("title", "untitled")
    if not isinstance(title, str) or not 1 <= len(title) <= 200:
        _fail("title must be a string of 1..200 characters")
    sem = tc.get("semantics") or {"ub_free": None, "notes": ["not analysed"]}
    if (not isinstance(sem, dict) or set(sem) - {"ub_free", "notes"} or sem.get("ub_free") not in (True, False, None)
            or not isinstance(sem.get("notes", []), list) or len(sem.get("notes", [])) > 16
            or not all(isinstance(n, str) and len(n) <= 300 for n in sem.get("notes", []))):
        _fail("semantics must be {ub_free: true|false|null, notes: [<=16 strings of <=300 chars]}")

    # Unknown top-level keys are dropped so they cannot influence identity or behaviour.
    return {
        "schema": SCHEMA,
        "title": title,
        "origin": origin,
        "shader": {"lang": "hlsl", "entry": entry, "profile": profile, "source": sh["source"]},
        "dispatch": dispatch,
        "constants": constants,
        "buffers": norm_buffers,
        "expect": [{"slot": e["slot"], "values": e["values"], "compare": "exact"} for e in expect],
        "oracle": oracle,
        "semantics": {"ub_free": sem.get("ub_free"), "notes": list(sem.get("notes", []))},
    }


def buffer_bytes(buf: dict) -> bytes | None:
    """Initial contents as little-endian uint32, or None for zero-init."""
    init = buf["init"]
    if init == "zero":
        return None
    if "fill" in init:
        return struct.pack("<I", init["fill"]) * buf["count"]
    return struct.pack(f"<{buf['count']}I", *init["values"])


def decode_u32(data: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(data) // 4}I", data))


def compare_exact(expected: list[int], actual: list[int], max_report: int = 64) -> dict:
    mismatches = []
    count = 0
    for idx, (e, a) in enumerate(zip(expected, actual)):
        if e != a:
            count += 1
            if len(mismatches) < max_report:
                mismatches.append({"lane": idx, "expected": e, "actual": a, "xor": e ^ a})
    return {"lanes": len(expected), "mismatches": count, "first": mismatches}
