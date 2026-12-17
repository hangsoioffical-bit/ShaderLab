"""Tests that need neither a GPU nor DXC."""

from __future__ import annotations

import copy
import json

import pytest

from shaderlab import envelope
from shaderlab.config import Limits
from shaderlab.errors import ShaderLabError
from shaderlab.gen_uint import SplitMix64, _reverse32, emit_hlsl, evaluate, make_testcase, recompute_expected
from shaderlab.testcase import compare_exact, validate
from shaderlab.testcase import testcase_id as make_tc_id
from shaderlab.toolchain import check_source, parse_diagnostics, sanitize_args

LIM = Limits()


def test_splitmix64_reference_values():
    # Published SplitMix64 test vector for seed 1234567.
    rng = SplitMix64(1234567)
    assert [rng.next() for _ in range(3)] == [6457827717110365317, 3203168211198807973, 9817491932198370423]


def test_generator_is_deterministic_and_seed_sensitive():
    a, b, c = make_testcase(5), make_testcase(5), make_testcase(6)
    assert a == b
    assert make_tc_id(a) == make_tc_id(b) != make_tc_id(c)


@pytest.mark.parametrize(
    "stmt,a,b,expected",
    [
        ({"op": "sub", "args": ["a", "b"]}, 0, 1, 0xFFFFFFFF),  # wraps mod 2^32
        ({"op": "mul", "args": ["a", "b"]}, 0x80000001, 2, 2),
        ({"op": "shl", "args": ["a", "b"]}, 1, 33, 2),  # shift masked to 1
        ({"op": "shr", "args": ["a", "b"]}, 0x80000000, 63, 1),
        ({"op": "udiv", "args": ["a", "b"]}, 10, 0, 10),  # divisor forced odd: 0|1 = 1
        ({"op": "urem", "args": ["a", "b"]}, 10, 4, 0),  # 4|1 = 5
        ({"op": "countbits", "args": ["a"]}, 0xF0F0F0F0, 0, 16),
        ({"op": "reversebits", "args": ["a"]}, 1, 0, 0x80000000),
        ({"op": "not", "args": ["a"]}, 0, 0, 0xFFFFFFFF),
        ({"op": "min", "args": ["a", "b"]}, 0xFFFFFFFF, 1, 1),  # unsigned min
    ],
)
def test_reference_interpreter_semantics(stmt, a, b, expected):
    program = {"stmts": [stmt], "out": ["t0"]}
    # out fold: (0 * K + t0) mod 2^32 == t0
    assert evaluate(program, a, b, 0) == expected


def test_loop_and_select_semantics():
    program = {"stmts": [{"op": "loop", "args": ["a", "b"]}], "out": ["t0"]}
    assert evaluate(program, 1, 3, 0) == ((1 * 31 + 0) * 31 + 1) * 31 + 2
    sel = {"stmts": [{"op": "select", "cmp": "lt", "style": "branch", "args": ["a", "b", 7, 9]}], "out": ["t0"]}
    assert evaluate(sel, 1, 2, 0) == 7 and evaluate(sel, 2, 1, 0) == 9


def test_reverse32():
    assert _reverse32(0x00000001) == 0x80000000
    assert _reverse32(0x12345678) == 0x1E6A2C48


def test_emitted_hlsl_is_ub_free_by_construction():
    tc = make_testcase(11, n_ops=40)
    src = tc["shader"]["source"]
    assert "#include" not in src
    for line in src.splitlines():
        if "<<" in line or ">>" in line:
            assert "& 31u" in line
        if " / " in line or " % " in line:
            assert "| 1u" in line
    assert recompute_expected(tc) == tc["expect"][0]["values"]


def test_validate_rejects_bad_cases():
    good = make_testcase(1)
    validate(good, LIM)
    bad = copy.deepcopy(good)
    bad["expect"][0]["values"] = bad["expect"][0]["values"][:-1]
    with pytest.raises(ShaderLabError) as e:
        validate(bad, LIM)
    assert e.value.code == "E_INPUT"
    big = copy.deepcopy(good)
    big["buffers"][0]["count"] = LIM.max_buffer_bytes  # 4x too many bytes
    big["buffers"][0]["init"] = "zero"
    with pytest.raises(ShaderLabError) as e:
        validate(big, LIM)
    assert e.value.code == "E_LIMIT"
    neg = copy.deepcopy(good)
    neg["buffers"][0]["init"]["values"][0] = -1
    with pytest.raises(ShaderLabError):
        validate(neg, LIM)


