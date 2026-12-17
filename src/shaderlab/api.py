"""ShaderLab tools: the single implementation behind the CLI, MCP server and Python API.

Every public tool method:
  * validates its inputs and enforces limits in code,
  * returns a compact, size-bounded envelope (see envelope.py),
  * persists what it measured, so another agent can retrieve or reproduce it,
  * separates measured facts (obs) from heuristic interpretation (heur).
"""

from __future__ import annotations

import ctypes
import functools
import hashlib
import json
import platform
import re
import shutil
import statistics
import sys
import traceback
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import __version__, envelope
from .backend_d3d12 import D3D12Backend, write_job
from .config import REPO_ROOT, Config, load_config
from .errors import E_BACKEND, E_INPUT, E_INTERNAL, E_LIMIT, E_NOT_FOUND, E_POLICY, E_TOOLCHAIN, ShaderLabError
from .gen_uint import GENERATOR as UINT_GENERATOR
from .gen_uint import make_testcase
from .gpu_safety import GpuSafety, classify_fault
from .sandbox import run_bounded
from .store import Store, canonical_json, new_id, sha256_hex, utcnow
from .testcase import buffer_bytes, compare_exact, decode_u32, testcase_id, validate
from .toolchain import Toolchain, check_source, compile_hlsl, discover, ir_stats, sanitize_args, which_absolute

Mode = Annotated[
    Literal["compact", "standard", "full"],
    Field(description="compact = decision facts only (default); standard = + diagnosis evidence; full = + raw record"),
]

VERDICT_NEXT = {
    "pass": ["run_differential_test", "record_result"],
    "mismatch": ["get_run(section=mismatches)", "run_differential_test", "export_reproducer", "record_hypothesis"],
    "nondeterministic": ["get_run(section=execution)", "run_differential_test", "record_hypothesis"],
    "compile_error": ["get_run(section=diagnostics)"],
    "compiler_crash": ["get_run(section=diagnostics)", "export_reproducer", "record_hypothesis"],
    "resource_limit": ["get_run(section=diagnostics)"],
    "validation_error": ["get_run(section=validation)", "inspect_shader", "export_reproducer"],
    "execution_error": ["get_run(section=execution)", "get_environment"],
    "timeout": ["get_run(section=execution)"],
    "executed": ["create_test_case (add expect values)", "compare_results"],
}


@dataclass(frozen=True)
class ToolMeta:
    name: str
    description: str
    read_only: bool
    idempotent: bool


def tool(name: str, description: str, *, read_only: bool = False, idempotent: bool = False):
    """Mark a method as an agent tool and convert failures into error envelopes."""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self: "ShaderLab", *args, **kwargs):
            mode = kwargs.get("mode", "compact")
            if mode not in envelope.MODES:
                mode = kwargs["mode"] = "compact"
            try:
                return fn(self, *args, **kwargs)
            except ShaderLabError as exc:
                return envelope.build(
                    name, mode=mode, budget=self._budget(mode), status="error", summary=exc.message, error=exc.to_dict(),
                    next_actions=["get_capabilities"] if exc.code in ("E_TOOLCHAIN", "E_BACKEND", "E_POLICY") else None,
                )
            except Exception as exc:  # noqa: BLE001 - a bug in ShaderLab must not crash the agent session
                self._log_internal(name, exc)
                return envelope.build(
                    name, mode=mode, budget=self._budget(mode), status="error",
                    summary=f"internal error in {name}: {type(exc).__name__}",
                    error={"code": E_INTERNAL, "message": f"{type(exc).__name__}: {str(exc)[:300]}",
                           "hint": "details in <home>/logs/internal.log"},
                )

        wrapper.tool_meta = ToolMeta(name, description, read_only, idempotent)
        return wrapper

    return deco


def _stats(values: list[float]) -> dict | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None

    def pct(p: float) -> float:
        k = (len(vals) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
        return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)

    return {"n": len(vals), "min": round(vals[0], 3), "med": round(statistics.median(vals), 3),
            "p95": round(pct(0.95), 3), "p99": round(pct(0.99), 3), "max": round(vals[-1], 3)}


def _short_adapter(a: dict | None) -> str:
    if not a:
        return "unknown adapter"
    return f"{a.get('selector')} ({a.get('description')}, pci {a.get('pci') or 'n/a'}, drv {a.get('driver_version')})"


def _cfg_label(cfg: dict) -> str:
    return f"{cfg['adapter']} {' '.join(cfg['args']) or '(default -O3)'} {cfg['profile']}"


# Verdicts after which the dispatch is known to have finished on the device.
COMPLETED_VERDICTS = ("pass", "mismatch", "executed", "nondeterministic")


