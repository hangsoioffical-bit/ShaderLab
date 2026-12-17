# Experiment ledger

Concise, append-only. Each entry: question, method, result, evidence location, status.
Evidence ids refer to the ShaderLab store at `.shaderlab/` (reference workstation) unless stated.
Failed and negative results are recorded too.

## Environment (2026-12-17, verified)

* CPU i7-14700KF (20C/28T), 31.8 GB RAM, Windows 11 Pro build 26300.
* GPU0 RTX 3060 12 GB, PCI 0000:01:00.0, PCIe x16 → DXGI `hw:0` (default).
* GPU1 RTX 3060 12 GB, PCI 0000:07:00.0, PCIe link **x1** (confirms the reported x1 slot) → `hw:1`, disabled by policy.
* Both GPUs: power limit 120 W (default 170 W) — read only, not changed. Driver 32.0.16.1088.
* D3D12: FL 12_2, SM 6.8, wave lanes 32 (hw); WARP 10.0.26100.10248: FL 12_1, SM 6.8, wave lanes 4.
* DXC 1.9.2602.17 (commit 21d28f727) from Windows SDK 10.0.26100; validator `dxil.dll` 1.9.
* GPU timestamp frequency 1 GHz on the compute queue; observed tick deltas of 1024 for tiny dispatches.

## E1 — Native runner smoke test (PASS)
Q: does a minimal D3D12 compute dispatch with root UAVs work end to end?
Method: `Out[i] = In[i]*3+1`, 256 lanes, hw:0, 3 iterations.
Result: correct values (1, 4, 7 … 766), identical FNV-1a hashes across iterations, PSO creation 15.6 ms (cold).

## E2 — Unsigned DXIL acceptance (NEGATIVE, as expected)
Q: does the OS D3D12 runtime accept DXIL compiled with `-Vd` and not signed?
Result: `CreateComputePipelineState` → `0x80070057` on hw:0 and on WARP. The validate/sign stage is
required; ShaderLab keeps it as a separate, reported stage.

## E3 — Validator coverage of container parts (OBSERVATION)
Q: does the DXIL validator reject a corrupted container?
Method: XOR 64 bytes at the container midpoint (fell inside the `STAT` part), then inside the `DXIL` part.
Result: `STAT` corruption → **valid** (signed and accepted); `DXIL` bitcode corruption → **invalid**.
Interpretation (heuristic): the validator checks the `DXIL` program part but not the `STAT`
reflection part. Not claimed as a bug; recorded in KNOWN_LIMITATIONS. Test: `tests/test_integration.py`.

## E4 — Oracle/generator soak (PASS)
Q: do hw:0 -O3, WARP -O3 and hw:0 -O0 agree with the reference interpreter on generated programs?
Method: `scripts/oracle_soak.py --first 0 --count 40 --ops 24` (1024 lanes per case, 120 executions).
Result: 40/40 `agree_pass`; 38.7 s total. Experiment `exp_1a284536a8bb3fd0e`, hypothesis
`hyp_1a284536a8c92c15b` = supported (evidence: 40 diff runs).
Limits: one generator, unsigned ops only; no defect found — the harness has not yet been shown to
*detect* a real defect (see E7 plan).

## E5 — Public corpus (PASS)
11 cases (10 generated, 1 hand-written root-constant case with formula-checked expectations) pass on hw:0.
Generation is byte-for-byte deterministic (`scripts/build_corpus.py`, file hash identical across runs).

## E6 — Independent reproduction by a fresh agent (PASS, with usability findings)
Method: a separate agent with no context read only AGENTS.md + SKILL.md, used only the CLI with an empty
store (`.repro_home`), and reproduced two bundles:
* `diff_1a284567b4f7c88be` (3 configs, agree_pass) → `reproduced`, 3/3 exact, no drift.
* `run_1a2845681877665b9` (SYNTHETIC wrong expectation at lane 7) → `reproduced`, rerun verdict mismatch;
  independently verified afterwards: lane 7, output sha256 identical to the bundle.
It also ran a new differential investigation (seed 1234, agree_pass), recorded and recovered it after
a simulated context reset, and got `E_POLICY` for `hw:1`. 11 shell commands; responses 255–805 bytes.
Findings fixed afterwards: docs did not mention `get_experiment_evidence`; runs cited by
`record_result` were not linked to the experiment; `find_related_experiments` results lacked conclusions.

