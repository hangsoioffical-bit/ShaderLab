# Prior art (verified 2026-12-17)

Method: two independent research passes fetched each repository page, LICENSE and release metadata
(GitHub web/API, PyPI). Entries that could not be confirmed are marked UNVERIFIED. Local facts were
checked on the reference workstation.

## Shader compilation and testing

| Project | State seen | License | Relevance | Decision |
|---|---|---|---|---|
| microsoft/DirectXShaderCompiler | latest release v1.10.2611 (2026-12-02); local: 1.9.2602.17 from Windows SDK 10.0.26100 (commit 21d28f727) | LLVM-style (UNVERIFIED exact SPDX) | HLSL → DXIL compiler, `-spirv` codegen, validator in `dxil.dll` | **Adopted** as external pinned tool (SDK copy; provenance hashed per run) |
| llvm/offload-test-suite | active (pushed 2026-12-15) | UNVERIFIED | YAML HLSL execution tests on D3D12 (incl. WARP) / Vulkan / Metal with exact/ULP/epsilon rules — **closest prior art** to ShaderLab's execution oracle | Reference now; interop (import/export of its YAML) is a planned adapter |
| google/amber | active | Apache-2.0 | AmberScript pipeline tests on Vulkan (Dawn WIP); no D3D12 | Reference (test-description ideas) |
| google/graphicsfuzz | archived (2025-12) | Apache-2.0 | metamorphic testing + reduction for GLSL/SPIR-V | Reference (methodology) |
| KhronosGroup/SPIRV-Tools | active | Apache-2.0 | spirv-val/opt/reduce | Later, if a SPIR-V execution path is added |
| rayanht/SPIRVSmith | stale (2022) | Apache-2.0 | structured SPIR-V fuzzer | Rejected |
| llvm/llvm-project | active | Apache-2.0 WITH LLVM-exception (UNVERIFIED via API) | `llvm-reduce`; clang HLSL/DirectX backend in progress (UNVERIFIED) | Reference |
| GPUOpen-Tools/isa_spec_manager | active | MIT | machine-readable AMD ISA XML (RDNA/CDNA) | Later (AMD-only instruction lookup) |
| AliveToolkit/alive2 | active | MIT | translation validation for current LLVM IR; no evidence of DXIL (LLVM 3.7-based) support | Rejected for now |

## Graphics architecture and profiling

| Project | State | License | Relevance | Decision |
|---|---|---|---|---|
| microsoft/DirectX-Graphics-Samples | active | MIT | D3D12 compute patterns | Reference; runner written from scratch |
| microsoft/DirectX-Specs, hlsl-specs, DXC `docs/DXIL.rst` | active | CC-BY-4.0 / MIT | normative semantics (see below) | Reference for oracles; future retrieval corpus |
| microsoft/D3D12TranslationLayer | active | MIT | D3D11-on-12 helper | Rejected (not needed) |
| wolfpld/tracy | v0.15.0 | BSD-3-Clause | instrumented profiler, GUI-centric | Later at most |
| GameTechDev/PresentMon | v2.6.1 | MIT | present/frame metrics; not suited to compute-only work | Rejected for compute timing |
| baldurk/renderdoc | v1.47 | MIT | capture + Python replay API | Later (capture a failing dispatch) |
| NVIDIA Nsight Systems / Graphics | — | proprietary | `nsys --trace=dx12` (admin required) | Optional user-installed backend only; never bundled |

## Agent integration

| Project | State | License | Notes | Decision |
|---|---|---|---|---|
| modelcontextprotocol/python-sdk (`mcp`) | 2.3.0 on PyPI | MIT | `MCPServer`, `@tool(annotations=ToolAnnotations(...), structured_output=...)`, in-process `Client(server)` for tests — verified against the installed package | **Adopted**, pinned `mcp==2.3.0` |
| modelcontextprotocol/inspector | active | Apache-2.0 / MIT | `--cli` mode for scripted smoke tests | Dev tool (optional) |
| agentsmd/agents.md | active | MIT | AGENTS.md convention | Adopted |
| anthropics/skills | active | Apache-2.0 (per skill) | `SKILL.md` with `name` + `description` frontmatter | Adopted (`skills/shaderlab-verify`) |

## Existing agent tooling for GPUs (search, not exhaustive)

* RenderDoc MCP servers (e.g. JiaboLi-GitHub/renderdoc-mcp, MIT; Latias94/renderdog, Apache-2.0): post-hoc
  capture analysis, not generate–compile–run–compare loops.
* ShaderMcp (NuGet): Skia SkSL, not HLSL. `shader_language_server`: an LSP, not MCP.
* No MCP server or agent toolkit was found that compiles, validates and executes HLSL on D3D12 with
  oracles and persisted evidence.

## Semantics used by ShaderLab's oracles

| Topic | Source | How ShaderLab uses it |
|---|---|---|
| UDiv/URem by zero | DXIL.rst UDiv: returns 0xffffffff; validator rule INSTR.NOUDIVBYZERO rejects literal division by zero | generator never divides by zero (divisor `| 1u`) |
| Shift ≥ 32 | D3D11 `ushr`/`ishl`: only the low 5 bits of the shift amount are used | generator masks explicitly (`& 31u`), so the test does not depend on the rule |
| Signed overflow | not found in DXIL.rst (UNVERIFIED) | generator uses unsigned arithmetic only |
| fp32 denormals / NaN | D3D11.3 §3.1.3.2: denorms flushed for 32-bit float math; NaN payloads not guaranteed | float tests deferred; will need ULP/tolerance rules and must not use NaN payload or denormal results as oracles |
| GPU timestamps | learn.microsoft.com D3D12 timing: supported on compute queues; frequency per queue; clocks may stop when idle; `SetStablePowerState` is development-only | used for per-dispatch timing; `SetStablePowerState` deliberately not used |

## Research gaps (where ShaderLab can add something)

1. An agent-facing, structured compile → validate → execute → compare loop for HLSL/DXIL on D3D12.
2. A false-positive-aware verdict model encoding D3D/HLSL semantics (UB-free generation, independent
   oracles, separate validity/execution/correctness verdicts).
3. Persistent, queryable evidence and experiment memory for agents.
4. A controlled measurement of whether such tools improve agent outcomes. No controlled study of
   domain-specific MCP tools vs. a terminal-only baseline was found; MCP benchmarks (MCP-Universe,
   LiveMCPBench, MCPAgentBench) measure tool-use competence, not tool-vs-no-tool ablations.

Not novel: D3D12 dispatch/readback, timestamp timing, WARP-vs-hardware comparison, SQLite logging and
differential testing per se (Csmith, GraphicsFuzz/Donaldson et al. OOPSLA 2017, C-Reduce).