def _int_arg(name: str, value: Any, lo: int, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise ShaderLabError(E_LIMIT, f"{name} must be an integer in {lo}..{hi}")
    return value


def _defines(args: list[str]) -> list[str]:
    return sorted(args[i + 1] for i, a in enumerate(args[:-1]) if a == "-D")


def is_verified_generated(tc: dict) -> bool:
    """True only for cases whose expected values ShaderLab itself derived (checked at admission)."""
    return ((tc.get("origin") or {}).get("kind") == "generated"
            and (tc.get("origin") or {}).get("generator") == UINT_GENERATOR
            and (tc.get("oracle") or {}).get("kind") == "reference_interpreter")


class ShaderLab:
    """Python API. Each tool method returns a JSON-serialisable envelope dict."""

    def __init__(self, home: str | Path | None = None, config: Config | None = None):
        self.config = config or load_config(home)
        self.config.home.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.config.home)
        self.work = self.config.home / "work"
        self._toolchains: dict[str, Toolchain] = {}
        self._backend: D3D12Backend | None = None
        self._env_cache: dict | None = None
        self.safety = GpuSafety(self.config.home, self.config.adapter_pins)

    def close(self) -> None:
        self.store.close()

    # ================================================================ plumbing
    def _budget(self, mode: str) -> int:
        lim = self.config.limits
        return {"compact": lim.response_bytes_compact, "standard": lim.response_bytes_standard}.get(mode, lim.response_bytes_full)

    def _log_internal(self, tool_name: str, exc: BaseException) -> None:
        logdir = self.config.home / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        with (logdir / "internal.log").open("a", encoding="utf-8") as f:
            f.write(f"--- {utcnow()} {tool_name}\n{''.join(traceback.format_exception(exc))}\n")

    def toolchain(self, name: str = "default") -> Toolchain:
        if name not in self._toolchains:
            self._toolchains[name] = discover(self.config, name)
        return self._toolchains[name]

    @property
    def backend(self) -> D3D12Backend:
        if self._backend is None:
            self._backend = D3D12Backend(self.config)
        return self._backend

    def _env(self, mode: str, tool_name: str, **kw) -> dict:
        if mode == "compact":
            # Short artifact handles (unique prefixes are accepted everywhere) save ~50 tokens each.
            if kw.get("artifacts"):
                kw["artifacts"] = {k: (v[:23] if isinstance(v, str) and v.startswith("sha256:") else v) for k, v in kw["artifacts"].items()}
            obs = kw.get("obs")
            if isinstance(obs, dict) and obs.get("seen_before"):
                obs["seen_before"] = [f"{s['run']}:{s['verdict']}" for s in obs["seen_before"]]
        return envelope.build(tool_name, mode=mode, budget=self._budget(mode), **kw)

    def _load_tc(self, testcase_id_: str) -> dict:
        if not isinstance(testcase_id_, str) or not re.match(r"^tc_[0-9a-f]{16}$", testcase_id_):
            raise ShaderLabError(E_INPUT, "testcase_id must look like tc_<16 hex>")
        return self.store.get_testcase(testcase_id_)

    def _check_experiment(self, experiment_id: str | None) -> None:
        if experiment_id:
            self.store.get_experiment(experiment_id)

    def _safe_input_path(self, path: str) -> Path:
        p = Path(path)
        if not p.is_absolute():
            p = Path.cwd() / p
        p = p.resolve()
        roots = [self.config.home, Path.cwd().resolve(), (REPO_ROOT / "corpus").resolve()]
        if not any(p.is_relative_to(r) for r in roots):
            raise ShaderLabError(E_POLICY, "path is outside the ShaderLab workspace", "use a file under the workspace or .shaderlab/")
        if p.suffix.lower() != ".json":
            raise ShaderLabError(E_POLICY, "only .json files can be read", "reproducer bundles and test cases are JSON")
        if not p.is_file():
            raise ShaderLabError(E_NOT_FOUND, f"no such file: {p.name}")
        if p.stat().st_size > 32 * 1024 * 1024:
            raise ShaderLabError(E_LIMIT, "file larger than 32 MiB")
        return p

    # ================================================================ stages
    def _compile_cached(self, tch: Toolchain, source: str, entry: str, profile: str, args: list[str], workdir: Path) -> dict:
        key = "compile:" + sha256_hex(canonical_json(
            {"src": sha256_hex(source.encode()), "entry": entry, "profile": profile, "args": args, "tc": tch.toolchain_id}
        ).encode())
        hit = self.store.cache_get(key)
        if hit:
            return hit | {"cached": True}
        try:
            out = compile_hlsl(tch, source, entry=entry, profile=profile, args=args, workdir=workdir,
                               timeout_s=self.config.limits.compile_timeout_s,
                               memory_bytes=self.config.limits.compile_memory_bytes)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        src_art = self.store.put_text(source, "hlsl")
        res = {
            "ok": out.ok, "outcome": out.outcome, "timed_out": out.timed_out, "returncode": out.returncode,
            "ms": round(out.wall_ms, 1), "peak_mem": out.peak_memory_bytes, "argv": out.argv, "source": src_art,
            "errors": sum(d["sev"] == "error" for d in out.diagnostics),
            "warnings": sum(d["sev"] == "warning" for d in out.diagnostics),
            "diagnostics": out.diagnostics[:50],
        }
        if out.stderr.strip():
            res["stderr"] = self.store.put_text(out.stderr, "compiler_stderr")
        if out.ok:
            res["disasm"] = self.store.put_text(out.disasm or "", "disasm", {"truncated": out.disasm_truncated})
            res["dxil"] = self.store.put_bytes(out.dxil, "dxil", {"disasm": res["disasm"], "source": src_art,
                                                                  "toolchain": tch.toolchain_id, "args": args, "profile": profile})
            res["ir"] = ir_stats(out.disasm or "")
        # Only deterministic outcomes are cached: a timeout, crash or memory-limit kill
        # may be transient or depend on limits a human can change.
        if out.outcome in ("ok", "compile_error"):
            self.store.cache_put(key, res)
        return res | {"cached": False}

    def _validate_cached(self, tch: Toolchain, dxil_art: str, workdir: Path) -> dict:
        key = "validate:" + sha256_hex(f"{dxil_art}|{tch.identity.get('validator_sha256')}".encode())
        hit = self.store.cache_get(key)
        if hit:
            return hit | {"cached": True}
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            unsigned = workdir / "unsigned.dxil"
            signed = workdir / "signed.dxil"
            unsigned.write_bytes(self.store.get_bytes(dxil_art))
            call = self.backend.validate(tch.validator, unsigned, signed, workdir)
            doc = call.doc
            if doc.get("status") != "ok":
                # The validator could not run (crash, timeout, API failure): a tool error, not a verdict.
                raise ShaderLabError(E_TOOLCHAIN, f"DXIL validator could not run on {dxil_art[:23]}: "
                                     f"{json.dumps(doc.get('error'))[:300]}", "inspect_shader / export the DXIL and retry")
            res = {"ok": True, "valid": bool(doc["valid"]), "messages": doc.get("messages", "")[:4000],
                   "validator_version": doc.get("validator_version"), "hresult": doc.get("validator_hresult")}
            if res["valid"]:
                if not signed.is_file():
                    raise ShaderLabError(E_TOOLCHAIN, "validator reported VALID but wrote no signed container")
                res["signed"] = self.store.put_bytes(signed.read_bytes(), "dxil_signed", {"unsigned": dxil_art})
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        self.store.cache_put(key, res)
        return res | {"cached": False}

    def _check_args_for_tc(self, tc: dict, args: list[str]) -> None:
        if "-D" in args and (tc.get("oracle") or {}).get("kind") == "reference_interpreter":
            raise ShaderLabError(
                E_POLICY,
                "-D defines would change the program the reference interpreter evaluated",
                "store a copy with create_test_case (its oracle becomes agent_supplied) to experiment with macros",
            )

    def _warp_completed(self, tc_id: str, args: list[str]) -> bool:
        want = _defines(args)
        return any((r.get("config") or {}).get("adapter") == "warp" and _defines((r.get("config") or {}).get("args", [])) == want
                   for r in self.store.completed_runs_for_testcase(tc_id, COMPLETED_VERDICTS))

    def _hw_preflight(self, adapter: str, tc: dict, tc_id: str, args: list[str]) -> str:
        """Safety checks before a hardware dispatch. Returns the PCI address the runner must find."""
        self.safety.check_breaker(adapter)
        if not is_verified_generated(tc) and not self._warp_completed(tc_id, args):
            raise ShaderLabError(
                E_POLICY,
                f"{adapter} needs a completed WARP run of {tc_id} first (the shader is not generator-verified)",
                "run execute_test_case with adapter='warp' (same -D defines); a hang then surfaces as a WARP "
                "timeout instead of a TDR on the display GPU",
            )
        adapters = self.backend.adapters(self.work / "_env")
        info = next((a for a in adapters if a.get("selector") == adapter), None)
        return self.safety.check_identity(adapter, info)

    def _execute_core(self, tc: dict, tc_id: str, *, adapter: str | None, args: list[str] | None, iterations: int,
                      toolchain_name: str, experiment_id: str | None, parent_id: str | None, tool_name: str) -> dict:
        lim = self.config.limits
        adapter = adapter or self.config.default_adapter
        self.backend.check_adapter_allowed(adapter)
        _int_arg("iterations", iterations, 1, lim.max_iterations)
        args = sanitize_args(args, lim.max_compile_args)
        self._check_args_for_tc(tc, args)
        tch = self.toolchain(toolchain_name)
        sh = tc["shader"]
        run_id = new_id("run")
        workdir = self.work / run_id
        workdir.mkdir(parents=True, exist_ok=True)
        cfg = {"adapter": adapter, "args": args, "entry": sh["entry"], "profile": sh["profile"],
               "iterations": iterations, "toolchain": toolchain_name}
        config_key = sha256_hex(canonical_json({"tc": tc_id, **cfg, "toolchain_id": tch.toolchain_id}).encode())[:24]
        seen = self.store.runs_with_config(config_key)
        rec: dict[str, Any] = {
            "schema": "shaderlab.run/1", "run_id": run_id, "tool": tool_name, "created": utcnow(),
            "testcase_id": tc_id, "experiment_id": experiment_id, "parent_id": parent_id, "config": cfg,
            "config_key": config_key, "toolchain": tch.short() | {"identity": tch.identity},
            "env_id": self._environment_snapshot()["env_id"], "oracle": tc.get("oracle"),
            "origin_kind": (tc.get("origin") or {}).get("kind"),
            "semantics": tc.get("semantics"), "stages": {}, "seen_before": seen,
        }

        def finish(verdict: str, summary: str) -> dict:
            rec["verdict"], rec["summary"] = verdict, summary
            self.store.insert_run(rec)
            return rec

        try:
            return self._execute_stages(tc, tc_id, rec, finish, tch, adapter, args, iterations, workdir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _execute_stages(self, tc: dict, tc_id: str, rec: dict, finish, tch: Toolchain, adapter: str, args: list[str],
                        iterations: int, workdir: Path) -> dict:
        lim = self.config.limits
        sh = tc["shader"]
        run_id = rec["run_id"]
        comp = self._compile_cached(tch, sh["source"], sh["entry"], sh["profile"], args, workdir / "compile")
        rec["stages"]["compile"] = comp
        if not comp["ok"]:
            outcome = comp.get("outcome") or ("timeout" if comp["timed_out"] else "compile_error")
            first = next((d for d in comp["diagnostics"] if d["sev"] == "error"), None)
            where = f"line {first['line']}:{first['col']}: {first['msg']}" if first else f"dxc exit code {comp['returncode']}"
            if outcome == "timeout":
                return finish("timeout", f"TIMEOUT: DXC exceeded {lim.compile_timeout_s:.0f}s")
            if outcome == "resource_limit":
                return finish("resource_limit", f"RESOURCE_LIMIT: DXC was stopped near the {lim.compile_memory_bytes >> 20} MiB "
                                                "memory limit; not a verdict on the source")
            if outcome == "compiler_crash":
                rc = comp["returncode"]
                return finish("compiler_crash", f"COMPILER_CRASH: DXC terminated abnormally (exit {rc if rc is None else hex(rc & 0xFFFFFFFF)}); "
                                                f"first diagnostic: {where}")
            return finish("compile_error", f"COMPILE_ERROR: {comp['errors']} error(s); first: {where}")

        val = self._validate_cached(tch, comp["dxil"], workdir / "validate")
        rec["stages"]["validate"] = val
        if not val["valid"]:
            first_line = (val["messages"].strip().splitlines() or ["(no message)"])[0]
            return finish("validation_error", f"VALIDATION_ERROR: DXIL validator rejected DXC output: {first_line[:200]}")

        # Hardware gate just before dispatch: compile/validate verdicts stay available on any adapter.
        expect_pci = self._hw_preflight(adapter, tc, tc_id, args) if adapter != "warp" else None
        exe_dir = workdir / "exec"
        exe_dir.mkdir(parents=True, exist_ok=True)
        shader_path = exe_dir / "shader.dxil"
        shader_path.write_bytes(self.store.get_bytes(val["signed"]))
        readback = {e["slot"] for e in tc["expect"]} | {b["slot"] for b in tc["buffers"] if b.get("readback")}
        if not readback:
            readback = {b["slot"] for b in tc["buffers"]}
        uavs, inputs_sha = [], {}
        for b in tc["buffers"]:
            data = buffer_bytes(b)
            init_file = None
            if data is not None:
                init_file = exe_dir / f"in_u{b['slot']}.bin"
                init_file.write_bytes(data)
                inputs_sha[f"u{b['slot']}"] = sha256_hex(data)
            uavs.append({"slot": b["slot"], "bytes": 4 * b["count"], "readback": b["slot"] in readback, "init_file": init_file})
        rec["inputs_sha256"] = inputs_sha
        job = exe_dir / "job.txt"
        write_job(job, shader=shader_path, adapter=adapter, groups=tc["dispatch"], iterations=iterations,
                  timeout_ms=lim.gpu_fence_timeout_ms, constants=tc.get("constants", []), uavs=uavs, expect_pci=expect_pci)
        call = self.backend.run(job, exe_dir)
        doc = call.doc
        exe: dict[str, Any] = {"ms": round(call.proc.wall_ms, 1), "peak_mem": call.proc.peak_memory_bytes,
                               "cpu_user_ms": call.proc.cpu_user_ms, "adapter": doc.get("adapter"), "device": doc.get("device")}
        if isinstance(doc.get("bindings"), list):
            exe["bindings"] = doc["bindings"][:8]  # UAV views the runner created (slot, kind, stride, elements)
        rec["stages"]["execute"] = exe
        if doc.get("status") != "ok":
            err = doc.get("error") or {}
            exe["error"] = err
            if err.get("stage") == "adapter_identity":
                self.backend.adapters(self.work / "_env", refresh=True)
                raise ShaderLabError(E_POLICY, f"runner refused {adapter}: {str(err.get('message'))[:200]}",
                                     "adapter order changed since the last check; a human must confirm the device")
            kind = classify_fault(err)
            pause = ""
            if kind and adapter != "warp":
                self.safety.record_fault(adapter, kind, run_id, str(err.get("message")))
                exe["fault_recorded"] = kind
                pause = f"; {adapter} paused by the fault breaker (see get_environment)"
            msg = str(err.get("message"))[:240]
            if kind in ("hang", "timeout"):
                what = "GPU hang detected (device hung / TDR)" if kind == "hang" else f"execution did not finish ({err.get('stage')})"
                return finish("timeout", f"TIMEOUT: {what} on {adapter}: {msg}{pause}")
            return finish("execution_error", f"EXECUTION_ERROR at {err.get('stage')}: {msg} ({err.get('hresult', 'n/a')}){pause}")

        freq = doc.get("timestamp_frequency") or 0
        iters = doc.get("iterations", [])
        gpu_us = [it["gpu_ticks"] / freq * 1e6 for it in iters if it.get("gpu_ticks") is not None] if freq else []
        exe["pso_create_us"] = doc.get("pso_create_us")
        exe["gpu_us"] = _stats(gpu_us)
        exe["cpu_submit_wait_us"] = _stats([it["cpu_submit_wait_us"] for it in iters])
        exe["timestamp_frequency"] = freq
        nondet = []
        if len(iters) >= 2:
            for slot in sorted(readback):
                hashes = {it["output_fnv1a64"].get(f"u{slot}") for it in iters}
                if len(hashes) > 1:
                    nondet.append(f"u{slot}")
            exe["deterministic"] = not nondet
        else:
            exe["deterministic"] = None  # one iteration cannot show (non)determinism
        outputs, outputs_sha = {}, {}
        for o in doc.get("outputs", []):
            data = (exe_dir / o["file"]).read_bytes()
            key = f"u{o['slot']}"
            outputs[key] = self.store.put_bytes(data, "buffer_u32", {"run": run_id, "slot": o["slot"]})
            outputs_sha[key] = sha256_hex(data)
        rec["outputs"] = outputs
        rec["outputs_sha256"] = outputs_sha

        cmp_total = {"lanes": 0, "mismatches": 0, "first": []}
        per_slot = {}
        for e in tc["expect"]:
            actual = decode_u32(self.store.get_bytes(outputs[f"u{e['slot']}"]))
            c = compare_exact(e["values"], actual)
            per_slot[f"u{e['slot']}"] = {"lanes": c["lanes"], "mismatches": c["mismatches"]}
            cmp_total["lanes"] += c["lanes"]
            cmp_total["mismatches"] += c["mismatches"]
            cmp_total["first"] += [m | {"slot": e["slot"]} for m in c["first"]]
        rec["stages"]["compare"] = cmp_total | {"per_slot": per_slot, "oracle": (tc.get("oracle") or {}).get("kind")}

        where = _short_adapter(doc.get("adapter"))
        if len(iters) < 2:
            iter_note = "determinism not checked (1 iteration)"
        elif nondet:
            iter_note = f"outputs differ across iterations in {', '.join(nondet)}"
        else:
            iter_note = f"{len(iters)}/{len(iters)} iterations identical"
        if nondet:
            return finish("nondeterministic", f"NONDETERMINISTIC on {where}: {iter_note}")
        if not tc["expect"]:
            return finish("executed", f"EXECUTED on {where} (no expected values to compare); {iter_note}")
        oracle = (tc.get("oracle") or {}).get("kind")
        if cmp_total["mismatches"]:
            m = cmp_total["first"][0]
            return finish("mismatch", f"MISMATCH: {cmp_total['mismatches']}/{cmp_total['lanes']} lanes differ from {oracle} on {where}; "
                                      f"first u{m['slot']}[{m['lane']}] expected 0x{m['expected']:08x} got 0x{m['actual']:08x}")
        return finish("pass", f"PASS: {cmp_total['lanes']}/{cmp_total['lanes']} lanes match {oracle} on {where}; {iter_note}")

    def _run_envelope(self, rec: dict, mode: str, tool_name: str) -> dict:
        st = rec["stages"]
        comp, val, exe, cmpr = st.get("compile", {}), st.get("validate"), st.get("execute"), st.get("compare")
        obs: dict[str, Any] = {"tc": rec["testcase_id"], "cfg": _cfg_label(rec["config"])}
        if cmpr:
            obs |= {"lanes": cmpr["lanes"], "mismatch": cmpr["mismatches"]}
        if exe and "deterministic" in exe:
            obs["deterministic"] = exe["deterministic"]
            if exe.get("gpu_us"):
                obs["gpu_us_med"] = exe["gpu_us"]["med"]
        if comp.get("cached") or (val or {}).get("cached"):
            obs["cache"] = {"compile": comp.get("cached"), "validate": (val or {}).get("cached")}
        if rec.get("seen_before"):
            obs["seen_before"] = rec["seen_before"]
        art = {k: comp[k] for k in ("dxil", "disasm") if comp.get(k)}
        if (val or {}).get("signed"):
            art["dxil_signed"] = val["signed"]
        art |= {f"out_{k}": v for k, v in (rec.get("outputs") or {}).items()}
        lim: list[str] = []
        sem = rec.get("semantics") or {}
        oracle = (rec.get("oracle") or {}).get("kind")
        if rec["verdict"] in ("pass", "mismatch"):
            lim.append("Evidence covers this input set and configuration only.")
            if oracle == "agent_supplied":
                lim.append("Expected values were supplied by the caller and are not independently verified by ShaderLab.")
            certified = rec.get("origin_kind") == "generated" and oracle == "reference_interpreter" and sem.get("ub_free") is True
            if not certified:
                lim.append("UB-freedom is asserted by the test author, not verified by ShaderLab." if sem.get("ub_free") is True
                           else "Test case is not certified UB-free; a mismatch may come from undefined or implementation-defined behaviour.")
        if rec["config"]["adapter"] == "warp":
            lim.append("WARP is a software rasterizer, not ground truth.")
        conf = None
        if rec["verdict"] == "pass" and oracle == "reference_interpreter":
            conf = {"basis": "exact match against independent reference interpreter", "lanes": cmpr["lanes"]}
        detail = {
            "compile": {k: comp.get(k) for k in ("ok", "ms", "errors", "warnings", "cached")} | {"diagnostics": comp.get("diagnostics", [])[:8]},
            "validate": None if val is None else {k: val.get(k) for k in ("valid", "validator_version", "cached")} | {"messages": (val.get("messages") or "")[:600]},
            "execute": None if exe is None else {
                "adapter": _short_adapter(exe.get("adapter")), "error": exe.get("error"),
                "gpu_us": exe.get("gpu_us"), "cpu_submit_wait_us": exe.get("cpu_submit_wait_us"),
                "pso_create_us": exe.get("pso_create_us"), "peak_mem": exe.get("peak_mem")},
            "first_mismatches": (cmpr or {}).get("first", [])[:8],
            "provenance": {"toolchain": rec["toolchain"]["id"], "dxc": rec["toolchain"]["dxc"], "env": rec["env_id"]},
        }
        return self._env(mode, tool_name, op_id=rec["run_id"], verdict=rec["verdict"], summary=rec["summary"], obs=obs,
                         confidence=conf, evidence=[rec["run_id"]], artifacts=art, limitations=lim or None,
                         next_actions=VERDICT_NEXT.get(rec["verdict"]), detail=detail, raw=rec)

    # ================================================================ discovery
    def _environment_snapshot(self, refresh: bool = False) -> dict:
        if self._env_cache is not None and not refresh:
            return self._env_cache
        host = {"os": platform.platform(), "python": sys.version.split()[0], "cpu": _cpu_name(),
                "ram_gb": _ram_gb(), "logical_cpus": _logical_cpus()}
        try:
            tch = self.toolchain()
            toolchain = tch.short() | {"identity": tch.identity, "dxc_path": str(tch.dxc)}
        except ShaderLabError as exc:
            toolchain = {"error": exc.to_dict()}
        try:
            adapters = self.backend.adapters(self.work / "_env", refresh=refresh)
            runner = {"path": str(self.backend.runner), "sha256": sha256_hex(self.backend.runner.read_bytes())[:16]}
        except ShaderLabError as exc:
            adapters, runner = [], {"error": exc.to_dict()}
        for a in adapters:
            a["allowed"] = a["selector"] in self.config.allowed_adapters
        gpu_power = _nvidia_smi(self.config)
        stable = {"host": {k: host[k] for k in ("os", "cpu", "ram_gb")}, "toolchain": toolchain.get("id"),
                  "runner": runner.get("sha256"),
                  "adapters": [(a["selector"], a["description"], a.get("pci"), a.get("driver_version")) for a in adapters]}
        env_id = "env_" + sha256_hex(canonical_json(stable).encode())[:12]
        snap = {"env_id": env_id, "host": host, "toolchain": toolchain, "runner": runner, "adapters": adapters,
                "nvidia_smi": gpu_power, "policy": {"allowed_adapters": list(self.config.allowed_adapters),
                                                    "default_adapter": self.config.default_adapter}}
        self.store.put_environment(env_id, snap)
        self._env_cache = snap
        return snap

    @tool("get_capabilities", "What this ShaderLab install can do: tools, backends, oracles, limits, policy. Call first.",
          read_only=True, idempotent=True)
    def get_capabilities(self, mode: Mode = "compact") -> dict:
        lim = self.config.limits
        tools = sorted(n for n in dir(self) if hasattr(getattr(self, n), "tool_meta"))
        backends = []
        try:
            snap = self._environment_snapshot()
            backends = [f"d3d12:{a['selector']}" + ("" if a["allowed"] else " (disabled by policy)") for a in snap["adapters"]]
            env_id = snap["env_id"]
        except ShaderLabError:
            env_id = None
        obs = {
            "version": __version__, "env_id": env_id, "backends": backends,
            "languages": ["hlsl compute (cs_6_0..cs_6_9) -> DXIL"], "generators": [UINT_GENERATOR],
            "oracles": ["reference_interpreter (generated cases)", "agent_supplied expect values", "differential (configs vs each other)"],
            "verdicts": sorted(VERDICT_NEXT),
            "limits": {"source_bytes": lim.source_max_bytes, "buffers": lim.max_buffers, "buffer_bytes": lim.max_buffer_bytes,
                       "iterations": lim.max_iterations, "compile_timeout_s": lim.compile_timeout_s, "run_timeout_s": lim.run_timeout_s},
            "tools": tools,
        }
        return self._env(mode, "get_capabilities", summary=f"ShaderLab {__version__}: {len(backends)} D3D12 adapters, generator {UINT_GENERATOR}",
                         obs=obs, limitations=["v0.1: uint32 buffers only, exact comparison, no float tolerances yet",
                                               "no OS filesystem sandbox: inputs are validated instead (preprocessor allow-list)",
                                               "hw:0 runs only generator-verified cases or cases that already completed on warp"],
                         next_actions=["get_environment", "generate_test_case", "execute_test_case"])

    @tool("get_environment", "Host, compiler provenance, D3D12 adapters (PCI, driver, shader model) and read-only GPU power limits.",
          read_only=True, idempotent=True)
    def get_environment(self, refresh: Annotated[bool, Field(description="re-probe hardware instead of using the cached snapshot")] = False,
                        mode: Mode = "compact") -> dict:
        snap = self._environment_snapshot(refresh=refresh)
        adapters = [{"sel": a["selector"], "name": a["description"], "pci": a.get("pci"), "drv": a.get("driver_version"),
                     "sm": (a.get("d3d12") or {}).get("highest_shader_model"), "allowed": a["allowed"]} for a in snap["adapters"]]
        obs = {"env_id": snap["env_id"], "cpu": snap["host"]["cpu"], "ram_gb": snap["host"]["ram_gb"],
               "dxc": snap["toolchain"].get("dxc"), "toolchain": snap["toolchain"].get("id"), "adapters": adapters}
        if snap["nvidia_smi"]:
            obs["gpu_power"] = snap["nvidia_smi"]
        faults = self.safety.faults()
        obs["gpu_safety"] = {"pins": self.safety.pins(), "recent_faults": faults[-5:] or None}
        return self._env(mode, "get_environment", op_id=snap["env_id"],
                         summary=f"{len(adapters)} adapters; default {self.config.default_adapter}; {snap['toolchain'].get('dxc', 'no dxc')}",
                         obs=obs, detail={"host": snap["host"], "runner": snap["runner"], "policy": snap["policy"]}, raw=snap,
                         limitations=["power/thermal values are read-only snapshots; ShaderLab never changes them"])

    @tool("list_backends", "Execution backends and whether policy allows them.", read_only=True, idempotent=True)
    def list_backends(self, mode: Mode = "compact") -> dict:
        snap = self._environment_snapshot()
        rows = [{"id": f"d3d12:{a['selector']}", "name": a["description"], "allowed": a["allowed"], "software": a.get("software")}
                for a in snap["adapters"]]
        return self._env(mode, "list_backends", summary=f"{sum(r['allowed'] for r in rows)}/{len(rows)} backends allowed",
                         obs={"backends": rows, "default": f"d3d12:{self.config.default_adapter}"},
                         limitations=["Vulkan/SPIR-V execution not implemented in v0.1"])

    # ================================================================ shader inspection
    @tool("compile_shader", "Compile HLSL compute source (or a stored test case) with DXC -Vd. Returns diagnostics and DXIL/IR artifact ids.",
          idempotent=True)
    def compile_shader(
        self,
        source: Annotated[str | None, Field(description="HLSL source text (no #include). Omit when testcase_id is given.")] = None,
        testcase_id: Annotated[str | None, Field(description="compile the shader of this stored test case")] = None,
        entry: Annotated[str, Field(description="entry point")] = "main",
        profile: Annotated[str, Field(description="cs_6_0 .. cs_6_9")] = "cs_6_0",
        args: Annotated[list[str] | None, Field(description="allow-listed DXC args, e.g. ['-O0']")] = None,
        toolchain: Annotated[str, Field(description="registered toolchain name")] = "default",
        mode: Mode = "compact",
    ) -> dict:
        if testcase_id:
            sh = self._load_tc(testcase_id)["shader"]
            source, entry, profile = sh["source"], sh["entry"], sh["profile"]
        if source is None:
            raise ShaderLabError(E_INPUT, "give source or testcase_id")
        check_source(source, self.config.limits.source_max_bytes)
        args = sanitize_args(args, self.config.limits.max_compile_args)
        tch = self.toolchain(toolchain)
        res = self._compile_cached(tch, source, entry, profile, args, self.work / new_id("cmp"))
        outcome = res.get("outcome") or ("ok" if res["ok"] else "timeout" if res["timed_out"] else "compile_error")
        verdict = "compiled" if res["ok"] else outcome
        first = next((d for d in res["diagnostics"] if d["sev"] == "error"), None)
        summary = (f"COMPILED {profile}:{entry} with {len(res['diagnostics'])} diagnostic(s); {res.get('ir', {}).get('instructions')} IR instructions"
                   if res["ok"] else f"{outcome.upper()}: {res['errors']} error(s)" + (f"; first line {first['line']}: {first['msg']}" if first else ""))
        art = {k: res[k] for k in ("dxil", "disasm", "source", "stderr") if res.get(k)}
        obs = {"errors": res["errors"], "warnings": res["warnings"], "ms": res["ms"], "cached": res["cached"]}
        if res["ok"]:
            obs["ir"] = {"instructions": res["ir"]["instructions"], "dx_ops": res["ir"]["dx_ops"]}
        else:
            obs["diagnostics"] = res["diagnostics"][:5]
        return self._env(mode, "compile_shader", verdict=verdict, summary=summary, obs=obs, artifacts=art,
                         detail={"diagnostics": res["diagnostics"][:20], "ir": res.get("ir"), "argv": res["argv"],
                                 "toolchain": tch.short()},
                         limitations=["compiled with -Vd: run validate_shader before trusting the container"] if res["ok"] else None,
                         next_actions=["validate_shader", "inspect_shader"] if res["ok"] else ["get_artifact (stderr)"])

    @tool("validate_shader", "Run the DXIL validator (dxil.dll) on a compiled container. Separate from compilation success.",
          idempotent=True)
    def validate_shader(
        self,
        artifact_id: Annotated[str, Field(description="dxil artifact id from compile_shader (sha256:...)")],
        toolchain: Annotated[str, Field(description="registered toolchain name")] = "default",
        mode: Mode = "compact",
    ) -> dict:
        artifact_id = self.store.resolve_artifact(artifact_id)
        info = self.store.artifact_info(artifact_id)
        if info["kind"] != "dxil":
            raise ShaderLabError(E_INPUT, f"artifact is a {info['kind']}, expected dxil from compile_shader")
        tch = self.toolchain(toolchain)
        res = self._validate_cached(tch, artifact_id, self.work / new_id("val"))
        lines = [l for l in res["messages"].splitlines() if l.strip()]
        verdict = "valid" if res["valid"] else "invalid"
        summary = f"VALID DXIL (validator {res['validator_version']})" if res["valid"] else f"INVALID DXIL: {lines[0][:200] if lines else res['hresult']}"
        return self._env(mode, "validate_shader", verdict=verdict, summary=summary,
                         obs={"valid": res["valid"], "messages": lines[:6], "cached": res["cached"]},
                         artifacts={"dxil_signed": res["signed"]} if res.get("signed") else None,
                         detail={"messages": res["messages"][:4000], "hresult": res["hresult"]},
                         next_actions=["execute_test_case"] if res["valid"] else ["inspect_shader", "export_reproducer"])

    @tool("inspect_shader", "Targeted view of a shader's DXIL disassembly: IR stats, or lines containing given substrings, paginated.",
          read_only=True, idempotent=True)
    def inspect_shader(
        self,
        artifact_id: Annotated[str, Field(description="dxil or disasm artifact id")],
        grep: Annotated[str | None, Field(description="literal substring filter; '|' separates alternatives, e.g. 'udiv|dx.op.' (not a regex)")] = None,
        offset: Annotated[int, Field(description="first matching line (0-based) of the page")] = 0,
        limit: Annotated[int, Field(description="max lines in the page")] = 40,
        mode: Mode = "compact",
    ) -> dict:
        artifact_id = self.store.resolve_artifact(artifact_id)
        info = self.store.artifact_info(artifact_id)
        if info["kind"] == "dxil":
            disasm_id = info["meta"].get("disasm")
        elif info["kind"] == "disasm":
            disasm_id = artifact_id
        else:
            raise ShaderLabError(E_INPUT, f"artifact is a {info['kind']}, expected dxil or disasm")
        text = self.store.get_bytes(disasm_id).decode("utf-8", "replace")
        stats = ir_stats(text)
        page = self._page_lines(text, grep, offset, limit, self._page_chars(mode))
        return self._env(mode, "inspect_shader", summary=f"{stats['instructions']} IR instructions; {page['matched']} line(s) selected",
                         obs={"ir": stats, "lines": page["lines"], "next_offset": page["next_offset"]},
                         artifacts={"disasm": disasm_id})

    def _page_chars(self, mode: str) -> int:
        """Character budget for paged text, leaving room for the rest of the envelope."""
        return max(800, self._budget(mode) - 1600)

    def _page_lines(self, text: str, grep: str | None, offset: int, limit: int, max_chars: int) -> dict:
        limit = _int_arg("limit", limit, 1, self.config.limits.max_page_lines)
        offset = _int_arg("offset", offset, 0, 1 << 31)
        numbered = list(enumerate(text.splitlines()))
        if grep:
            if not isinstance(grep, str) or len(grep) > 200:
                raise ShaderLabError(E_INPUT, "grep must be at most 200 characters")
            # Literal substrings only: a user-supplied regex could backtrack for a very long time
            # while the server holds its global lock.
            alts = [a for a in grep.split("|") if a]
            numbered = [(i, l) for i, l in numbered if any(a in l for a in alts)]
        out, used, k = [], 0, offset
        while k < len(numbered) and len(out) < limit:
            i, l = numbered[k]
            line = f"{i + 1}: {l[:240]}"
            if out and used + len(line) + 4 > max_chars:
                break
            out.append(line)
            used += len(line) + 4
            k += 1
        return {"matched": len(numbered), "lines": out, "next_offset": k if k < len(numbered) else None}

    # ================================================================ test cases
    @tool("generate_test_case", "Generate a UB-free random uint32 compute test with an independent reference oracle.", idempotent=True)
    def generate_test_case(
        self,
        seed: Annotated[int, Field(description="generator seed (SplitMix64); same seed => same test")] = 0,
        ops: Annotated[int, Field(description="number of generated statements (1..64)")] = 12,
        threads: Annotated[int, Field(description="lanes, multiple of 64 (64..65536)")] = 256,
        branchy: Annotated[bool, Field(description="include if/else, ternaries and bounded loops")] = True,
        generator: Annotated[Literal["uint_expr"], Field(description="generator family")] = "uint_expr",
        mode: Mode = "compact",
    ) -> dict:
        _int_arg("ops", ops, 1, 64)
        _int_arg("threads", threads, 64, 65536)
        if threads % 64:
            raise ShaderLabError(E_LIMIT, "threads must be a multiple of 64 in 64..65536")
        _int_arg("seed", seed, 0, 2**63 - 1)
        if not isinstance(branchy, bool):
            raise ShaderLabError(E_INPUT, "branchy must be true or false")
        tc = validate(make_testcase(seed, ops, threads, 64, branchy), self.config.limits)
        tc_id = testcase_id(tc)
        self.store.put_testcase(tc_id, tc)
        src_art = self.store.put_text(tc["shader"]["source"], "hlsl")
        return self._env(mode, "generate_test_case", op_id=tc_id, verdict="created",
                         summary=f"{tc_id}: {tc['title']}, {threads} lanes, oracle reference_interpreter",
                         obs={"testcase_id": tc_id, "lanes": threads, "dispatch": tc["dispatch"], "ub_free": True},
                         artifacts={"source": src_art},
                         detail={"source_head": tc["shader"]["source"].splitlines()[:30], "semantics": tc["semantics"]},
                         next_actions=["execute_test_case", "run_differential_test"])

    def _regenerate(self, origin: dict) -> dict | None:
        """Rebuild a generated case from its seed and parameters, or None if they are not valid generator inputs."""
        seed, params = origin.get("seed"), origin.get("params")
        if not isinstance(params, dict) or set(params) != {"n_ops", "threads", "group_size", "branchy"}:
            return None
        n_ops, threads, group, branchy = params["n_ops"], params["threads"], params["group_size"], params["branchy"]
        ints_ok = all(isinstance(v, int) and not isinstance(v, bool) for v in (seed, n_ops, threads, group))
        if not ints_ok or not isinstance(branchy, bool):
            return None
        if not (0 <= seed < 2**63 and 1 <= n_ops <= 64 and 1 <= group <= 1024 and group <= threads <= 65536 and threads % group == 0):
            return None
        return validate(make_testcase(seed, n_ops, threads, group, branchy), self.config.limits)

    def _admit_testcase(self, raw: Any) -> tuple[dict, list[str]]:
        """The single entry point for externally supplied test cases (create_test_case, reproduce_run).

        A case keeps origin 'generated' and oracle 'reference_interpreter' only if regenerating it
        from its seed and parameters reproduces it exactly (shader, dispatch, buffers, expected values,
        semantics). Anything else is stored as agent_supplied, so its labels cannot be forged.
        """
        tc = validate(raw, self.config.limits)
        lim: list[str] = []
        origin = tc["origin"]
        if origin.get("kind") == "generated":
            regen = self._regenerate(origin) if origin.get("generator") == UINT_GENERATOR else None
            if regen is not None:
                # Allowed extra origin markers (bool only), e.g. "corpus": true from scripts/build_corpus.py.
                extras = {k: v for k, v in origin.items() if k not in regen["origin"]}
                markers_ok = set(extras) <= {"corpus"} and all(isinstance(v, bool) for v in extras.values())
                candidate = regen | {"title": tc["title"], "origin": regen["origin"] | extras}
                if markers_ok and canonical_json(candidate) == canonical_json(tc):
                    return candidate, lim
            tc["origin"] = {"kind": "agent_supplied", "claimed": "generated (does not match its generator; labels not trusted)"}
            lim.append("origin 'generated' could not be verified by regeneration; stored as agent_supplied")
        if tc["oracle"]["kind"] == "reference_interpreter":
            tc["oracle"] = {"kind": "agent_supplied", "note": "claimed reference_interpreter could not be verified"}
            lim.append("oracle downgraded to agent_supplied: ShaderLab cannot re-derive these expected values")
        if tc["semantics"].get("ub_free") is True:
            lim.append("ub_free is the author's claim; ShaderLab has not verified it")
        return tc, lim

    @tool("create_test_case", "Store a caller-written test case (shaderlab.testcase/1 JSON). Validated; expected values marked agent_supplied.",
          idempotent=True)
    def create_test_case(
        self,
        testcase: Annotated[dict, Field(description="shaderlab.testcase/1 object: shader{source,entry,profile}, dispatch, buffers, expect")],
        mode: Mode = "compact",
    ) -> dict:
        tc, lim = self._admit_testcase(testcase)
        tc_id = testcase_id(tc)
        self.store.put_testcase(tc_id, tc)
        return self._env(mode, "create_test_case", op_id=tc_id, verdict="created",
                         summary=f"{tc_id}: {tc['title']} ({len(tc['buffers'])} buffers, oracle {tc['oracle']['kind']})",
                         obs={"testcase_id": tc_id, "oracle": tc["oracle"]["kind"], "origin": tc["origin"]["kind"],
                              "ub_free": tc["semantics"].get("ub_free")},
                         limitations=lim or None,
                         next_actions=["execute_test_case"] if is_verified_generated(tc) else ["execute_test_case(adapter='warp')"])

    # ================================================================ execution
    @tool("execute_test_case", "Compile -> validate -> run on one D3D12 adapter -> compare with expected values. Persists a run record.")
    def execute_test_case(
        self,
        testcase_id: Annotated[str, Field(description="tc_<16 hex> from generate_test_case / create_test_case")],
        adapter: Annotated[str | None, Field(description="hw:0 | warp (policy-limited); default from config")] = None,
        args: Annotated[list[str] | None, Field(description="allow-listed DXC args, e.g. ['-O0']")] = None,
        iterations: Annotated[int, Field(description="independent dispatches; outputs must agree (1..100)")] = 3,
        toolchain: Annotated[str, Field(description="registered toolchain name")] = "default",
        experiment_id: Annotated[str | None, Field(description="link the run to this experiment")] = None,
        mode: Mode = "compact",
    ) -> dict:
        self._check_experiment(experiment_id)
        tc = self._load_tc(testcase_id)
        rec = self._execute_core(tc, testcase_id, adapter=adapter, args=args, iterations=iterations,
                                 toolchain_name=toolchain, experiment_id=experiment_id, parent_id=None,
                                 tool_name="execute_test_case")
        return self._run_envelope(rec, mode, "execute_test_case")

    @tool("run_differential_test", "Run one test case under several configs (adapter x DXC args) and compare outputs with the oracle and each other.")
    def run_differential_test(
        self,
        testcase_id: Annotated[str, Field(description="tc_<16 hex>")],
        configs: Annotated[list[dict] | None, Field(description="[{adapter, args}] (max 6); default: hw:0 -O3, warp -O3, hw:0 -O0")] = None,
        iterations: Annotated[int, Field(description="iterations per config (1..20)")] = 2,
        experiment_id: Annotated[str | None, Field(description="link runs to this experiment")] = None,
        mode: Mode = "compact",
    ) -> dict:
        self._check_experiment(experiment_id)
        tc = self._load_tc(testcase_id)
        _int_arg("iterations", iterations, 1, 20)
        if configs is None:
            configs = [{"adapter": self.config.default_adapter, "args": ["-O3"]}, {"adapter": "warp", "args": ["-O3"]},
                       {"adapter": self.config.default_adapter, "args": ["-O0"]}]
            configs = [c for c in configs if c["adapter"] in self.config.allowed_adapters]
        if not isinstance(configs, list) or not 2 <= len(configs) <= 6:
            raise ShaderLabError(E_LIMIT, "need 2..6 configs")
        norm = []
        for c in configs:
            if not isinstance(c, dict) or set(c) - {"adapter", "args"}:
                raise ShaderLabError(E_INPUT, "each config is {adapter, args}")
            adapter = c.get("adapter") or self.config.default_adapter
            self.backend.check_adapter_allowed(adapter)
            args = sanitize_args(c.get("args"), self.config.limits.max_compile_args)
            self._check_args_for_tc(tc, args)
            norm.append({"adapter": adapter, "args": args, "profile": tc["shader"]["profile"]})
        hw = [c for c in norm if c["adapter"] != "warp"]
        if hw and not is_verified_generated(tc):
            covered = {tuple(_defines(c["args"])) for c in norm if c["adapter"] == "warp"}
            missing = [c for c in hw if tuple(_defines(c["args"])) not in covered and not self._warp_completed(testcase_id, c["args"])]
            if missing:
                raise ShaderLabError(E_POLICY, f"{_cfg_label(missing[0])} needs a WARP run of this (not generator-verified) test case",
                                     "add a warp config with the same -D defines, or run execute_test_case on warp first")
        parent = new_id("diff")
        # WARP configs run first: a hang shows up there (as a timeout) before any hardware dispatch.
        order = sorted(range(len(norm)), key=lambda k: norm[k]["adapter"] != "warp")
        results: dict[int, dict] = {}
        for k in order:
            c = norm[k]
            try:
                results[k] = self._execute_core(tc, testcase_id, adapter=c["adapter"], args=c["args"], iterations=iterations,
                                                toolchain_name="default", experiment_id=experiment_id, parent_id=parent,
                                                tool_name="run_differential_test")
            except ShaderLabError as exc:
                if exc.code != E_POLICY or c["adapter"] == "warp":
                    raise
                results[k] = {"skipped": exc.message[:200], "config": c}
        children = [results[k] for k in range(len(norm)) if "run_id" in results[k]]
        rows = []
        groups: dict[str, list[str]] = {}
        for k in range(len(norm)):
            rec = results[k]
            label = _cfg_label(rec["config"])
            if "skipped" in rec:
                rows.append({"cfg": label, "run": None, "verdict": "skipped", "reason": rec["skipped"]})
                continue
            out_key = canonical_json(rec.get("outputs_sha256") or {}) if rec.get("outputs_sha256") else None
            rows.append({"cfg": label, "run": rec["run_id"], "verdict": rec["verdict"],
                         "mismatch": (rec["stages"].get("compare") or {}).get("mismatches"),
                         "out": (sha256_hex(out_key.encode())[:12] if out_key else None)})
            if out_key:
                groups.setdefault(sha256_hex(out_key.encode())[:12], []).append(label)
        verdicts = {r["verdict"] for r in rows}
        heur: list[str] = []
        has_oracle = bool(tc["expect"])
        errors = [r for r in rows if r["verdict"] not in COMPLETED_VERDICTS]
        nondet = [r["cfg"] for r in rows if r["verdict"] == "nondeterministic"]
        if errors:
            verdict = "error"
            summary = f"{len(errors)}/{len(rows)} configs did not produce outputs: " + "; ".join(f"{r['cfg']}: {r['verdict']}" for r in errors)
        elif nondet:
            # Output groups use the first iteration only, so agreement would hide this.
            verdict = "nondeterministic"
            summary = (f"NONDETERMINISTIC: outputs vary across iterations in {nondet}; "
                       f"{len(groups)} distinct first-iteration output set(s); cross-config comparison is not meaningful")
            heur.append("Iteration-to-iteration variation usually means a data race or uninitialised read in the test; "
                        "treat any divergence as unexplained until the test is made deterministic.")
        elif len(groups) > 1:
            verdict = "divergent"
            summary = f"DIVERGENT: {len(groups)} distinct output sets across {len(rows)} configs"
            if has_oracle:
                good = [r["cfg"] for r in rows if r["verdict"] == "pass"]
                bad = [r["cfg"] for r in rows if r["verdict"] != "pass"]
                summary += f"; match oracle: {good or 'none'}; differ: {bad}"
                if len(bad) == 1 and good:
                    heur.append(f"Divergence is isolated to [{bad[0]}]. Candidate causes (unproven): DXC code generation for "
                                "that option set, or the driver's compilation of that DXIL. Reduce the case and re-run before "
                                "attributing a root cause.")
        elif verdicts == {"pass"}:
            verdict = "agree_pass"
            summary = f"AGREE: all {len(rows)} configs match the oracle exactly"
        elif has_oracle and verdicts == {"mismatch"}:
            verdict = "agree_mismatch"
            summary = f"AGREE_MISMATCH: all {len(rows)} configs agree with each other but differ from the oracle"
            heur.append("All implementations agree against the oracle. Most likely the test/oracle is wrong or relies on "
                        "behaviour the oracle models differently; a shared front-end defect is a less likely alternative.")
        elif not has_oracle:
            verdict = "agree"
            summary = f"AGREE: all {len(rows)} configs produced identical outputs (no oracle comparison)"
        else:  # identical outputs cannot both pass and mismatch the same oracle
            verdict = "error"
            summary = f"INCONSISTENT: identical outputs with mixed oracle verdicts {sorted(verdicts)}; please report this"
        parent_rec = {"schema": "shaderlab.run/1", "run_id": parent, "tool": "run_differential_test", "created": utcnow(),
                      "testcase_id": testcase_id, "experiment_id": experiment_id, "parent_id": None,
                      "children": [r["run_id"] for r in children], "rows": rows, "groups": groups,
                      "verdict": verdict, "summary": summary, "heuristics": heur, "config_key": None}
        self.store.insert_run(parent_rec)
        return self._env(mode, "run_differential_test", op_id=parent, verdict=verdict, summary=summary,
                         obs={"tc": testcase_id, "configs": rows, "distinct_outputs": len(groups)}, heuristics=heur or None,
                         evidence=[parent] + [r["run_id"] for r in children],
                         limitations=["agreement across configs is not proof of correctness; WARP is not ground truth"],
                         next_actions=(["compare_results", "export_reproducer", "record_hypothesis"]
                                       if verdict in ("divergent", "agree_mismatch") else ["record_result"]),
                         detail={"groups": groups}, raw=parent_rec)

    # ================================================================ results
    @tool("get_run", "Targeted retrieval from a stored run: summary | mismatches | diagnostics | validation | execution | provenance | config | children.",
          read_only=True, idempotent=True)
    def get_run(
        self,
        run_id: Annotated[str, Field(description="run_... or diff_... id")],
        section: Annotated[Literal["summary", "mismatches", "diagnostics", "validation", "execution", "provenance", "config", "children"],
                           Field(description="which part of the record to return")] = "summary",
        offset: Annotated[int, Field(description="pagination offset for list sections")] = 0,
        limit: Annotated[int, Field(description="page size for list sections")] = 20,
        mode: Mode = "compact",
    ) -> dict:
        if not isinstance(run_id, str) or not re.match(r"^[a-z]{2,8}_[0-9a-z]{1,40}$", run_id):
            raise ShaderLabError(E_INPUT, "run_id must look like run_<hex>, diff_<hex> or repro_<hex>")
        rec = self.store.get_run(run_id)
        # Page sizes are capped per mode so a page always fits the response budget (next_offset stays exact).
        cap = {"compact": 16, "standard": 80}.get(mode, 200)
        limit = min(_int_arg("limit", limit, 1, 200), cap)
        offset = _int_arg("offset", offset, 0, 1 << 31)
        st = rec.get("stages", {})
        data: Any

        def page(items: list) -> tuple[list, int | None]:
            chunk = items[offset: offset + limit]
            return chunk, (offset + len(chunk) if offset + len(chunk) < len(items) else None)

        if section == "summary":
            data = {k: rec.get(k) for k in ("verdict", "summary", "testcase_id", "experiment_id", "parent_id", "created")}
            if rec.get("children"):
                data["children"] = len(rec["children"])
        elif section == "mismatches":
            first = (st.get("compare") or {}).get("first", [])
            chunk, nxt = page(first)
            data = {"total": (st.get("compare") or {}).get("mismatches"), "recorded": len(first),
                    "items": [{**m, "expected": f"0x{m['expected']:08x}", "actual": f"0x{m['actual']:08x}", "xor": f"0x{m['xor']:08x}"}
                              for m in chunk], "next_offset": nxt,
                    "note": "only the first 64 mismatches are recorded; fetch full output buffers with get_artifact"}
        elif section == "diagnostics":
            comp = st.get("compile") or {}
            chunk, nxt = page(comp.get("diagnostics", []))
            data = {"errors": comp.get("errors"), "warnings": comp.get("warnings"),
                    "items": [d | {"msg": d["msg"][:300]} for d in chunk], "next_offset": nxt, "stderr": comp.get("stderr")}
        elif section == "validation":
            data = st.get("validate")
        elif section == "execution":
            exe = dict(st.get("execute") or {})
            data = exe
        elif section == "provenance":
            data = {"toolchain": rec.get("toolchain"), "env_id": rec.get("env_id"), "inputs_sha256": rec.get("inputs_sha256"),
                    "outputs_sha256": rec.get("outputs_sha256"), "config_key": rec.get("config_key")}
        elif section == "config":
            data = rec.get("config")
        elif section == "children":
            chunk, nxt = page(rec.get("rows") or [])
            data = {"rows": chunk, "next_offset": nxt, "groups": rec.get("groups")}
        else:
            raise ShaderLabError(E_INPUT, f"unknown section {section}")
        return self._env(mode, "get_run", op_id=run_id, verdict=rec.get("verdict"), summary=rec.get("summary", ""),
                         obs={"section": section, "data": data}, evidence=[run_id])

    @tool("get_artifact", "Paginated read of a stored artifact (text lines, or uint32 values for output buffers).",
          read_only=True, idempotent=True)
    def get_artifact(
        self,
        artifact_id: Annotated[str, Field(description="sha256:<hex>")],
        offset: Annotated[int, Field(description="first line / element")] = 0,
        limit: Annotated[int, Field(description="lines or elements to return")] = 60,
        grep: Annotated[str | None, Field(description="literal substring filter for text artifacts; '|' separates alternatives")] = None,
        mode: Mode = "compact",
    ) -> dict:
        artifact_id = self.store.resolve_artifact(artifact_id)
        info = self.store.artifact_info(artifact_id)
        data = self.store.get_bytes(artifact_id)
        kind = info["kind"]
        if kind == "buffer_u32":
            vals = decode_u32(data)
            # ~13 bytes per value in JSON; cap so the page fits the mode's response budget.
            cap = {"compact": 160, "standard": 900}.get(mode, 1024)
            limit = min(_int_arg("limit", limit, 1, 1024), cap)
            offset = _int_arg("offset", offset, 0, 1 << 31)
            page = vals[offset: offset + limit]
            obs = {"kind": kind, "count": len(vals), "offset": offset, "values_hex": [f"0x{v:08x}" for v in page],
                   "next_offset": offset + limit if offset + limit < len(vals) else None}
            summary = f"{kind}: {len(vals)} uint32 values; showing {len(page)}"
        elif kind in ("dxil", "dxil_signed"):
            obs = {"kind": kind, "size": info["size"], "meta": info["meta"]}
            summary = f"{kind}: {info['size']} bytes (binary; use inspect_shader for IR)"
        else:
            page = self._page_lines(data.decode("utf-8", "replace"), grep, offset, limit, self._page_chars(mode))
            obs = {"kind": kind, "size": info["size"], "lines": page["lines"], "next_offset": page["next_offset"]}
            summary = f"{kind}: {page['matched']} line(s); showing {len(page['lines'])}"
        return self._env(mode, "get_artifact", summary=summary, obs=obs, artifacts={"self": artifact_id})

    @tool("compare_results", "Lane-by-lane comparison of the output buffers of two runs, plus config/provenance differences.",
          read_only=True, idempotent=True)
    def compare_results(
        self,
        run_a: Annotated[str, Field(description="first run id")],
        run_b: Annotated[str, Field(description="second run id")],
        mode: Mode = "compact",
    ) -> dict:
        a, b = self.store.get_run(run_a), self.store.get_run(run_b)
        oa, ob = a.get("outputs") or {}, b.get("outputs") or {}
        if not oa or not ob:
            raise ShaderLabError(E_INPUT, "both runs need output buffers (pass / mismatch / executed verdicts)")
        slots = {}
        total_diff = 0
        for slot in sorted(set(oa) & set(ob)):
            va = decode_u32(self.store.get_bytes(oa[slot]))
            vb = decode_u32(self.store.get_bytes(ob[slot]))
            if len(va) != len(vb):
                slots[slot] = {"comparable": False, "len_a": len(va), "len_b": len(vb)}
                continue
            c = compare_exact(va, vb, max_report=8)
            total_diff += c["mismatches"]
            slots[slot] = {"lanes": c["lanes"], "differ": c["mismatches"],
                           "first": [{"lane": m["lane"], "a": f"0x{m['expected']:08x}", "b": f"0x{m['actual']:08x}"} for m in c["first"]]}
        cfg_diff = {k: [a["config"].get(k), b["config"].get(k)] for k in a.get("config", {}) if a["config"].get(k) != b.get("config", {}).get(k)}
        ad = (a["stages"].get("execute") or {}).get("adapter") or {}
        bd = (b["stages"].get("execute") or {}).get("adapter") or {}
        prov_diff = {}
        for k in ("description", "driver_version", "pci"):
            if ad.get(k) != bd.get(k):
                prov_diff[f"adapter.{k}"] = [ad.get(k), bd.get(k)]
        if a["toolchain"]["id"] != b["toolchain"]["id"]:
            prov_diff["toolchain"] = [a["toolchain"]["id"], b["toolchain"]["id"]]
        same_tc = a.get("testcase_id") == b.get("testcase_id")
        only = sorted(set(oa) ^ set(ob))
        incomparable = [s for s, v in slots.items() if not v.get("comparable", True)]
        if not slots:
            verdict, summary = "not_comparable", "NOT_COMPARABLE: the runs share no output slots"
        elif total_diff == 0 and not incomparable and not only:
            verdict, summary = "identical", f"IDENTICAL outputs ({', '.join(slots)})"
        else:
            verdict = "different"
            parts = []
            if total_diff:
                parts.append(f"{total_diff} lane(s) differ in {', '.join(s for s, v in slots.items() if v.get('differ'))}")
            if incomparable:
                parts.append(f"size differs in {', '.join(incomparable)}")
            if only:
                parts.append(f"slots present in one run only: {', '.join(only)}")
            summary = "DIFFERENT: " + "; ".join(parts)
        lim = None if same_tc else ["runs use different test cases; lane comparison may be meaningless"]
        return self._env(mode, "compare_results", verdict=verdict, summary=summary,
                         obs={"slots": slots, "config_diff": cfg_diff, "provenance_diff": prov_diff, "same_testcase": same_tc},
                         evidence=[run_a, run_b], limitations=lim)

    # ================================================================ reproduction
    @tool("export_reproducer", "Write a self-contained reproducer bundle (test case + configs + provenance + observed hashes) for a run.",
          idempotent=True)
    def export_reproducer(
        self,
        run_id: Annotated[str, Field(description="run_... or diff_... id")],
        mode: Mode = "compact",
    ) -> dict:
        rec = self.store.get_run(run_id)
        records = [self.store.get_run(c) for c in rec["children"]] if rec.get("children") else [rec]
        tc = self.store.get_testcase(rec["testcase_id"])
        runs = []
        for r in records:
            exe = r["stages"].get("execute") or {}
            runs.append({"run_id": r["run_id"], "config": r["config"], "observed": {
                "verdict": r["verdict"], "outputs_sha256": r.get("outputs_sha256"),
                "mismatches": (r["stages"].get("compare") or {}).get("mismatches"),
                "adapter": {k: (exe.get("adapter") or {}).get(k) for k in ("description", "vendor_id", "device_id", "driver_version", "pci")},
                "bindings": exe.get("bindings"),
                "toolchain": r["toolchain"]}})
        bundle = {"schema": "shaderlab.reproducer/1", "source_run": run_id, "created": utcnow(),
                  "testcase_id": rec["testcase_id"], "testcase": tc, "runs": runs,
                  "env_id": records[0].get("env_id"), "shaderlab_version": __version__,
                  "how_to_reproduce": "shaderlab reproduce_run --bundle <this file>  (or MCP tool reproduce_run)"}
        art = self.store.put_json(bundle, "reproducer")
        out_dir = self.config.home / "reproducers"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{run_id}.json"
        path.write_text(json.dumps(bundle, indent=1), encoding="utf-8")
        return self._env(mode, "export_reproducer", op_id=run_id, verdict="exported",
                         summary=f"reproducer for {run_id}: {len(runs)} config(s), test case {rec['testcase_id']}",
                         obs={"path": str(path), "configs": [_cfg_label(r["config"]) for r in runs]},
                         artifacts={"bundle": art}, next_actions=["reproduce_run"])

    @tool("reproduce_run", "Re-execute a reproducer bundle (file path or artifact id) and check verdicts and output hashes match.")
    def reproduce_run(
        self,
        bundle: Annotated[str, Field(description="path to a reproducer JSON inside the workspace, or its sha256: artifact id")],
        mode: Mode = "compact",
    ) -> dict:
        if not isinstance(bundle, str) or len(bundle) > 1024:
            raise ShaderLabError(E_INPUT, "bundle must be a path or sha256: id")
        if bundle.startswith("sha256:"):
            data = self.store.get_json(bundle, kinds=("reproducer",))
        else:
            try:
                data = json.loads(self._safe_input_path(bundle).read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ShaderLabError(E_INPUT, "bundle file is not valid JSON") from None
        if not isinstance(data, dict) or data.get("schema") != "shaderlab.reproducer/1":
            raise ShaderLabError(E_INPUT, "not a shaderlab.reproducer/1 bundle")
        runs = data.get("runs")
        if not isinstance(runs, list) or not 1 <= len(runs) <= 6 or not all(
                isinstance(r, dict) and isinstance(r.get("config"), dict) and isinstance(r.get("observed"), dict) for r in runs):
            raise ShaderLabError(E_INPUT, "bundle.runs must hold 1..6 {config, observed} entries")
        # Same admission as create_test_case: bundle labels (oracle, origin, ub_free) are not trusted.
        tc, admit_lim = self._admit_testcase(data.get("testcase"))
        tc_id = testcase_id(tc)
        self.store.put_testcase(tc_id, tc)
        rows = []
        parent = new_id("repro")
        # WARP configs first, as in run_differential_test: a hardware config of a case that is not
        # generator-verified is only allowed once WARP has completed it.
        for r in sorted(runs, key=lambda r: r["config"].get("adapter") != "warp"):
            cfg = r["config"]
            label = _cfg_label({"adapter": cfg.get("adapter"), "args": cfg.get("args") or [], "profile": tc["shader"]["profile"]})
            try:
                rec = self._execute_core(tc, tc_id, adapter=cfg.get("adapter"), args=cfg.get("args"), iterations=cfg.get("iterations", 1),
                                         toolchain_name=cfg.get("toolchain", "default"), experiment_id=None, parent_id=parent,
                                         tool_name="reproduce_run")
            except ShaderLabError as exc:
                if exc.code != E_POLICY or cfg.get("adapter") == "warp":
                    raise
                rows.append({"cfg": label, "original": r.get("run_id"), "rerun": None, "verdict": "skipped",
                             "reproduced": "skipped", "reason": exc.message[:200]})
                continue
            obs_old = r["observed"]
            old_adapter = obs_old.get("adapter") or {}
            old_tch = (obs_old.get("toolchain") or {}).get("id")
            same_verdict = rec["verdict"] == obs_old.get("verdict")
            same_out = rec.get("outputs_sha256") == obs_old.get("outputs_sha256")
            new_adapter = (rec["stages"].get("execute") or {}).get("adapter") or {}
            drift = {k: [old_adapter.get(k), new_adapter.get(k)] for k in ("description", "driver_version", "pci")
                     if old_adapter.get(k) != new_adapter.get(k)}
            if old_tch != rec["toolchain"]["id"]:
                drift["toolchain"] = [old_tch, rec["toolchain"]["id"]]
            new_bindings = (rec["stages"].get("execute") or {}).get("bindings")
            if obs_old.get("bindings") is not None and obs_old.get("bindings") != new_bindings:
                drift["bindings"] = [obs_old.get("bindings"), new_bindings]  # UAV views differ: bounds differ
            rows.append({"cfg": label, "original": r.get("run_id"), "rerun": rec["run_id"], "verdict": rec["verdict"],
                         "reproduced": "exact" if same_verdict and same_out else ("verdict_only" if same_verdict else "no"),
                         "drift": drift or None})
        notes = list(admit_lim)
        if tc_id != data.get("testcase_id"):
            notes.append("test case id changed on admission; contents were normalised or labels downgraded")
        done = [r for r in rows if r["reproduced"] != "skipped"]
        n_exact = sum(r["reproduced"] == "exact" for r in done)
        if done and n_exact == len(done) == len(rows):
            verdict = "reproduced"
        elif any(r["reproduced"] in ("exact", "verdict_only") for r in done):
            verdict = "partially_reproduced"
        else:
            verdict = "not_reproduced"
        skipped = len(rows) - len(done)
        summary = (f"{verdict.upper()}: {n_exact}/{len(rows)} configs reproduced exactly (verdict + output hashes)"
                   + (f"; {skipped} skipped by policy" if skipped else ""))
        reruns = [r["rerun"] for r in rows if r["rerun"]]
        self.store.insert_run({"schema": "shaderlab.run/1", "run_id": parent, "tool": "reproduce_run", "created": utcnow(),
                               "testcase_id": tc_id, "experiment_id": None, "parent_id": None,
                               "source_run": data.get("source_run"), "children": reruns, "rows": rows,
                               "verdict": verdict, "summary": summary, "config_key": None})
        return self._env(mode, "reproduce_run", op_id=parent, verdict=verdict, summary=summary,
                         obs={"source_run": data.get("source_run"), "testcase_id": tc_id, "rows": rows},
                         evidence=[parent] + reruns, limitations=notes or None)

    # ================================================================ experiment memory
    @tool("start_experiment", "Open an experiment (a research question) to which runs and hypotheses are linked. Persists across sessions.")
    def start_experiment(
        self,
        title: Annotated[str, Field(description="short title, e.g. 'udiv mismatch at -O0'")],
        question: Annotated[str | None, Field(description="the question this experiment answers")] = None,
        mode: Mode = "compact",
    ) -> dict:
        if not title.strip() or len(title) > 200 or (question and len(question) > 2000):
            raise ShaderLabError(E_INPUT, "title 1..200 chars, question <= 2000 chars")
        related = [{"id": e["id"], "title": e["title"]} for e in self.store.search_experiments(title, 3)]
        exp_id = self.store.create_experiment(title.strip(), question)
        return self._env(mode, "start_experiment", op_id=exp_id, verdict="created", summary=f"{exp_id}: {title.strip()}",
                         obs={"experiment_id": exp_id, "possibly_related": related or None},
                         next_actions=["record_hypothesis", "execute_test_case(experiment_id=...)"])

    @tool("record_hypothesis", "Record a falsifiable hypothesis under an experiment (status starts 'open').")
    def record_hypothesis(
        self,
        experiment_id: Annotated[str, Field(description="exp_... id")],
        statement: Annotated[str, Field(description="falsifiable statement")],
        mode: Mode = "compact",
    ) -> dict:
        if not statement.strip() or len(statement) > 2000:
            raise ShaderLabError(E_INPUT, "statement must be 1..2000 chars")
        hyp_id = self.store.add_hypothesis(experiment_id, statement.strip())
        return self._env(mode, "record_hypothesis", op_id=hyp_id, verdict="open", summary=f"{hyp_id} recorded under {experiment_id}",
                         obs={"hypothesis_id": hyp_id}, next_actions=["execute_test_case", "run_differential_test", "record_result"])

    @tool("record_result", "Resolve a hypothesis as supported | rejected | inconclusive. Supported/rejected require evidence run ids.")
    def record_result(
        self,
        hypothesis_id: Annotated[str, Field(description="hyp_... id")],
        status: Annotated[Literal["supported", "rejected", "inconclusive"], Field(description="resolution")],
        run_ids: Annotated[list[str] | None, Field(description="run/diff ids that justify the resolution")] = None,
        note: Annotated[str | None, Field(description="one-paragraph reasoning")] = None,
        mode: Mode = "compact",
    ) -> dict:
        run_ids = list(run_ids or [])
        if status in ("supported", "rejected") and not run_ids:
            raise ShaderLabError(E_INPUT, f"'{status}' needs at least one evidence run id", "use 'inconclusive' if there is no evidence yet")
        missing = [r for r in run_ids if not self.store.run_exists(r)]
        if missing:
            raise ShaderLabError(E_NOT_FOUND, f"unknown run ids: {missing}")
        if note and len(note) > 4000:
            raise ShaderLabError(E_INPUT, "note must be <= 4000 chars")
        self.store.resolve_hypothesis(hypothesis_id, status, note, run_ids)
        exp_id = self.store.get_hypothesis(hypothesis_id)["experiment_id"]
        linked = self.store.link_runs(exp_id, run_ids)
        return self._env(mode, "record_result", op_id=hypothesis_id, verdict=status,
                         summary=f"{hypothesis_id} -> {status} ({len(run_ids)} evidence run(s))", evidence=run_ids or None,
                         obs={"experiment_id": exp_id, "newly_linked_runs": linked} if linked else None)

    @tool("get_experiment_evidence", "Everything recorded for an experiment: hypotheses with status, linked runs and verdict counts.",
          read_only=True, idempotent=True)
    def get_experiment_evidence(
        self,
        experiment_id: Annotated[str, Field(description="exp_... id")],
        offset: Annotated[int, Field(description="run list offset")] = 0,
        limit: Annotated[int, Field(description="run list page size")] = 20,
        mode: Mode = "compact",
    ) -> dict:
        exp = self.store.get_experiment(experiment_id)
        hyps = self.store.hypotheses_for(experiment_id)
        counts = self.store.count_runs_for_experiment(experiment_id)
        runs = self.store.runs_for_experiment(experiment_id, max(0, offset), max(1, min(limit, 100)))
        obs = {
            "title": exp["title"], "question": exp["question"],
            "hypotheses": [{"id": h["id"], "status": h["status"], "statement": h["statement"][:300],
                            "evidence": h["run_ids"], "note": (h["note"] or "")[:300] or None} for h in hyps],
            "run_verdicts": counts,
            "runs": [{"id": r["id"], "verdict": r["verdict"], "tc": r["testcase_id"], "summary": (r["summary"] or "")[:160]} for r in runs],
        }
        open_h = sum(h["status"] == "open" for h in hyps)
        return self._env(mode, "get_experiment_evidence", op_id=experiment_id,
                         summary=f"{exp['title']}: {len(hyps)} hypotheses ({open_h} open), {sum(counts.values())} runs",
                         obs=obs, evidence=[r["id"] for r in runs])

    @tool("find_related_experiments", "Keyword search over past experiments, hypotheses, notes and linked test case ids (empty query = recent).",
          read_only=True, idempotent=True)
    def find_related_experiments(
        self,
        query: Annotated[str, Field(description="keywords, e.g. 'udiv O0 mismatch' or a tc_ id")] = "",
        limit: Annotated[int, Field(description="max results")] = 10,
        mode: Mode = "compact",
    ) -> dict:
        found = self.store.search_experiments(query[:200], max(1, min(limit, 50)))
        rows = []
        for e in found:
            hyps = self.store.hypotheses_for(e["id"])
            rows.append({"id": e["id"], "title": e["title"], "updated": e["updated"], "matched": e.get("matched"),
                         "hypotheses": {s: sum(h["status"] == s for h in hyps) for s in ("open", "supported", "rejected", "inconclusive")
                                        if any(h["status"] == s for h in hyps)},
                         # Enough to resume after a context reset without a second call in the common case.
                         "conclusions": [{"hyp": h["id"], "status": h["status"], "statement": h["statement"][:120],
                                          "note": (h["note"] or "")[:160] or None, "evidence": len(h["run_ids"])}
                                         for h in hyps if h["status"] != "open"][-3:] or None})
        return self._env(mode, "find_related_experiments", summary=f"{len(rows)} experiment(s) found", obs={"experiments": rows},
                         next_actions=["get_experiment_evidence"] if rows else ["start_experiment"])


# ==================================================================== host helpers

def _cpu_name() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except OSError:
        return platform.processor()


def _ram_gb() -> float:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(m)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return round(m.ullTotalPhys / 2**30, 1)


def _logical_cpus() -> int:
    import os

    return os.cpu_count() or 0


def _nvidia_smi(config: Config) -> list[dict] | None:
    """Read-only query. ShaderLab never calls nvidia-smi with any setter flag."""
    found = which_absolute("nvidia-smi.exe")
    if not found:
        return None
    exe = str(found)
    fields = "index,pci.bus_id,power.limit,power.default_limit,pcie.link.width.current,pcie.link.width.max,pcie.link.gen.max,temperature.gpu"
    try:
        res = run_bounded([exe, f"--query-gpu={fields}", "--format=csv,noheader,nounits"], cwd=Path(exe).parent,
                          timeout_s=20, memory_bytes=config.limits.compile_memory_bytes)
    except OSError:
        return None
    if res.returncode != 0:
        return None
    rows = []
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 8:
            idx, bus, pl, pdef, wcur, wmax, gmax, temp = parts
            rows.append({"idx": idx, "pci": bus[-12:].lower(), "power_limit_w": pl, "default_limit_w": pdef,
                         "pcie_width": f"x{wcur}/x{wmax}", "pcie_gen_max": gmax, "temp_c": temp})
    return rows or None