## E7 — (planned) Detection power
Q: does the harness detect injected miscompilations, and how fast does an agent localise them?
Plan: synthetic "faulty toolchain" fixtures (clearly labelled) for the evaluation benchmark.

## E8 — Independent code review and the `#include` bypass experiment (FIXED)
Method: a separate review agent read the source with no access to my conclusions; I then reproduced
each finding against the code (or against DXC) before changing anything. 11 findings, all confirmed.
Most important ones and what was verified:
* **File disclosure through the preprocessor (critical).** The old check was a regex for `^\s*#\s*include`.
  Verified against DXC 1.9.2602 with a scratch file: these forms all made DXC read the target file and
  echo its first line in a diagnostic: `/**/#include`, `#\<newline>include`, bare-`\r` line ends,
  `# /*c*/ include`, `# /*<newline>*/ include`. `__has_include("…")` probes file existence.
  Not active in this DXC: digraph `%:include`, trigraph `??=include`, `x /*<newline>*/#include`,
  `#pragma GCC dependency`. Fix: allow-list of directive names and pragmas, checked at every possible
  line start in 8 normalisations (line ends × trigraphs × digraphs, splices removed) and under two lexing
  assumptions; `_Pragma`, `__pragma`, `__has_include` rejected anywhere; compiler output that names any
  file other than `shader.hlsl` is withheld. 19 bypass forms are unit-tested; 4 were re-run through
  `compile_shader` and return `E_POLICY` before DXC starts.
* **Forgeable oracle labels.** A hand-written case could claim `origin: generated` and
  `oracle: reference_interpreter` and thereby be reported as a certified, UB-free test. Fix: labels are
  kept only if the case regenerates exactly from seed + parameters (both `create_test_case` and
  `reproduce_run`); otherwise `agent_supplied`. `-D` defines are refused for reference-interpreter cases.
* **Adapter identity and device faults.** `hw:N` follows DXGI order; root UAVs have no bounds checks.
  Fix: PCI pinning (config or trust-on-first-use) re-checked inside the runner before device creation
  (verified: a job for `hw:0` with `expect_pci 0000:07:00.0` is refused with stage `adapter_identity`);
  WARP-first gate for non-generated cases; fault breaker (pause 5 min, disable after 2 faults/24 h);
  `list-adapters` now creates devices only for allowed adapters (verified: `hw:1` reports no caps).
* **Unbounded output / CPU.** Envelopes could exceed their budget (200 KB compact observed); `grep` took a
  user regex. Fix: hard byte cap with a minimal-envelope fallback (unit-tested at 512–4096 bytes with
  50 KB inputs in every field); `grep` is literal substrings; pages are sized in characters per mode.
* Smaller: differential hid iteration-level nondeterminism (now its own verdict); one iteration reported
  "deterministic" (now `null`); compiler crashes and memory-limit kills were cached as `compile_error`
  (now `compiler_crash` / `resource_limit`, not cached); validator failures were reported as verdicts
  (now `E_TOOLCHAIN`); CLI `@file` could read any file; bools were accepted as integers; test-case id
  collisions were silently ignored.
Result: 74 tests pass (57 unit, 17 integration). A regression check found that corpus files carry an
`origin.corpus` marker; that one boolean marker is allowed, everything else must regenerate exactly.
Not fixed in E8 (documented in KNOWN_LIMITATIONS.md): no bounds checking for root UAVs (fixed in E9), no OS filesystem sandbox.

