"""End-to-end tests through DXC, the DXIL validator and the D3D12 runner.

GPU safety: tests that may hang the device (the timeout test) or that index past their buffers
(the out-of-bounds test) run on WARP only.
Nothing here uses hw:1, changes power limits, or runs on more than one GPU at once.
"""

from __future__ import annotations

import json
import struct
import sys

import anyio
import pytest

from conftest import requires_native
from shaderlab.mcp_server import build_server

pytestmark = requires_native

SIMPLE = """RWStructuredBuffer<uint> In : register(u0);
RWStructuredBuffer<uint> Out : register(u1);
[numthreads(64, 1, 1)]
void main(uint3 id : SV_DispatchThreadID) { Out[id.x] = In[id.x] * 3u + 1u; }
"""


def simple_case(expected_delta: int = 0, lanes: int = 64) -> dict:
    vals = list(range(lanes))
    exp = [(v * 3 + 1) & 0xFFFFFFFF for v in vals]
    exp[5] = (exp[5] + expected_delta) & 0xFFFFFFFF
    return {
        "schema": "shaderlab.testcase/1",
        "title": "in*3+1",
        "shader": {"source": SIMPLE, "entry": "main", "profile": "cs_6_0"},
        "dispatch": [lanes // 64, 1, 1],
        "buffers": [{"slot": 0, "count": lanes, "init": {"values": vals}}, {"slot": 1, "count": lanes, "init": "zero"}],
        "expect": [{"slot": 1, "values": exp}],
        "semantics": {"ub_free": True, "notes": ["unsigned arithmetic"]},
    }


def test_vertical_slice_generated_case_passes_on_gpu(lab):
    tc = lab.generate_test_case(seed=42)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, mode="standard")
    assert r["status"] == "ok", r
    assert r["verdict"] == "pass", r["summary"]
    assert r["obs"]["mismatch"] == 0 and r["obs"]["deterministic"] is True
    assert r["conf"]["basis"].startswith("exact match")
    assert r["detail"]["validate"]["valid"] is True
    # Evidence is persisted and retrievable by id.
    run = lab.get_run(run_id=r["op"], section="provenance")
    assert run["obs"]["data"]["toolchain"]["identity"]["dxc_sha256"]
    assert len(json.dumps(r)) <= lab.config.limits.response_bytes_standard


def test_agent_supplied_wrong_expectation_is_reported_as_mismatch(lab):
    tc = lab.create_test_case(testcase=simple_case(expected_delta=1))["obs"]["testcase_id"]
    # Not generator-verified: the display GPU is refused until WARP has completed the case.
    blocked = lab.execute_test_case(testcase_id=tc)
    assert blocked["status"] == "error" and blocked["error"]["code"] == "E_POLICY", blocked
    w = lab.execute_test_case(testcase_id=tc, adapter="warp")
    assert w["verdict"] == "mismatch"
    r = lab.execute_test_case(testcase_id=tc)
    assert r["verdict"] == "mismatch"
    assert r["obs"]["mismatch"] == 1
    assert any("not independently verified" in l for l in r["lim"])
    mm = lab.get_run(run_id=r["op"], section="mismatches")
    assert mm["obs"]["data"]["items"][0]["lane"] == 5


def test_compile_error_is_structured(lab):
    case = simple_case()
    case["shader"]["source"] = SIMPLE.replace("In[id.x]", "Inn[id.x]")
    tc = lab.create_test_case(testcase=case)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc)
    assert r["verdict"] == "compile_error"
    d = lab.get_run(run_id=r["op"], section="diagnostics")["obs"]["data"]
    assert d["errors"] >= 1 and d["items"][0]["line"] == 4 and "Inn" in d["items"][0]["msg"]


