<p align="center">
  <img src="docs/assets/hero.svg" alt="ShaderLab — give your AI agent a GPU laboratory. Right: a 256×256 terrain heightmap computed on an RTX 3060, matching a Python model exactly." width="100%">
</p>

# ShaderLab

**Give your AI agent a GPU laboratory.**

ShaderLab lets an AI agent compile HLSL compute shaders, run them on a Direct3D 12 GPU, check every
output value and keep the result as evidence that a later agent can find and replay. It is a local
toolkit, usable over MCP, a CLI or Python. It can:

* compile a shader with DXC and run the DXIL validator,
* run it on a real Direct3D 12 GPU or on WARP, the CPU-based D3D12 device,
* compare every output value with a reference interpreter (generated tests) or with expected values you supply,
* store the result as evidence that a later agent can find and replay.

Without ShaderLab, an agent has to write its own D3D12 host program, buffer plumbing, comparison code,
logging and reproduction scripts, and keep track of which run proved what. With ShaderLab these
are tool calls that each return a short JSON answer.

> **Status:** v0.1 research prototype, Windows x64 only. All tools below are implemented and tested
> (77 tests). The planned study of whether ShaderLab makes agents more reliable **has not been run**, so
> this README makes no claims about agent speed or accuracy. See [Evaluation](#verified-results).

## See it work

Two Claude Code subagents used ShaderLab through its CLI, each started fresh with only the task text
shown in the figure. The first investigated a terrain shader and recorded its conclusion. The second,
told only that "someone already looked at" the shader, found that experiment, read the evidence and
replayed it.

<p align="center">
  <img src="docs/assets/agent-session.svg" alt="Recorded tool calls from two agent sessions: session 1 creates a test case, runs it on WARP then hw:0 and at -O0, and records a supported hypothesis; session 2 finds the experiment, reads its evidence and reproduces the hw:0 run exactly." width="100%">
</p>

Every command and output above was recorded by
[`scripts/agent_session_log.py`](scripts/agent_session_log.py). The raw logs, with the task text and
model, are in [`docs/assets/captures/`](docs/assets/captures/). The figure omits `get_capabilities`
and `get_run` calls and says so.

## What problem this solves

Shader bugs are hard for an agent to judge by reading code. A compiler can quietly change a result, a
driver can behave differently from WARP, and an optimisation level can matter. Text alone cannot settle
any of these: they need a run on a device and a trustworthy expected answer.

ShaderLab provides that loop:

| An agent needs to… | ShaderLab gives it |
|---|---|
| know whether a shader compiles **and** produces valid DXIL | `compile_shader`, `validate_shader`, with separate verdicts |
| know whether the output is **correct**, not just whether it ran | exact comparison against a reference interpreter (generated tests) or against expected values the agent supplies |
| tell a compiler issue from a test-design mistake | UB-free generated programs, and an explicit note when the expected values came from the agent itself |
| compare configurations | `run_differential_test` across GPU / WARP and DXC flags |
| keep findings across context resets | experiments, hypotheses and results that need run ids as evidence |
| let someone else check the result | `export_reproducer` / `reproduce_run`, which compare verdicts and output hashes |
| not damage the machine | WARP-first rule for untrusted shaders, PCI-pinned adapter, fault breaker, no shell tool |

## What agents can do with it

<p align="center">
  <img src="docs/assets/verification.svg" alt="Terminal capture: a generated test passes 256/256 lanes on hw:0; an agent-written terrain test is refused on hw:0 until it has run on WARP, then passes 65536/65536 lanes on both." width="100%">
</p>

The terrain workload ([`examples/terrain`](examples/terrain)) is an original procedural heightmap:
four octaves of integer value noise, as used for game terrain. The shader computes 65,536 heights on the GPU.
A separate Python model computes the expected values, and ShaderLab compares them value by value. The
image at the top of this page is drawn from the GPU's output buffer. The expected values come from the
same author as the shader, so this checks the GPU against the model, not the model itself.

Mismatches are reported precisely. In the run below, one expected value was deliberately corrupted
(**synthetic**, labelled as such in the test case) to show what a failure looks like. The same figure
shows a differential test and a replay in a fresh store:

<p align="center">
  <img src="docs/assets/evidence.svg" alt="Terminal capture: a synthetic mismatch at lane 20000 (expected 0x96, got 0x97); a differential test where hw:0 -O3, WARP -O3 and hw:0 -O0 give identical output; a reproducer bundle replayed exactly in an empty store; and the recorded conclusion retrieved by keyword search." width="100%">
</p>

## Quickstart

Requirements:

* Windows 10/11 x64.
* A D3D12 GPU (optional: WARP, the software device, needs none).
* Windows SDK 10.0.26100 or newer (provides `dxc.exe`, `dxil.dll`, D3D12 headers).
* Visual Studio 2022 Build Tools with C++ and CMake ≥ 3.20.
* Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/hangsoioffical-bit/ShaderLab.git
cd ShaderLab
uv sync
cmake -S native/d3d12_runner -B build/native -G "Visual Studio 17 2022" -A x64
cmake --build build/native --config Release
uv run shaderlab get_capabilities
```

Your first experiment generates a random UB-free shader with its own reference interpreter, then runs
it on WARP:

```powershell
uv run shaderlab generate_test_case --seed 7
uv run shaderlab execute_test_case --testcase-id tc_eae877b17728469e --adapter warp
```

Expected output (abridged; recorded on the machine described under [Verified results](#verified-results)):

```json
{"tool":"generate_test_case","verdict":"created",
 "summary":"tc_eae877b17728469e: uint_expr/1 seed=7 ops=12, 256 lanes, oracle reference_interpreter"}
{"tool":"execute_test_case","verdict":"pass",
 "summary":"PASS: 256/256 lanes match reference_interpreter on warp (Microsoft Basic Render Driver, pci n/a, drv 10.0.26100.10248); 3/3 iterations identical",
 "lim":["Evidence covers this input set and configuration only.","WARP is a software rasterizer, not ground truth."],
 "next":["run_differential_test","record_result"]}
```

Then compare configurations. By default this uses your GPU (`hw:0`) at `-O3` and `-O0`, plus WARP:

```powershell
uv run shaderlab run_differential_test --testcase-id tc_eae877b17728469e
```

```json
{"verdict":"agree_pass","summary":"AGREE: all 3 configs match the oracle exactly",
 "obs":{"configs":[{"cfg":"hw:0 -O3 cs_6_0","verdict":"pass","mismatch":0,"out":"e160eb2367b5"},
                   {"cfg":"warp -O3 cs_6_0","verdict":"pass","mismatch":0,"out":"e160eb2367b5"},
                   {"cfg":"hw:0 -O0 cs_6_0","verdict":"pass","mismatch":0,"out":"e160eb2367b5"}]}}
```

Driver strings, run ids and timings differ per machine. Test case ids are content hashes, so seed 7 gives
the same id everywhere. `uv run shaderlab tools` lists every tool; [docs/CLI.md](docs/CLI.md) documents
the arguments. To reproduce every figure on this page, run
`uv run python scripts/capture_readme_demo.py`, then `uv run python scripts/render_readme_assets.py`.

## Use it from an agent (MCP)

ShaderLab ships a stdio MCP server, `shaderlab-mcp`. For Claude Code:

```powershell
claude mcp add shaderlab -e SHADERLAB_HOME=C:/path/to/ShaderLab/.shaderlab -- uv run --project C:/path/to/ShaderLab shaderlab-mcp
```

or as JSON (`.mcp.json`):

```json
{
  "mcpServers": {
    "shaderlab": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--project", "C:/path/to/ShaderLab", "shaderlab-mcp"],
      "env": { "SHADERLAB_HOME": "C:/path/to/ShaderLab/.shaderlab" }
    }
  }
}
```

Codex and generic configurations are in [examples/mcp](examples/mcp). Give your agent
[AGENTS.md](AGENTS.md), which covers the rules and the typical loop. The workflow skill is in
[skills/shaderlab-verify](skills/shaderlab-verify/SKILL.md).

The same 20 tools are available three ways, with identical names and parameters: through MCP, through
the CLI (`uv run shaderlab <tool>`), and from Python (`ShaderLab().<tool>(...)`).

| Area | Tools |
|---|---|
| Discovery | `get_capabilities`, `get_environment`, `list_backends` |
| Inspection | `compile_shader`, `validate_shader`, `inspect_shader`, `get_artifact` |
| Correctness | `generate_test_case`, `create_test_case`, `execute_test_case`, `run_differential_test`, `compare_results`, `get_run` |
| Reproduction | `export_reproducer`, `reproduce_run` |
| Experiment memory | `start_experiment`, `record_hypothesis`, `record_result`, `get_experiment_evidence`, `find_related_experiments` |

Every response is a single JSON envelope with a hard size budget (4 KB by default). It separates three
things:

* `obs`: measured facts.
* `heur`: interpretations that are not proven.
* `lim`: what the result does **not** show.

Large data, such as disassembly, mismatches and output buffers, is fetched on demand in pages.

## Reproducible experiments

* **Experiments** hold a question, falsifiable hypotheses and linked runs. A hypothesis can be marked
  `supported` or `rejected` only by citing run ids.
* **Run records** store the compiler version and hash, the DXC arguments, adapter, driver, PCI location,
  UAV bindings and content hashes of the DXIL and of every output buffer.
* **Reproducer bundles** are self-contained JSON files. `reproduce_run` re-executes a bundle and reports
  `reproduced`, or the exact drift: verdict, output hash, toolchain or bindings.

## Verified results

What has been measured, on one machine (RTX 3060, driver 32.0.16.1088, DXC 1.9.2602, WARP 10.0.26100):

* The full test suite passes: `uv run pytest -q` reports 77 passed. Unit tests need no GPU; integration
  tests use the runner and DXC.
* Generated programs and the terrain workload match their oracles exactly on hw:0 and WARP at -O3 and
  -O0. Replays in a fresh store reproduce verdicts and output hashes exactly. All of this is in the
  captures above.
* Out-of-bounds UAV accesses have the defined D3D12 behaviour (reads return 0, writes are dropped). This
  is tested on WARP only.

**Not yet measured:** whether ShaderLab improves agent outcomes. The protocol (four arms, from plain
terminal to full toolkit) is designed in [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md) but has
not been run. No compiler bug has been found or claimed. Every investigation is logged in
[docs/EXPERIMENT_LEDGER.md](docs/EXPERIMENT_LEDGER.md).

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
  <img src="docs/assets/architecture-light.svg" alt="Architecture: agent → MCP server / CLI / Python API → one tool implementation (validation, safety policy, JSON envelope) → DXC, DXIL validator, D3D12 runner, oracle → evidence store." width="100%">
</picture>

* DXC and the validator run in separate processes with time and memory limits.
* The native D3D12 runner is a small C++ program. It takes a JSON job, binds up to eight UAV buffers,
  dispatches once per iteration and returns the outputs.
* Everything lands in a SQLite store with content-addressed artifacts.

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Platforms and limitations

* **Supported:** Windows 10/11 x64, D3D12, HLSL compute shaders (`cs_6_0` to `cs_6_9`), with
  `uint32` buffers on `u0` to `u7`.
* **Not supported:**
  * Graphics pipelines, textures and resource arrays.
  * Floating-point tolerances.
  * Vulkan/SPIR-V execution, Linux and macOS.
* **Planned, not implemented:** failure minimisation, specification retrieval, performance
  benchmarking, and the agent evaluation runner.
* **Trust:**
  * Expected values written by an agent are labelled `agent_supplied`. They are only as good as their
    author, so a mismatch on them is not a compiler bug until checked independently.
  * WARP is a software implementation, not ground truth.
* **Safety:**
  * Shaders that are not generator-verified must complete a run on WARP before they may run on the GPU.
  * Only the configured GPU (`hw:0`) and WARP are allowed. After repeated device faults the GPU is
    disabled.
  * ShaderLab never changes clocks, power limits or drivers.

The full list is in [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md); the threat model is in
[SECURITY.md](SECURITY.md).

## Documentation

* [AGENTS.md](AGENTS.md): instructions for coding agents.
* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/CLI.md](docs/CLI.md).
* [docs/EXPERIMENT_LEDGER.md](docs/EXPERIMENT_LEDGER.md) and
  [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md).
* [docs/PRIOR_ART.md](docs/PRIOR_ART.md) and [docs/RESEARCH_STATE.md](docs/RESEARCH_STATE.md).
* [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md), [SECURITY.md](SECURITY.md) and
  [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache-2.0. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