## E9 — Bounds-checked descriptor-table UAVs replace root UAVs (PASS on WARP)
Q: can the runner bind every buffer through a view sized to it, so out-of-range accesses read 0 and
drop writes, without changing the job format, and does that hold on WARP?
Method: runner 0.3.0 binds `u0..u7` through one descriptor table (null descriptors in empty slots). Each
UAV's view type and stride are read from the signed container: `dx.resources` metadata of the `DXIL`
part (minimal LLVM 3.7 bitstream reader), cross-checked against `PSV0`. Three measurements:
* **Declaration reader vs DXC.** A scratch script (not kept in the repo) compiled 52 shaders × up to 4
  profile/optimisation pairs (cs_6_0 -O3, cs_6_2 -O0, cs_6_6 -O3, cs_6_8 -Od; 16-bit cases skip cs_6_0) covering `uint`, `uint2`,
  `float3`, `uint4`, 12- and 132-byte structs, `uint16_t4`, raw, `globallycoherent`, typed, texture,
  arrays, an unbounded array in space3, `Append` and `IncrementCounter`, and mixes of three kinds, and
  compared `runner bindings` with the metadata in DXC's own `-Fc` disassembly: **192/192 identical**
  (register range, class, kind, stride). First attempt failed on every shader: LLVM writes `i32 0` and
  `i1 false` as `CST_CODE_NULL`, not `INTEGER`; fixed before any device run.
* **Out-of-bounds case, WARP only** (`test_out_of_bounds_uav_access_is_contained_on_warp`): 128 threads
  over 7 buffers; reads past a 64-element structured and a 64-dword raw buffer, writes past every buffer
  (up to ~2 MB beyond), a 16-byte-stride buffer and a 12-byte-stride buffer with 4 tail bytes, plus a
  guard buffer. Runner 0.3.0: **PASS, 477/477 lanes, 3/3 iterations identical**: OOB reads returned 0,
  no stray write appeared in any of the 7 read-back buffers, the tail bytes kept their initial value.
  The same case with the previous root-UAV runner 0.2.0 (scratch home, WARP): `execution_error`,
  **device removed `0x887A0005`** at readback. The test therefore fails on the old binding scheme.
* **Regression suite:** `uv run pytest -q` → 76 passed (74 earlier + the OOB test + a container-analysis
  test that also checks typed `RWBuffer` and an unbound declared register are refused at stage
  `bindings`). The generated cases and the public corpus ran on `hw:0` with the new bindings, all in range.
Not measured: out-of-range access on `hw:0` (forbidden by policy for this test); its bounds behaviour
rests on the D3D12 specification and the driver. Evidence: tests in `tests/test_integration.py`; the
measurements used temporary stores, no ids are kept.
Status: done. KNOWN_LIMITATIONS.md and ARCHITECTURE.md updated; job file format unchanged, result JSON
gains an additive `bindings` array.

## E10 — Review and close-out of the E9 UAV binding (FIXED)
Two independent checks, then fixes.
* **Microsoft documentation** (learn.microsoft.com "Root Signature Version 1.1", D3D12_DESCRIPTOR_RANGE_FLAGS,
  CreateUnorderedAccessView; DirectX-Specs ResourceBinding): root descriptors have no bounds checking; in root
  signature 1.0 every range is DESCRIPTORS_VOLATILE + DATA_VOLATILE, the mode in which out-of-bounds buffer view
  accesses are defined (reads 0, writes dropped); a 1.1 range with default flags is static and out-of-bounds access
  is undefined; null UAV descriptors read 0 and drop writes. The runner uses 1.0 — kept, with the reason in a comment.
  The docs are silent on partly out-of-range raw accesses and are not fully self-consistent (KNOWN_LIMITATIONS.md).
* **Independent parser review** (read-only agent; DXC + the device-free `bindings` subcommand; 1,500 random
  byte-flip mutations, no crashes or hangs). Findings and fixes:
  - Medium: bounded UAV arrays were accepted; D3D12 does not bounds-check the descriptor index, so
    `Arr[i]` with i past the array reached other descriptors or past the heap. Now refused (test added, WARP).
  - Low: metadata entries were not capped (6 MB input → 926 MB peak) and BLOCKINFO abbreviations were copied per
    block (541 KB input → 10.7 s). Both now capped and fail closed.
  - Hand-crafted input: a repeated `dx.resources` named node replaced the first (LLVM appends); now refused.
  - Informational, not changed: the stride has no second source (PSV0 has none). A forged stride can give wrong
    results but cannot reach outside the buffer, since NumElements = floor(bytes / stride). The PSV0 cross-check only
    catches reader bugs; for validated input the validator already enforces agreement.
* Bindings metadata (`stages.execute.bindings`) is now stored in run records and reproducer bundles, and
  `reproduce_run` reports a `bindings` drift.
Result: 77 tests pass; runner builds without warnings. Out-of-range behaviour on `hw:0` remains untested by policy.
