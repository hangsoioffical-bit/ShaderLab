"""D3D12 execution backend: drives the native runner in a bounded process."""

from __future__ import annotations

import json
import msvcrt
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import REPO_ROOT, Config
from .errors import E_BACKEND, E_BUSY, E_POLICY, ShaderLabError
from .sandbox import ProcResult, run_bounded

RUNNER_NAME = "shaderlab-d3d12-runner.exe"


def find_runner(config: Config) -> Path:
    candidates = []
    if config.runner_path:
        candidates.append(config.runner_path)
    candidates += [
        REPO_ROOT / "build" / "native" / "Release" / RUNNER_NAME,
        REPO_ROOT / "build" / "native" / RUNNER_NAME,
    ]
    for c in candidates:
        if c.is_file():
            return c
    raise ShaderLabError(
        E_BACKEND,
        "D3D12 runner executable not found",
        "build it: cmake -S native/d3d12_runner -B build/native -A x64 && cmake --build build/native --config Release",
    )


@dataclass
class RunnerCall:
    doc: dict
    proc: ProcResult


class D3D12Backend:
    def __init__(self, config: Config):
        self.config = config
        self.runner = find_runner(config)
        self._adapters: list[dict] | None = None

    # ------------------------------------------------------------ helpers
    def _call(self, args: list[str], cwd: Path, out_json: Path, timeout_s: float) -> RunnerCall:
        argv = [str(self.runner), *args, "--out", str(out_json)]
        out_json.unlink(missing_ok=True)  # never read back a stale result
        proc = run_bounded(argv, cwd=cwd, timeout_s=timeout_s, memory_bytes=self.config.limits.runner_memory_bytes)
        doc: dict
        if out_json.is_file():
            try:
                doc = json.loads(out_json.read_text(encoding="utf-8"))
                if not isinstance(doc, dict):
                    raise ValueError("runner JSON is not an object")
            except (ValueError, UnicodeDecodeError, OSError) as exc:
                doc = {"status": "error", "error": {"stage": "runner_output", "message": f"unparseable runner JSON: {exc}"}}
            if doc.get("status") == "ok" and proc.returncode != 0:
                doc = {"status": "error", "error": {"stage": "runner_exit", "exit_code": proc.returncode,
                                                    "message": f"runner wrote a result but exited with {proc.returncode}"}}
        elif proc.timed_out:
            doc = {"status": "error", "error": {"stage": "timeout", "message": f"runner killed after {timeout_s:.0f}s"}}
        else:
            msg = proc.stderr.decode("utf-8", "replace")[-400:] or f"runner exited with {proc.returncode} and no output"
            if proc.memory_limit_suspected:
                msg = f"runner likely exceeded memory limit ({proc.memory_limit_bytes} bytes): " + msg
            doc = {"status": "error", "error": {"stage": "runner_crash", "message": msg, "exit_code": proc.returncode}}
        return RunnerCall(doc=doc, proc=proc)

    # ------------------------------------------------------------ adapters
    def adapters(self, scratch: Path, refresh: bool = False) -> list[dict]:
        if self._adapters is not None and not refresh:
            return self._adapters
        scratch.mkdir(parents=True, exist_ok=True)
        # Capability queries create a D3D12 device, so only allowed adapters get one.
        caps = ",".join(self.config.allowed_adapters) or "none"
        call = self._call(["list-adapters", "--caps", caps], scratch, scratch / "adapters.json", 60)
        if call.doc.get("status") != "ok":
            raise ShaderLabError(E_BACKEND, "adapter enumeration failed: " + json.dumps(call.doc.get("error")))
        self._adapters = call.doc["adapters"]
        return self._adapters

    def check_adapter_allowed(self, selector: str) -> None:
        if selector not in self.config.allowed_adapters:
            raise ShaderLabError(
                E_POLICY,
                f"adapter {selector!r} is not allowed by policy (allowed: {', '.join(self.config.allowed_adapters)})",
                "only a human can change allowed_adapters in config.json",
            )

    # ------------------------------------------------------------ stages
    def validate(self, validator: Path, dxil_path: Path, out_container: Path, workdir: Path) -> RunnerCall:
        return self._call(
            ["validate", "--validator", str(validator), "--in", str(dxil_path), "--out-container", str(out_container)],
            workdir,
            workdir / "validate.json",
            self.config.limits.validate_timeout_s,
        )

    def run(self, job_path: Path, workdir: Path) -> RunnerCall:
        with gpu_lock(self.config.home, self.config.limits.gpu_lock_timeout_s):
            return self._call(["run", "--job", str(job_path)], workdir, workdir / "result.json", self.config.limits.run_timeout_s)


@contextmanager
def gpu_lock(home: Path, timeout_s: float):
    """Serialise GPU work across processes (CLI, MCP server, tests)."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "gpu.lock"
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT)
    deadline = time.monotonic() + timeout_s
    locked = False
    try:
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise ShaderLabError(E_BUSY, "GPU is busy with another ShaderLab job", "retry later") from None
                time.sleep(0.05)
        yield
    finally:
        if locked:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


def write_job(
    path: Path,
    *,
    shader: Path,
    adapter: str,
    groups: list[int],
    iterations: int,
    timeout_ms: int,
    constants: list[int],
    uavs: list[dict],
    expect_pci: str | None = None,
) -> None:
    """uavs: [{slot, bytes, readback, init_file|None}]"""
    lines = [
        "shaderlab-job 1",
        f"shader {shader}",
        f"adapter {adapter}",
        *([f"expect_pci {expect_pci}"] if expect_pci else []),
        "groups {} {} {}".format(*groups),
        f"iterations {iterations}",
        f"timeout_ms {timeout_ms}",
    ]
    if constants:
        lines.append("constants " + " ".join(str(c & 0xFFFFFFFF) for c in constants))
    for u in uavs:
        init = f"file {u['init_file']}" if u.get("init_file") else "zero"
        lines.append(f"uav {u['slot']} {u['bytes']} {1 if u['readback'] else 0} {init}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
