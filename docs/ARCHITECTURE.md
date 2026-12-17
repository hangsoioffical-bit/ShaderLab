# ShaderLab architecture (v0.1)

## Goal of this layer

Give an AI agent *execution-grounded* answers about shader compilation and
correctness, in a compact machine-readable form, with every answer persisted
as evidence another agent can retrieve or reproduce.

## Components

```
 agent ──► CLI (shaderlab ...)        ─┐
 agent ──► MCP stdio (shaderlab-mcp)  ─┼─► registry ─► ShaderLab (api.py) ─┬─► toolchain.py ──► dxc.exe        (bounded process)
 code  ──► Python API (ShaderLab())   ─┘   one tool       envelope.py       ├─► backend_d3d12 ─► d3d12 runner    (bounded process)
                                            signature     errors.py         │                    └─ IDxcValidator (dxil.dll)
                                            set           config.py         ├─► gen_uint.py   (generator + reference interpreter)
                                                                            ├─► testcase.py   (schema, validation, compare)
                                                                            └─► store.py      (SQLite + content-addressed artifacts)
```

| Module | Responsibility |
|---|---|
| `api.py` | The only implementation of every tool. Validates input, enforces limits, builds envelopes, persists runs. |
| `registry.py` | Derives CLI subcommands and MCP tools from the same method signatures (`Annotated[..., Field(description=...)]`). |
| `envelope.py` | Compact JSON envelope with three modes and a hard byte budget. |
| `sandbox.py` | Runs external processes suspended → assigns a Job Object (memory limit, 1 active process, kill-on-close) → resumes; wall-clock timeout kills the job. Minimal environment block. |
| `toolchain.py` | DXC discovery + provenance (sha256 of dxc.exe, dxcompiler.dll, dxil.dll), argument allow-list, preprocessor allow-list, compile outcome classification (ok / compile_error / compiler_crash / resource_limit / timeout), diagnostics parser, IR statistics. |
| `gpu_safety.py` | Adapter PCI pinning and the device-fault circuit breaker. |
| `backend_d3d12.py` | Wraps the native runner; adapter policy; cross-process GPU lock. |
| `native/d3d12_runner` | C++17 worker: `list-adapters`, `validate` (IDxcValidator, signs in place), `bindings` (UAV declarations read from a container, no device), `run` (compute dispatch with bounds-checked descriptor-table UAVs, per-iteration re-upload, GPU timestamps, FNV-1a output hashes, readback). |
| `gen_uint.py` | `uint_expr/1` generator: SplitMix64 PRNG, UB-free op set, HLSL emitter and an independent Python reference interpreter. |
| `store.py` | SQLite (WAL) tables: artifacts, testcases, runs, experiments, hypotheses, cache, environments. Artifacts are immutable files addressed by `sha256:`. |

## Pipeline of `execute_test_case`

1. Load test case (`tc_<16 hex>` = sha256 of canonical JSON).
2. Policy: adapter must be in `allowed_adapters` (default `hw:0`, `warp`).
3. **Compile** with `dxc -Vd` (cached by source hash + entry + profile + args + toolchain id).
4. **Validate** the container with `IDxcValidator` from `dxil.dll`; on success the validator signs it.
   The OS D3D12 runtime (10.0.26100) rejects unsigned DXIL with `E_INVALIDARG`, so this stage is required.
5. **Execute** in the runner under the GPU lock: N iterations, each re-uploads initial buffers, so
   outputs of a deterministic shader must hash identically. Before any device is created, the runner reads
   the shader's UAV declarations from the signed container (see *UAV binding* below) and refuses those it
   cannot bind (stage `bindings`).
6. **Compare** outputs with the test's expected values (exact for uint32).
7. Persist the run record (config key, toolchain identity, environment id, input/output hashes, timings).

Verdicts are disjoint on purpose: `compile_error`, `validation_error`, `execution_error`, `timeout`,
`nondeterministic`, `mismatch`, `pass`, `executed` (no oracle).

## UAV binding (runner 0.3.0)

The root signature holds the optional root constants at `b0` and one descriptor table covering
`u0..u7` in space0, backed by a shader-visible heap of 8 descriptors. Every slot first gets a null UAV
descriptor; each job buffer then gets a view that matches the shader's declaration of that register:

* `RWByteAddressBuffer` → raw view (`R32_TYPELESS`, `NumElements = bytes / 4`);
* `RWStructuredBuffer<T>` → structured view (`StructureByteStride` = declared stride,
  `NumElements = bytes / stride`, whole elements only);
* a buffer the shader does not declare → raw view it never touches.