def test_corrupted_container_is_invalid_not_a_compile_error(lab):
    comp = lab.compile_shader(source=SIMPLE, mode="full")
    assert comp["verdict"] == "compiled"
    good = lab.store.get_bytes(comp["art"]["dxil"])
    bad = bytearray(good)
    # Locate the 'DXIL' part of the DXBC container and damage its bitcode. (Damaging the
    # 'STAT' reflection part instead is NOT rejected by the validator; see EXPERIMENT_LEDGER.)
    nparts = struct.unpack_from("<I", good, 28)[0]
    offsets = struct.unpack_from(f"<{nparts}I", good, 32)
    dxil_off, dxil_size = next((o, struct.unpack_from("<I", good, o + 4)[0]) for o in offsets if good[o:o + 4] == b"DXIL")
    mid = dxil_off + 8 + dxil_size // 2
    for i in range(mid, mid + 64):
        bad[i] ^= 0x5A
    bad_id = lab.store.put_bytes(bytes(bad), "dxil", {"note": "deliberately corrupted"})
    v = lab.validate_shader(artifact_id=bad_id)
    assert v["status"] == "ok" and v["verdict"] == "invalid", v
    assert lab.validate_shader(artifact_id=comp["art"]["dxil"])["verdict"] == "valid"


def test_differential_and_reproducer_roundtrip(lab):
    tc = lab.generate_test_case(seed=7, ops=20)["obs"]["testcase_id"]
    d = lab.run_differential_test(testcase_id=tc)
    assert d["verdict"] == "agree_pass", d["summary"]
    assert d["obs"]["distinct_outputs"] == 1
    exp = lab.export_reproducer(run_id=d["op"])
    path = exp["obs"]["path"]
    # A second, independent ShaderLab home reproduces from the bundle alone.
    from shaderlab.api import ShaderLab

    other = ShaderLab(home=lab.config.home.parent / "other_home")
    try:
        rep = other.reproduce_run(bundle=path)
    finally:
        other.close()
    assert rep["status"] == "error" and rep["error"]["code"] == "E_POLICY"  # path outside other's workspace
    rep = lab.reproduce_run(bundle=path)
    assert rep["verdict"] == "reproduced", rep
    assert all(r["reproduced"] == "exact" for r in rep["obs"]["rows"])
    # The UAV views (bounds) are part of the evidence and are compared on replay.
    from pathlib import Path

    bundle = json.loads(Path(path).read_text(encoding="utf-8"))
    for run in bundle["runs"]:
        b = run["observed"]["bindings"]
        assert b and all(v["view"] in ("structured", "raw") and v["num_elements"] > 0 for v in b), b
    assert all(not (r["drift"] or {}).get("bindings") for r in rep["obs"]["rows"])


def test_policy_blocks_secondary_gpu(lab):
    tc = lab.generate_test_case(seed=1)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="hw:1")
    assert r["status"] == "error" and r["error"]["code"] == "E_POLICY"
    r = lab.run_differential_test(testcase_id=tc, configs=[{"adapter": "hw:0"}, {"adapter": "hw:1"}])
    assert r["error"]["code"] == "E_POLICY"


def test_experiment_links_runs_and_survives_restart(lab_factory):
    lab = lab_factory()
    exp = lab.start_experiment(title="O0 vs O3 on generated uint programs")["obs"]["experiment_id"]
    hyp = lab.record_hypothesis(experiment_id=exp, statement="-O0 and -O3 give identical outputs for seed 3")["obs"]["hypothesis_id"]
    tc = lab.generate_test_case(seed=3)["obs"]["testcase_id"]
    d = lab.run_differential_test(testcase_id=tc, experiment_id=exp)
    lab.record_result(hypothesis_id=hyp, status="supported", run_ids=[d["op"]], note="all configs agree with oracle")
    home = lab.config.home
    lab.close()
    # "Context reset": a fresh process/agent opens the same store.
    from shaderlab.api import ShaderLab

    fresh = ShaderLab(home=home)
    try:
        found = fresh.find_related_experiments(query="O0 O3")["obs"]["experiments"]
        assert found and found[0]["id"] == exp and found[0]["hypotheses"] == {"supported": 1}
        ev = fresh.get_experiment_evidence(experiment_id=exp)
        assert ev["obs"]["hypotheses"][0]["evidence"] == [d["op"]]
        assert sum(ev["obs"]["run_verdicts"].values()) == 4  # parent + 3 configs
        again = fresh.execute_test_case(testcase_id=tc, args=["-O3"], iterations=2)
        assert again["obs"]["seen_before"], "identical config should be flagged as already run"
    finally:
        fresh.close()