def test_include_and_unknown_args_are_rejected():
    with pytest.raises(ShaderLabError) as e:
        check_source('#include "C:/secrets.txt"\n[numthreads(1,1,1)] void main(){}', 4096)
    assert e.value.code == "E_POLICY"
    with pytest.raises(ShaderLabError) as e:
        sanitize_args(["-Fo", "x.bin"], 16)
    assert e.value.code == "E_POLICY"
    with pytest.raises(ShaderLabError):
        sanitize_args(["-I", "C:/"], 16)
    assert sanitize_args(["-O0", "-DFOO=1", "-HV", "2021", "-Wno-conversion"], 16) == ["-O0", "-D", "FOO=1", "-HV", "2021", "-Wno-conversion"]


def test_parse_diagnostics():
    text = "shader.hlsl:5:12: error: use of undeclared identifier 'q'\nC:\\x\\shader.hlsl:7:1: warning: something odd\nnoise"
    d = parse_diagnostics(text)
    assert d == [
        {"sev": "error", "line": 5, "col": 12, "msg": "use of undeclared identifier 'q'"},
        {"sev": "warning", "line": 7, "col": 1, "msg": "something odd"},
    ]


def test_compare_exact():
    r = compare_exact([1, 2, 3, 4], [1, 0, 3, 5])
    assert r["mismatches"] == 2 and r["first"][0] == {"lane": 1, "expected": 2, "actual": 0, "xor": 2}


def test_envelope_respects_budget():
    obs = {"items": [{"lane": i, "value": "x" * 50} for i in range(500)]}
    env = envelope.build("t", mode="full", budget=2000, summary="s", obs=obs, detail={"big": "y" * 10000}, raw={"r": list(range(5000))})
    assert len(envelope.dumps(env).encode()) <= 2000
    assert env["trunc"] is True and env["summary"] == "s" and env["status"] == "ok"


def test_envelope_modes():
    kw = dict(budget=10_000, summary="s", obs={"a": 1}, detail={"d": 1}, raw={"r": 1})
    assert "detail" not in envelope.build("t", mode="compact", **kw)
    assert "detail" in envelope.build("t", mode="standard", **kw) and "raw" not in envelope.build("t", mode="standard", **kw)
    assert "raw" in envelope.build("t", mode="full", **kw)


def test_store_experiment_memory_without_gpu(lab):
    out = lab.start_experiment(title="udiv lowering at O0", question="does -O0 change udiv results?")
    exp = out["obs"]["experiment_id"]
    hyp = lab.record_hypothesis(experiment_id=exp, statement="-O0 miscompiles udiv")["obs"]["hypothesis_id"]
    # Supported/rejected without evidence must be refused (traceability enforced in code).
    err = lab.record_result(hypothesis_id=hyp, status="rejected")
    assert err["status"] == "error" and err["error"]["code"] == "E_INPUT"
    ok = lab.record_result(hypothesis_id=hyp, status="inconclusive", note="no GPU in this test")
    assert ok["verdict"] == "inconclusive"
    found = lab.find_related_experiments(query="udiv")
    assert found["obs"]["experiments"][0]["id"] == exp
    ev = lab.get_experiment_evidence(experiment_id=exp)
    assert ev["obs"]["hypotheses"][0]["status"] == "inconclusive"


def test_errors_are_envelopes_not_exceptions(lab):
    r = lab.get_run(run_id="run_doesnotexist")
    assert r["status"] == "error" and r["error"]["code"] == "E_NOT_FOUND"
    r = lab.get_artifact(artifact_id="../../etc/passwd")
    assert r["status"] == "error" and r["error"]["code"] == "E_INPUT"
    r = lab.generate_test_case(seed=1, threads=100)
    assert r["error"]["code"] == "E_LIMIT"
    json.dumps(r)  # always serialisable


# ---------------------------------------------------------------- review fixes (E8)
from shaderlab.cli import _read_arg_file  # noqa: E402
from shaderlab.gpu_safety import COOLDOWN_S, GpuSafety, classify_fault  # noqa: E402
from shaderlab.toolchain import foreign_file_diagnostics, preprocessor_violations  # noqa: E402

