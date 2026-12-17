# Known limitations (v0.1)

## Scope
* Windows x64 + D3D12 only. No Vulkan/SPIR-V execution (DXC `-spirv` is available but not wired up).
* Compute shaders only; buffers are `uint32` arrays bound through one descriptor table at `u0..u7`
  (space0), optional root constants at `b0`. No textures, samplers or graphics pipelines.
* Only `RWStructuredBuffer<T>` and `RWByteAddressBuffer` can be bound. The runner refuses (stage
  `bindings`, before any device is created) typed buffers (`RWBuffer`), texture UAVs, UAV counters
  (`Append`/`ConsumeStructuredBuffer`, `IncrementCounter`), UAVs outside `u0..u7`/space0, unbounded arrays,
  a declared register the test case gives no buffer, and structured strides that are not a multiple of 4
  or exceed 2048 bytes. SRVs and CBVs other than the root constants still fail pipeline creation.
* A structured view covers whole elements only: if a buffer's size is not a multiple of the stride, the
  tail bytes are unreachable from the shader (reads 0, writes dropped) and keep their initial value.
* Comparison is exact on `uint32`. No float tolerances/ULP rules yet, so float tests are not supported.
* One generator (`uint_expr/1`): unsigned arithmetic, bit ops, masked shifts, guarded udiv/urem,
  countbits, reversebits, selects, bounded loops. No signed ops, wave/subgroup ops, 16/64-bit types,
  groupshared memory or barriers yet.
* No failure minimisation, specification retrieval, benchmarking tools or agent evaluation runner yet.

## Oracles
* The reference interpreter and the HLSL emitter both consume the same generated program, so a
  generator bug could produce a false mismatch. Mitigation: differential runs; `agree_mismatch`
  (all configs agree against the oracle) is reported as "suspect the test first".
* Agent-supplied expected values are recorded as `agent_supplied`, never as verified. A case keeps the
  `generated` / `reference_interpreter` labels only if it regenerates exactly from its seed and
  parameters (checked on `create_test_case` and `reproduce_run`).
* `semantics.ub_free` on a non-generated case is the author's claim. ShaderLab does not analyse source
  for undefined behaviour; only generated cases are UB-free by construction.
* WARP is a software implementation, not ground truth.
* Agreement across configs is not proof of correctness; a pass covers only the inputs tested.

## Measurement
* GPU timestamps on the RTX 3060 / driver 32.0.16.1088 were observed with ~1 µs granularity
  (1024 ns steps) for tiny dispatches; per-dispatch times below a few µs are not meaningful.
* No clock locking: GPU clocks vary with load and idle; timing in correctness runs is incidental,
  not a benchmark. Cold vs warm iterations are not yet separated in reports.

## Security / isolation
* No OS-level filesystem sandbox (AppContainer / low integrity) for worker processes. Defence relies on:
  validated inputs, a preprocessor allow-list, allow-listed compiler arguments, workspace-confined paths,
  Job Objects (memory, single process, timeout, kill-on-close) and a minimal environment block. DXC itself
  can still open files; the allow-list is what stops it, plus a check that withholds output mentioning any
  file other than `shader.hlsl`.
* The preprocessor allow-list over-approximates: it rejects `#include`, `#line`, `#import`, unknown
  pragmas, `_Pragma`, `__pragma` and `__has_include` anywhere (also inside comments for the identifiers),
  and treats a block comment containing a newline as a line start. Some legitimate shaders must be
  inlined or reworded before submission.
* UAVs are bound through descriptor-table views that cover exactly the test case's buffer (runner 0.3.0;
  root UAVs, which have no bounds, are no longer used). Out-of-range reads return 0 and out-of-range
  writes are dropped; verified on WARP only (E9). On `hw:0` only in-range cases have been run, so its
  bounds behaviour rests on the D3D12 specification and the NVIDIA driver, not on a measurement here. The
  WARP-first gate for cases that are not generator-verified, WARP-first ordering in differential tests
  and the `hw:0` fault breaker (pause 5 min, disable after 2 faults in 24 h) remain as defence in depth.
* The safe out-of-bounds behaviour depends on the root signature version. The runner uses version 1.0, where
  every descriptor range is DESCRIPTORS_VOLATILE + DATA_VOLATILE; the D3D12 resource-binding spec defines
  out-of-bounds buffer view access only for volatile descriptors (or DESCRIPTORS_STATIC_KEEPING_BUFFER_BOUNDS_CHECKS).
  A 1.1 range with default flags is static, where out-of-bounds access is undefined and may reset the
  device. Microsoft's pages do not say what a raw (ByteAddressBuffer) access that is only partly out of
  range does, and the docs are not fully consistent about volatile vs static semantics (reviewed for E10).
* Resource arrays (`RWStructuredBuffer<T> a[N]`) are refused: D3D12 does not bounds-check descriptor indices.
* View types and structured strides come from the container itself: the `dx.resources` metadata of the
  validated `DXIL` part, read by a small LLVM 3.7 bitstream reader in the runner and cross-checked against
  `PSV0` (register ranges and classes must agree, or the run is refused). The stride is not in `PSV0`, so
  it has no second source; a wrong stride would give wrong results and, on hardware that bounds-checks
  element indices with the shader's own stride, a looser bound. The reader matched DXC's disassembly on
  192 shader/profile/optimisation combinations (E9); unexpected bitcode fails closed (stage `bindings`).
* A malicious shader can still consume GPU time up to the fence timeout (10 s default) on hardware;
  a genuine GPU hang triggers Windows TDR (which the fault breaker records). Hang-prone tests should
  target WARP; the WARP-first rule enforces this for agent-written cases.
* `hw:N` is a DXGI enumeration index. Each hardware selector is pinned to a PCI address, either by
  `adapter_pins` in `config.json` or trust-on-first-use (`<home>/adapter_pins.json`); the runner re-checks
  the address before creating a device. If the very first use already sees the wrong adapter, the
  wrong pin is recorded; set `adapter_pins` explicitly on machines with several GPUs.
* Input files (`reproduce_run`, CLI `@file`) are confined to `.json` files under the current directory,
  the ShaderLab home or the repository corpus. The current directory is trusted as a root.
* The DXIL validator (1.9.2602) did not reject a container whose `STAT` (reflection) part was
  corrupted; only the `DXIL` part is validated. ShaderLab executes only containers that passed
  validation, but reflection data should not be trusted; the runner never reads `STAT`.

## Store
* Single-writer SQLite; tool calls are serialised in the MCP server. Artifacts are never garbage-collected.
* Experiment search is keyword matching, not semantic retrieval.
