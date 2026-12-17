# ShaderLab

Agent-native GPU research and shader-compiler correctness toolkit.

ShaderLab gives AI coding agents (Claude Code, Codex, local LLM agents, …) and humans a small set of
composable tools that **compile, validate, execute and verify** HLSL compute shaders on Direct3D 12,
compare results against independent oracles, and keep every result as persistent, reproducible evidence.

> Status: v0.1 research prototype. Windows x64 only. The vertical slice
> (tool → compile → validate → execute → compare → persist → compact JSON → reproduce) is implemented
> and tested. The agent evaluation benchmark is designed but has **not** been run yet — see
> [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md).

## Why

An agent debugging a miscompile normally reads thousands of lines of compiler output and guesses.
ShaderLab answers narrow questions with measurements:

```json
{"v":"shaderlab/1","tool":"execute_test_case","op":"run_1a2844f2f3a797341","status":"ok","verdict":"pass",
 "summary":"PASS: 256/256 lanes match reference_interpreter on hw:0 (NVIDIA GeForce RTX 3060, pci 0000:01:00.0, drv 32.0.16.1088); 3/3 iterations identical",
 "obs":{"tc":"tc_3b170e6901e8b9e5","cfg":"hw:0 (default -O3) cs_6_0","lanes":256,"mismatch":0,"deterministic":true,"gpu_us_med":1.024},
 "conf":{"basis":"exact match against independent reference interpreter","lanes":256},
 "ev":["run_1a2844f2f3a797341"],"art":{"dxil":"sha256:1c3193cb05d131c6","out_u1":"sha256:8a2e744a3670d802"},
 "lim":["Evidence covers this input set and configuration only."],"next":["run_differential_test","record_result"]}
```

## Requirements

* Windows 10/11 x64 with a D3D12 GPU (WARP works without one)
* Windows SDK 10.0.26100 or newer (provides `dxc.exe`, `dxcompiler.dll`, `dxil.dll`, D3D12 headers)
* Visual Studio 2022 Build Tools (C++), CMake ≥ 3.20
* Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/)

## Install

```powershell
uv sync
cmake -S native/d3d12_runner -B build/native -G "Visual Studio 17 2022" -A x64
cmake --build build/native --config Release
uv run shaderlab get_capabilities
uv run pytest -q
```

## Use

CLI (one JSON envelope per call):

```powershell
uv run shaderlab generate_test_case --seed 7
uv run shaderlab execute_test_case --testcase-id tc_… --mode standard
uv run shaderlab run_differential_test --testcase-id tc_…
uv run shaderlab tools                     # list all tools
```

MCP (stdio): see [examples/mcp](examples/mcp) for Claude Code and Codex configurations.

Python:

```python
from shaderlab.api import ShaderLab
lab = ShaderLab()
tc = lab.generate_test_case(seed=7)["obs"]["testcase_id"]
print(lab.run_differential_test(testcase_id=tc)["summary"])
```

## Tools (v0.1)

| Area | Tools |
|---|---|
| Discovery | `get_capabilities`, `get_environment`, `list_backends` |
| Inspection | `compile_shader`, `validate_shader`, `inspect_shader`, `get_artifact` |
| Correctness | `generate_test_case`, `create_test_case`, `execute_test_case`, `run_differential_test`, `compare_results`, `get_run` |
| Reproduction | `export_reproducer`, `reproduce_run` |
| Experiment memory | `start_experiment`, `record_hypothesis`, `record_result`, `get_experiment_evidence`, `find_related_experiments` |

Not yet implemented: failure minimisation, specification retrieval, benchmarking tools, float tolerances,
Vulkan/SPIR-V execution, the agent evaluation runner.

## Documentation

* [AGENTS.md](AGENTS.md) — instructions for coding agents
* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/CLI.md](docs/CLI.md)
* [docs/PRIOR_ART.md](docs/PRIOR_ART.md), [docs/RESEARCH_STATE.md](docs/RESEARCH_STATE.md)
* [docs/EXPERIMENT_LEDGER.md](docs/EXPERIMENT_LEDGER.md), [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md)
* [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md), [SECURITY.md](SECURITY.md), [CONTRIBUTING.md](CONTRIBUTING.md)

## License

Apache-2.0. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