So every access is bounds-checked against the test case's buffer: out-of-range reads return 0 and
out-of-range writes are dropped (root UAVs, used up to 0.2.0, carry no size at all). This relies on root
signature **version 1.0**, whose descriptor ranges are always DESCRIPTORS_VOLATILE + DATA_VOLATILE; with a
1.1 range at default (static) flags, out-of-bounds access would be undefined. The views the runner created
are stored in each run record (`stages.execute.bindings`) and in reproducer bundles; `reproduce_run`
reports a `bindings` drift if a replay sized them differently.

The declarations come from the container, never from the job file, whose format is unchanged:
`PSV0` gives each UAV's register range and class, and the `dx.resources` metadata of the `DXIL` part
gives the same plus the structured stride. Both parts are checked by the DXIL validator; the runner
decodes the metadata with a minimal LLVM 3.7 bitstream reader (module constants and metadata only, other
blocks skipped by length) and refuses the run if the two readings disagree. The reflection part (`STAT`)
is not used. `run` reports the views it created in an additive `bindings` array of its result JSON;
`bindings --in <dxil>` prints the declarations without creating a device.

## Envelope

```json
{"v":"shaderlab/1","tool":"execute_test_case","op":"run_…","status":"ok","verdict":"pass",
 "summary":"PASS: 256/256 lanes match reference_interpreter on hw:0 (…)",
 "obs":{…measured facts…},"heur":[…unproven interpretations…],"conf":{…},
 "ev":["run_…"],"art":{"dxil":"sha256:1c3193cb05d131c6",…},"lim":[…],"next":[…]}
```

* `status` says whether the tool ran; `verdict` says what it found.
* `compact` (default) ≤ 4 KiB, `standard` ≤ 16 KiB (+`detail`), `full` ≤ 64 KiB (+`raw`).
* Large data (IR, buffers, stderr) stays in the artifact store; `get_artifact`, `inspect_shader`
  and `get_run(section=…)` page through it.
* Compact mode shortens artifact ids to 16 hex digits; any unique prefix of ≥ 12 hex digits is accepted.

## Experiment memory

`start_experiment` → `record_hypothesis` → runs with `experiment_id` → `record_result`.
`supported`/`rejected` require at least one existing run id (enforced in code). Cited runs that were
not started with an `experiment_id` (and the children of cited differential runs) are linked to the
hypothesis's experiment at that point, so `get_experiment_evidence` always shows the evidence.
`find_related_experiments` searches titles, questions, hypotheses, notes and linked test-case ids, and
returns the last few conclusions (status, statement, note, evidence count) so one call suffices after a
context reset.
Each run carries a `config_key`; re-running an identical configuration returns `seen_before`.
`reproduce_run` stores a `repro_…` parent record whose children are the re-executions.

## Safety boundaries (enforced in code, not prompts)

* No tool executes arbitrary commands or reads arbitrary files; bundle paths must lie inside the workspace.
* Shader source is size-limited; preprocessor directives and pragmas are allow-listed (no `#include`,
  `#line`, `_Pragma`, `__has_include`), checked at every possible line start in several normalisations
  of the source. Compiler output that names another file is withheld. DXC arguments are allow-listed.
* Test-case labels are verified on admission: `generated` / `reference_interpreter` survive only if the
  case regenerates exactly from its seed and parameters. `-D` cannot alter reference-interpreter cases.
* Every external process: Job Object memory limit, single process, timeout, minimal environment.
* One GPU by default (`hw:0` = PCIe x16 slot on the reference workstation); `hw:1` disabled by policy,
  and the runner creates D3D12 devices only on allowed adapters. `hw:0` is pinned to a PCI address
  (`gpu_safety.py`), re-checked by the runner before device creation. GPU jobs are serialised by a lock file.
* Buffers are bound through descriptor-table views sized to each buffer, so a shader that indexes past
  a buffer reads 0 and its writes are dropped instead of reaching other GPU memory (verified on WARP).
* Cases that are not generator-verified must complete on WARP before `hw:0` runs them; differential
  tests run WARP configs first. A hang, device removal or fence timeout on `hw:0` pauses it for 5 min;
  2 faults in 24 h disable it until a human resets `gpu_faults.json`.
* Power limits are only *read* via `nvidia-smi --query-gpu`; nothing changes clocks or power state
  (`SetStablePowerState` is not used).
* Limits and policy live in `<home>/config.json`, editable by humans only.

## Deliberate non-goals for v0.1

No vector database, no services, no network access, no cloud dependencies.
Retrieval of specifications, failure reduction, float tolerances, SPIR-V/Vulkan execution and the
agent evaluation harness are the next layers (see RESEARCH_STATE.md).