def test_record_result_links_unlinked_runs_and_summarises(lab_factory):
    lab = lab_factory()
    exp = lab.start_experiment(title="late linking of evidence")["obs"]["experiment_id"]
    hyp = lab.record_hypothesis(experiment_id=exp, statement="seed 4 agrees across configs")["obs"]["hypothesis_id"]
    tc = lab.generate_test_case(seed=4, ops=6, threads=64)["obs"]["testcase_id"]
    d = lab.run_differential_test(testcase_id=tc)  # no experiment_id on purpose
    res = lab.record_result(hypothesis_id=hyp, status="supported", run_ids=[d["op"]], note="3/3 agree_pass")
    assert res["obs"]["newly_linked_runs"] == 4  # parent + 3 children
    ev = lab.get_experiment_evidence(experiment_id=exp)
    assert sum(ev["obs"]["run_verdicts"].values()) == 4
    row = lab.find_related_experiments(query="late linking")["obs"]["experiments"][0]
    assert row["conclusions"][0]["status"] == "supported" and row["conclusions"][0]["evidence"] == 1
    # Re-citing the same runs links nothing new.
    hyp2 = lab.record_hypothesis(experiment_id=exp, statement="same evidence, second claim")["obs"]["hypothesis_id"]
    again = lab.record_result(hypothesis_id=hyp2, status="supported", run_ids=[d["op"]])
    assert "newly_linked_runs" not in (again.get("obs") or {})
    # reproduce_run leaves a persisted parent record whose children point back to it.
    path = lab.export_reproducer(run_id=d["op"])["obs"]["path"]
    rep = lab.reproduce_run(bundle=path)
    assert rep["verdict"] == "reproduced" and rep["op"].startswith("repro_")
    kids = lab.get_run(run_id=rep["op"], section="children")["obs"]["data"]["rows"]
    assert len(kids) == 3
    assert lab.get_run(run_id=kids[0]["rerun"])["obs"]["data"]["parent_id"] == rep["op"]


def test_timeout_on_warp_is_bounded(lab_factory):
    lab = lab_factory({"limits": {"gpu_fence_timeout_ms": 1500, "run_timeout_s": 30}})
    src = """RWStructuredBuffer<uint> B : register(u0);
[numthreads(1, 1, 1)]
void main(uint3 id : SV_DispatchThreadID)
{
    uint x = B[0];
    [loop] while (B[1] == 0u) { x = x * 1664525u + 1013904223u; B[2] = x; }
}
"""
    case = {"schema": "shaderlab.testcase/1", "title": "never terminates (WARP only)",
            "shader": {"source": src}, "dispatch": [1, 1, 1],
            "buffers": [{"slot": 0, "count": 4, "init": "zero", "readback": True}]}
    tc = lab.create_test_case(testcase=case)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="warp", iterations=1)
    assert r["verdict"] == "timeout", r


OOB_SRC = """struct Tri { uint a; uint b; uint c; };
RWStructuredBuffer<uint>  In    : register(u0);  // 64 elements
RWByteAddressBuffer       RawIn : register(u1);  // 64 dwords
RWStructuredBuffer<uint>  OutS  : register(u2);  // 128 elements
RWStructuredBuffer<uint>  OutR  : register(u3);  // 128 elements
RWStructuredBuffer<uint4> Wide  : register(u4);  // 16 dwords = 4 elements
RWStructuredBuffer<Tri>   Tris  : register(u5);  // 13 dwords = 4 elements + 4 tail bytes
RWStructuredBuffer<uint>  Guard : register(u6);  // never written in range
[numthreads(64, 1, 1)]
void main(uint3 id : SV_DispatchThreadID)
{
    uint i = id.x;                                    // 0..127
    OutS[i] = In[i];                                  // i >= 64 reads past In
    OutR[i] = RawIn.Load(i * 4u);                     // i >= 64 reads past RawIn
    Wide[i] = uint4(i, i + 1u, i + 2u, i + 3u);       // i >= 4 writes past Wide
    Tri t; t.a = i; t.b = ~i; t.c = i * 7u;
    Tris[i] = t;                                      // i >= 4 writes past Tris
    In[64u + i * 997u] = 0xDEADBEEFu;                 // always past In
    RawIn.Store((64u + i * 991u) * 4u, 0xDEADBEEFu);  // always past RawIn
    OutS[128u + i * 4093u] = 0xDEADBEEFu;             // always past OutS
    Guard[64u + i] = 0xDEADBEEFu;                     // always past Guard
}
"""


