"""Configuration, resource limits and safety policy.

Limits and policy are enforced in code. They can only be changed by a human
editing ``<home>/config.json``; no tool argument can raise them.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from .errors import E_INPUT, ShaderLabError

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Limits:
    source_max_bytes: int = 64 * 1024
    max_buffers: int = 8
    max_buffer_bytes: int = 16 * 1024 * 1024
    max_total_buffer_bytes: int = 64 * 1024 * 1024
    max_groups_per_dim: int = 65535
    max_total_groups: int = 1 << 20
    max_iterations: int = 100
    max_constants: int = 16
    max_compile_args: int = 16
    compile_timeout_s: float = 60.0
    validate_timeout_s: float = 30.0
    run_timeout_s: float = 60.0
    gpu_fence_timeout_ms: int = 10_000
    gpu_lock_timeout_s: float = 120.0
    compile_memory_bytes: int = 2 << 30
    runner_memory_bytes: int = 4 << 30
    response_bytes_compact: int = 4_096
    response_bytes_standard: int = 16_384
    response_bytes_full: int = 65_536
    max_page_lines: int = 400


@dataclass(frozen=True)
class Config:
    home: Path
    dxc_path: Path | None = None
    validator_path: Path | None = None
    runner_path: Path | None = None
    # One GPU by default. hw:1 (the x1-slot GPU on the reference workstation)
    # stays disabled until a human enables it after hardware verification.
    allowed_adapters: tuple[str, ...] = ("hw:0", "warp")
    default_adapter: str = "hw:0"
    # Optional human-set identity pins, e.g. {"hw:0": "0000:01:00.0"}. Without a
    # pin the PCI address seen on first use is recorded and enforced afterwards.
    adapter_pins: dict = field(default_factory=dict)
    # Extra named compilers (e.g. a patched DXC to verify). Human-registered only.
    toolchains: dict = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)

    @property
    def store_path(self) -> Path:
        return self.home / "store.sqlite"


def default_home() -> Path:
    env = os.environ.get("SHADERLAB_HOME")
    return Path(env) if env else Path.cwd() / ".shaderlab"


def load_config(home: Path | str | None = None) -> Config:
    home_path = Path(home) if home else default_home()
    home_path = home_path.resolve()
    cfg = Config(home=home_path)
    file = home_path / "config.json"
    data: dict = {}
    if file.is_file():
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ShaderLabError(E_INPUT, f"cannot parse {file}: {exc}") from exc
    env_dxc = os.environ.get("SHADERLAB_DXC")
    env_runner = os.environ.get("SHADERLAB_RUNNER")
    limits = cfg.limits
    if isinstance(data.get("limits"), dict):
        known = {f.name for f in fields(Limits)}
        overrides = {k: v for k, v in data["limits"].items() if k in known}
        limits = replace(limits, **overrides)
    return replace(
        cfg,
        dxc_path=_opt_path(data.get("dxc_path") or env_dxc),
        validator_path=_opt_path(data.get("validator_path")),
        runner_path=_opt_path(data.get("runner_path") or env_runner),
        allowed_adapters=tuple(data.get("allowed_adapters", cfg.allowed_adapters)),
        default_adapter=data.get("default_adapter", cfg.default_adapter),
        adapter_pins=dict(data.get("adapter_pins", {})),
        toolchains=dict(data.get("toolchains", {})),
        limits=limits,
    )


def _opt_path(value: str | None) -> Path | None:
    return Path(value) if value else None
