# Research state

_Last updated: 2026-12-17_

## Where we are

* Phase 0 (prior art): done — see PRIOR_ART.md. Closest prior art: `llvm/offload-test-suite` (YAML HLSL
  execution tests). No agent-facing compile→validate→execute→compare toolkit for HLSL/D3D12 was found.
* Phase 1–3 (architecture, core tools, token-efficient envelope): **vertical slice implemented and verified**
  (ARCHITECTURE.md). 20 tools over CLI, MCP stdio and Python API from one implementation.
* Phase 4 (workflow): supported by tools + `skills/shaderlab-verify`; hypothesis/evidence linkage
  enforced in code. Failure minimisation and spec retrieval not yet implemented.
* Phase 5 (agent evaluation): protocol designed (EVALUATION_REPORT.md); **not run**.
* Phase 6 (safety): Job Objects, input validation, preprocessor allow-list, adapter policy + PCI pinning,
  WARP-first gate, GPU fault breaker, GPU lock, read-only power queries. An independent code review (E8)
  found 11 issues, including a critical file-disclosure bypass; all were reproduced and fixed.
* Phase 7 (open-source readiness): license, notices, SECURITY/CONTRIBUTING/AGENTS/CLAUDE, MCP examples,
  tests, corpus, lockfile. Not published anywhere.

## Verified facts (with evidence)

See EXPERIMENT_LEDGER.md E1–E8: runner works on hw:0 and WARP; unsigned DXIL is rejected by the OS
runtime; the validator ignores `STAT` corruption; 40/40 generated programs agree across 3 configs;
an independent agent reproduced two bundles byte-for-byte using only the docs; DXC 1.9 honours several
`#include` spellings that a simple regex misses (E8).

## Open questions

1. Detection power: will the harness catch real or injected miscompilations? (No defect observed so far;
   E4 is a consistency check, not a bug-finding claim.)
2. Does the toolkit improve agent outcomes vs. a terminal-only baseline? (Phase 5 not run.)
3. Which additional op families (signed, wave ops, groupshared, 16/64-bit, float with ULP rules) can be
   generated UB-free with trustworthy oracles?

## Next steps (in order)

1. `minimise_failure`: delta-debugging over `uint_expr` programs preserving a failure signature.
2. Synthetic faulty-toolchain fixtures (labelled) to measure detection power and to build eval tasks.
3. `lookup_specification`: lexical index over locally stored DXIL.rst / D3D specs with exact citations.
4. `bench/` evaluation runner and a 10–15 task pilot across arms A–D.
5. Benchmark tools (`run_benchmark`, cold/warm split, p95/p99, uncertainty) for compute workloads.