def test_out_of_bounds_uav_access_is_contained_on_warp(lab):
    # WARP ONLY: the shader deliberately indexes past every buffer. With descriptor-table views,
    # out-of-range reads return 0 and out-of-range writes are dropped; the 0.2.0 root-UAV runner
    # lost the WARP device on this case (EXPERIMENT_LEDGER).
    fill, guard = 0xCCCCCCCC, 0xA5A5A5A5
    ins = [1000 + i for i in range(64)]
    raws = [2000 + i for i in range(64)]
    wide = [v for i in range(4) for v in (i, i + 1, i + 2, i + 3)]  # 16-byte stride
    tris = [v for i in range(4) for v in (i, ~i & 0xFFFFFFFF, i * 7)] + [fill]  # 12-byte stride, tail kept
    case = {
        "schema": "shaderlab.testcase/1", "title": "out-of-bounds UAV reads and writes are contained (WARP only)",
        "shader": {"source": OOB_SRC}, "dispatch": [2, 1, 1],
        "buffers": [{"slot": 0, "count": 64, "init": {"values": ins}},
                    {"slot": 1, "count": 64, "init": {"values": raws}},
                    {"slot": 2, "count": 128, "init": "zero"},
                    {"slot": 3, "count": 128, "init": "zero"},
                    {"slot": 4, "count": 16, "init": {"fill": fill}},
                    {"slot": 5, "count": 13, "init": {"fill": fill}},
                    {"slot": 6, "count": 64, "init": {"fill": guard}}],
        # Every buffer is read back and compared, so a stray write anywhere shows up as a mismatch.
        "expect": [{"slot": 0, "values": ins},                 # OOB writes did not wrap into In
                   {"slot": 1, "values": raws},
                   {"slot": 2, "values": ins + [0] * 64},      # in range, then OOB reads == 0
                   {"slot": 3, "values": raws + [0] * 64},
                   {"slot": 4, "values": wide},
                   {"slot": 5, "values": tris},
                   {"slot": 6, "values": [guard] * 64}],       # untouched
        "semantics": {"ub_free": False, "notes": ["deliberately indexes past every buffer"]},
    }
    tc = lab.create_test_case(testcase=case)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="warp", iterations=2)
    assert r["status"] == "ok" and r["verdict"] == "pass", r["summary"]
    assert r["obs"]["mismatch"] == 0 and r["obs"]["deterministic"] is True
    assert "477/477 lanes" in r["summary"] and "on warp" in r["summary"]