BYPASSES = [
    '#include "x.txt"\n',
    '/**/#include "x.txt"\n',
    '#\\\ninclude "x.txt"\n',
    '#include "x.txt"\r',
    'int a;\r#include "x.txt"\r',
    '# /*c*/ include "x.txt"\n',
    '# /*\n*/ include "x.txt"\n',
    '%:include "x.txt"\n',
    '??=include "x.txt"\n',
    '#??/\ninclude "x.txt"\n',
    '\ufeff#include "x.txt"\n',
    '#import "x.txt"\n',
    '#line 1 "C:/other.hlsl"\n',
    '#pragma GCC dependency "x.txt"\n',
    '#pragma include_alias("a.h", "b.h")\n',
    '_Pragma("message(\\"x\\")")\n',
    '__pragma(once)\n',
    '#if __has_include("C:/Windows/win.ini")\n#endif\n',
    '#define H(x) #x\n#\tinclude "x.txt"\n',
]


@pytest.mark.parametrize("src", BYPASSES)
def test_preprocessor_file_access_forms_are_rejected(src):
    assert preprocessor_violations(src), src
    with pytest.raises(ShaderLabError) as e:
        check_source(src + "[numthreads(1,1,1)] void main(){}", 4096)
    assert e.value.code == "E_POLICY"


def test_ordinary_preprocessor_use_is_allowed():
    ok = ("#define N 4\n#ifndef M\n#define M (N * 2)\n#endif\n#pragma pack_matrix(row_major)\n"
          "#define CAT(a, b) a##b\n#define STR(x) #x\n// #include in a comment is fine\n"
          "/* #include \"x\" */\n[numthreads(N,1,1)] void main(){}\n")
    assert preprocessor_violations(ok) == []
    check_source(ok, 4096)


def test_foreign_file_diagnostics():
    assert not foreign_file_diagnostics("shader.hlsl:3:1: error: x\n<command line>:1:9: warning: y\n")
    assert foreign_file_diagnostics("C:/Windows/win.ini:1:1: error: unknown type name 'fonts'\n")
    assert foreign_file_diagnostics("In file included from shader.hlsl:1:\n")


def test_validate_rejects_ambiguous_and_mistyped_fields():
    good = make_testcase(2)
    both = copy.deepcopy(good)
    both["buffers"][0]["init"] = {"values": [1] * both["buffers"][0]["count"], "fill": 0}
    with pytest.raises(ShaderLabError):
        validate(both, LIM)
    boolean = copy.deepcopy(good)
    boolean["dispatch"] = [True, 1, 1]
    with pytest.raises(ShaderLabError):
        validate(boolean, LIM)
    extra = copy.deepcopy(good)
    extra["semantics"]["certified_by"] = "someone"
    with pytest.raises(ShaderLabError):
        validate(extra, LIM)
    # Unknown top-level keys are dropped, so they cannot change the id or smuggle data.
    noisy = copy.deepcopy(good)
    noisy["zzz"] = {"x": 1}
    assert make_tc_id(validate(noisy, LIM)) == make_tc_id(validate(good, LIM))


@pytest.mark.parametrize("budget", [512, 700, 1000, 2000, 4096])
def test_envelope_budget_is_a_hard_cap(budget):
    huge = "z" * 50_000
    env = envelope.build(
        "t" * 300, mode="full", budget=budget, summary=huge, op_id="op_" + "1" * 500, verdict="v" * 500,
        obs={huge: huge, "l": [huge] * 50}, heuristics=[huge] * 50, confidence={"c": huge},
        evidence=["run_" + "a" * 300] * 200, artifacts={f"k{i}": huge for i in range(40)},
        limitations=[huge] * 40, next_actions=[huge] * 40, detail={"d": huge}, raw=[huge] * 10,
        error={"code": "E_INPUT", "message": huge, "hint": huge},
    )
    assert envelope.size(env) <= budget
    assert env["trunc"] is True and env["v"] == envelope.SCHEMA


def test_gpu_safety_pins_and_breaker(tmp_path):
    s = GpuSafety(tmp_path)
    a = {"selector": "hw:0", "pci": "0000:01:00.0", "description": "GPU A"}
    assert s.check_identity("hw:0", a) == "0000:01:00.0"  # trust on first use
    assert s.pins()["hw:0"]["pci"] == "0000:01:00.0"
    with pytest.raises(ShaderLabError) as e:
        s.check_identity("hw:0", {"pci": "0000:07:00.0"})  # order changed
    assert e.value.code == "E_POLICY"
    with pytest.raises(ShaderLabError):
        s.check_identity("hw:0", {"pci": None})
    pinned = GpuSafety(tmp_path, {"hw:0": "0000:07:00.0"})  # a config pin overrides the recorded one
    assert pinned.check_identity("hw:0", {"pci": "0000:07:00.0"}) == "0000:07:00.0"

    s.check_breaker("hw:0")
    s.record_fault("hw:0", "hang", "run_x", "device hung")
    with pytest.raises(ShaderLabError) as e:
        s.check_breaker("hw:0")
    assert "cooling down" in e.value.message
    s.check_breaker("warp")  # other adapters unaffected
    import time as _t

    s.check_breaker("hw:0", now=_t.time() + COOLDOWN_S + 1)  # cooldown over
    s.record_fault("hw:0", "removed", "run_y", "device removed")
    with pytest.raises(ShaderLabError) as e:
        s.check_breaker("hw:0", now=_t.time() + 10 * COOLDOWN_S)
    assert "disabled" in e.value.message


