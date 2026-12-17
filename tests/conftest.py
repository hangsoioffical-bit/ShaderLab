from __future__ import annotations

import json
from pathlib import Path

import pytest

from shaderlab.api import ShaderLab
from shaderlab.backend_d3d12 import find_runner
from shaderlab.config import load_config
from shaderlab.errors import ShaderLabError
from shaderlab.toolchain import discover


def _native_available() -> bool:
    try:
        cfg = load_config(Path.cwd() / ".shaderlab-probe")
        find_runner(cfg)
        discover(cfg)
        return True
    except (ShaderLabError, OSError):
        return False


NATIVE = _native_available()
requires_native = pytest.mark.skipif(not NATIVE, reason="needs built D3D12 runner and DXC")


@pytest.fixture()
def lab(tmp_path: Path):
    inst = ShaderLab(home=tmp_path / "home")
    yield inst
    inst.close()


@pytest.fixture()
def lab_factory(tmp_path: Path):
    made = []

    def make(config: dict | None = None, name: str = "home"):
        home = tmp_path / name
        home.mkdir(parents=True, exist_ok=True)
        if config:
            (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        inst = ShaderLab(home=home)
        made.append(inst)
        return inst

    yield make
    for inst in made:
        inst.close()