def test_runner_derives_uav_views_from_the_container(lab, tmp_path):
    src = """struct Tri { uint a; uint b; uint c; };
RWStructuredBuffer<uint>  A : register(u0);
RWByteAddressBuffer       B : register(u1);
RWStructuredBuffer<uint4> C : register(u2);
RWStructuredBuffer<Tri>   D[2] : register(u3);
RWBuffer<uint>            E : register(u5);
RWStructuredBuffer<uint2> F : register(u0, space1);
[numthreads(64, 1, 1)]
void main(uint3 id : SV_DispatchThreadID)
{
    uint i = id.x;
    A[i] = B.Load(i * 4u);
    C[i] = uint4(i, i, i, i);
    Tri t; t.a = i; t.b = i; t.c = i;
    D[i & 1][i] = t;
    E[i] = i;
    F[i] = uint2(i, i);
}
"""
    comp = lab.compile_shader(source=src, mode="full")
    assert comp["verdict"] == "compiled", comp
    dxil = tmp_path / "s.dxil"
    dxil.write_bytes(lab.store.get_bytes(comp["art"]["dxil"]))
    # Container analysis only: no device is created.
    doc = lab.backend._call(["bindings", "--in", str(dxil)], tmp_path, tmp_path / "b.json", 60).doc
    assert doc["status"] == "ok", doc
    got = {(u["space"], u["lower"], u["upper"]): (u["class"], u.get("stride")) for u in doc["uavs"]}
    assert got == {(0, 0, 0): ("structured", 4), (0, 1, 1): ("raw", None), (0, 2, 2): ("structured", 16),
                   (0, 3, 4): ("structured", 12), (0, 5, 5): ("typed", None), (1, 0, 0): ("structured", 8)}

    # Declarations the runner cannot bind are refused before any device is touched (WARP regardless).
    def run_on_warp(source: str, slots: list[int]) -> dict:
        case = {"schema": "shaderlab.testcase/1", "title": "unbindable", "shader": {"source": source},
                "dispatch": [1, 1, 1], "buffers": [{"slot": s, "count": 64, "readback": True} for s in slots]}
        return lab.execute_test_case(testcase_id=lab.create_test_case(testcase=case)["obs"]["testcase_id"], adapter="warp")

    typed = run_on_warp("RWBuffer<uint> T : register(u0);\n[numthreads(64, 1, 1)]\n"
                        "void main(uint3 id : SV_DispatchThreadID) { T[id.x] = id.x; }\n", [0])
    assert typed["verdict"] == "execution_error" and "at bindings" in typed["summary"], typed["summary"]
    assert "typed buffer (RWBuffer)" in typed["summary"]
    missing = run_on_warp("RWStructuredBuffer<uint> A : register(u0);\nRWStructuredBuffer<uint> B : register(u3);\n"
                          "[numthreads(64, 1, 1)]\nvoid main(uint3 id : SV_DispatchThreadID) { B[id.x] = A[id.x]; }\n", [0])
    assert missing["verdict"] == "execution_error" and "declares u3 but the job binds no buffer" in missing["summary"]


def test_mcp_in_process_tools(lab):
    async def go():
        from mcp import Client

        async with Client(build_server(lab)) as client:
            tools = (await client.list_tools()).tools
            names = {t.name for t in tools}
            assert {"execute_test_case", "run_differential_test", "get_capabilities"} <= names
            assert all(t.annotations and t.annotations.destructive_hint is False for t in tools)
            gen = await client.call_tool("generate_test_case", {"seed": 9})
            env = json.loads(gen.content[0].text)
            res = await client.call_tool("execute_test_case", {"testcase_id": env["obs"]["testcase_id"], "iterations": 2})
            out = json.loads(res.content[0].text)
            assert out["verdict"] == "pass"
            assert len(res.content[0].text) < 1500  # compact by default
            bad = await client.call_tool("execute_test_case", {"testcase_id": "nope"})
            assert json.loads(bad.content[0].text)["error"]["code"] == "E_INPUT"

    anyio.run(go)


def test_mcp_stdio_server_end_to_end(tmp_path):
    async def go():
        from mcp import Client
        from mcp.client.stdio import StdioServerParameters

        params = StdioServerParameters(command=sys.executable, args=["-m", "shaderlab.mcp_server"],
                                       env={"SHADERLAB_HOME": str(tmp_path / "stdio_home"), "SystemRoot": "C:\\Windows"})
        async with Client(params) as client:
            caps = json.loads((await client.call_tool("get_capabilities", {})).content[0].text)
            assert caps["status"] == "ok" and "execute_test_case" in caps["obs"]["tools"]

    anyio.run(go)


def test_public_corpus_passes_on_default_adapter(lab):
    from pathlib import Path

    files = sorted((Path(__file__).resolve().parents[1] / "corpus").rglob("*.json"))
    assert len(files) >= 10
    for f in files:
        raw = json.loads(f.read_text(encoding="utf-8"))
        created = lab.create_test_case(testcase=raw)
        assert created["status"] == "ok", (f.name, created)
        # Generated corpus entries survive admission (they regenerate exactly from seed + params).
        assert created["obs"]["origin"] == raw["origin"]["kind"], (f.name, created["obs"])
        tc = created["obs"]["testcase_id"]
        if created["obs"]["origin"] != "generated":
            w = lab.execute_test_case(testcase_id=tc, adapter="warp", iterations=2)
            assert w["verdict"] == "pass", (f.name, w["summary"])
        r = lab.execute_test_case(testcase_id=tc, iterations=2)
        assert r["verdict"] == "pass", (f.name, r["summary"])