def test_classify_fault():
    assert classify_fault({"stage": "execute", "hresult": "0x887a0006"}) == "hang"
    assert classify_fault({"stage": "readback", "hresult": "0x887A0005", "message": ""}) == "removed"
    assert classify_fault({"stage": "timeout", "message": "fence wait timed out"}) == "timeout"
    assert classify_fault({"stage": "create_pso", "hresult": "0x80070057"}) is None
    assert classify_fault(None) is None


def test_store_refuses_testcase_id_collision(lab):
    tc = make_testcase(3)
    lab.store.put_testcase("tc_0000000000000001", tc)
    lab.store.put_testcase("tc_0000000000000001", tc)  # same content: idempotent
    with pytest.raises(ShaderLabError):
        lab.store.put_testcase("tc_0000000000000001", make_testcase(4))


def test_get_json_checks_artifact_kind(lab):
    art = lab.store.put_json({"schema": "shaderlab.reproducer/1"}, "testcase")
    with pytest.raises(ShaderLabError):
        lab.store.get_json(art, kinds=("reproducer",))
    r = lab.reproduce_run(bundle=art)
    assert r["status"] == "error" and r["error"]["code"] == "E_INPUT"


def test_forged_generated_labels_are_downgraded(lab):
    gen = make_testcase(5, 8, 64, 64, True)
    gen["title"] = "a different title is fine"
    ok = lab.create_test_case(testcase=gen)
    assert ok["obs"]["origin"] == "generated" and ok["obs"]["oracle"] == "reference_interpreter"
    forged = copy.deepcopy(gen)
    forged["expect"][0]["values"][0] ^= 1
    r = lab.create_test_case(testcase=forged)
    assert r["status"] == "ok"
    assert r["obs"]["origin"] == "agent_supplied" and r["obs"]["oracle"] == "agent_supplied"
    swapped = copy.deepcopy(gen)
    swapped["shader"]["source"] = swapped["shader"]["source"].replace("main", "main", 1) + "\n// edited\n"
    assert lab.create_test_case(testcase=swapped)["obs"]["oracle"] == "agent_supplied"
    claimed = make_testcase(6)
    claimed["origin"] = {"kind": "corpus"}
    claimed["oracle"] = {"kind": "reference_interpreter"}
    assert lab.create_test_case(testcase=claimed)["obs"]["oracle"] == "agent_supplied"


def test_grep_is_literal_and_paged_by_size(lab):
    text = "\n".join([f"%{i} = udiv i32 %a, %b" if i % 3 == 0 else f"%{i} = add i32 %a, %b" for i in range(400)])
    page = lab._page_lines(text, "udiv|(((a*)*)*)*$", 0, 200, 1000)
    assert page["lines"] and all("udiv" in l for l in page["lines"])
    assert sum(len(l) + 4 for l in page["lines"]) <= 1000
    nxt = page["next_offset"]
    assert nxt == len(page["lines"])
    page2 = lab._page_lines(text, "udiv", nxt, 200, 1000)
    assert page2["lines"][0] != page["lines"][-1]


def test_cli_arg_file_is_confined(tmp_path, monkeypatch):
    import argparse

    outside = tmp_path / "secret.json"
    outside.write_text('{"a": 1}', encoding="utf-8")
    monkeypatch.chdir(tmp_path / "..")
    sub = tmp_path / "work"
    sub.mkdir()
    monkeypatch.chdir(sub)
    with pytest.raises(argparse.ArgumentTypeError):
        _read_arg_file(str(outside))
    txt = sub / "notes.txt"
    txt.write_text("x", encoding="utf-8")
    with pytest.raises(argparse.ArgumentTypeError):
        _read_arg_file(str(txt))
    ok = sub / "case.json"
    ok.write_text('{"b": 2}', encoding="utf-8")
    assert json.loads(_read_arg_file("case.json")) == {"b": 2}