def test_defines_cannot_alter_reference_interpreter_cases(lab):
    tc = lab.generate_test_case(seed=11, ops=6, threads=64)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="warp", args=["-D", "X=1"])
    assert r["status"] == "error" and r["error"]["code"] == "E_POLICY"
    d = lab.run_differential_test(testcase_id=tc, configs=[{"adapter": "warp"}, {"adapter": "warp", "args": ["-DX=1"]}])
    assert d["error"]["code"] == "E_POLICY"


def test_differential_gate_and_ordering_for_agent_cases(lab):
    tc = lab.create_test_case(testcase=simple_case())["obs"]["testcase_id"]
    # A hardware config without a WARP config (or prior WARP run) is refused up front.
    r = lab.run_differential_test(testcase_id=tc, configs=[{"adapter": "hw:0", "args": ["-O3"]}, {"adapter": "hw:0", "args": ["-O0"]}])
    assert r["status"] == "error" and r["error"]["code"] == "E_POLICY"
    # Listed hardware-first, but WARP runs first and unlocks the hardware configs.
    d = lab.run_differential_test(testcase_id=tc, configs=[{"adapter": "hw:0"}, {"adapter": "warp"}])
    assert d["verdict"] == "agree_pass", d["summary"]
    kids = lab.get_run(run_id=d["op"], section="children", mode="full")["obs"]["data"]["rows"]
    assert [k["cfg"].split()[0] for k in kids] == ["hw:0", "warp"]  # rows keep the caller's order
    created = [lab.get_run(run_id=k["run"])["obs"]["data"]["created"] for k in kids]
    assert created[1] <= created[0]  # but warp executed first


def test_differential_reports_nondeterminism(lab, monkeypatch):
    tc = lab.generate_test_case(seed=12, ops=4, threads=64)["obs"]["testcase_id"]
    real = lab._execute_core

    def fake(*a, **kw):
        rec = real(*a, **kw)
        if kw.get("adapter") == "warp":
            rec["verdict"] = "nondeterministic"
        return rec

    monkeypatch.setattr(lab, "_execute_core", fake)
    d = lab.run_differential_test(testcase_id=tc, configs=[{"adapter": "warp"}, {"adapter": "warp", "args": ["-O0"]}])
    assert d["verdict"] == "nondeterministic", d["summary"]


def test_single_iteration_does_not_claim_determinism(lab):
    tc = lab.generate_test_case(seed=13, ops=4, threads=64)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="warp", iterations=1)
    assert r["verdict"] == "pass" and r["obs"]["deterministic"] is None
    assert "not checked" in r["summary"]


def test_inspect_grep_is_literal(lab):
    comp = lab.compile_shader(source=SIMPLE)
    r = lab.inspect_shader(artifact_id=comp["art"]["dxil"], grep="dx.op.bufferLoad|(((a*)*)*)*$")
    assert r["status"] == "ok" and r["obs"]["lines"]
    assert all("dx.op.bufferLoad" in l for l in r["obs"]["lines"])
    assert envelope_size(r) <= lab.config.limits.response_bytes_compact


def envelope_size(env: dict) -> int:
    from shaderlab import envelope

    return envelope.size(env)


def test_uav_arrays_are_refused_before_dispatch(lab):
    # A resource array's descriptor index is not bounds-checked by D3D12, so the runner refuses it (WARP only).
    src = """RWStructuredBuffer<uint> Arr[2] : register(u0);
[numthreads(64, 1, 1)]
void main(uint3 id : SV_DispatchThreadID) { Arr[NonUniformResourceIndex(id.x & 1u)][id.x] = id.x; }
"""
    case = {"schema": "shaderlab.testcase/1", "title": "uav array (refused)", "shader": {"source": src},
            "dispatch": [1, 1, 1],
            "buffers": [{"slot": 0, "count": 64, "init": "zero", "readback": True},
                        {"slot": 1, "count": 64, "init": "zero", "readback": True}]}
    tc = lab.create_test_case(testcase=case)["obs"]["testcase_id"]
    r = lab.execute_test_case(testcase_id=tc, adapter="warp", iterations=1)
    assert r["verdict"] == "execution_error", r
    assert "array" in r["summary"], r["summary"]
