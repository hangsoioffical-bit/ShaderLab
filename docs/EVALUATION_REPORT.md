# Evaluation report

**Status (2026-12-17): the agent evaluation benchmark has not been run. No agent-level results exist
yet, and none are claimed.** This file records the protocol, what has been measured at tool level, and
what remains.

## Research question

Do specialised execution tools, structured evidence, persistent experiment memory and automated
correctness verification make AI agents measurably more reliable and efficient at GPU/shader-compiler
engineering tasks?

## Arms

| Arm | Access |
|---|---|
| A | terminal + files (DXC, Windows SDK, the native runner binary and its job format documented) |
| B | A + ShaderLab tools, memory disabled (fresh store per attempt) |
| C | ShaderLab tools only, memory disabled |
| D | full toolkit (tools + persistent store + skill) |

Same model, prompt template, task inputs, token/time budget and success checker per task across arms.
A and B differ only by the ShaderLab MCP server, so the ablation isolates the tools.

## Task families (planned corpus, all original or synthetic)

1. Diagnose why a provided shader produces wrong output (injected source-level defect vs. spec).
2. Explain the result of an HLSL operation on edge inputs (verified against execution + spec text).
3. Find a numerical error in a hand-written expectation table.
4. Identify an invalid assumption (UB) in a test that "fails" (e.g. unmasked shift, race, uninitialised read).
5. Detect an incorrect transformation: a synthetic faulty toolchain wrapper that rewrites the source
   before DXC (clearly labelled synthetic; ground truth known).
6. Reduce a failing generated case to a minimal reproducer.
7. Diagnose a synthetic performance regression in a compute workload.

Genuine upstream DXC/driver defects will be added only with public references and permissive licences,
and kept separate from synthetic tasks.

## Metrics

Completion rate; correct-diagnosis rate; false-positive rate (reporting a compiler bug that is UB, test
error or noise); invalid-patch acceptance rate; tokens (input/output); tool calls; time to first useful
evidence; wall time; reproducibility (bundle replays); recovery after context reset (task resumed
without repeating completed runs). Repeated trials per task/arm; report means with 95% bootstrap
intervals, all failed runs included.

## Leakage controls

Expected answers and hidden checks live outside the workspace given to the agent; ShaderLab stores are
fresh per attempt (except arm D's designed memory, seeded only with non-answer prior work); retrieval
never indexes the task-answer directory.

## Tool-level measurements so far (not agent-level evidence)

| Measurement | Value | Source |
|---|---|---|
| Compact envelope size, typical calls | 255–805 bytes (CLI, fresh agent) ; execute pass ≈ 1.2 KB | E6, CLI runs |
| Fresh agent reproduced 2 bundles + ran an investigation using only AGENTS.md/SKILL.md | 11 commands, no source reading | E6 |
| Differential test, 3 configs, 1024 lanes | ≈ 1 s per case (cached compiles) | E4 |

These show the interface is usable and compact; they do not show that agents perform better.

## Next steps

1. Implement `bench/` runner: task manifests, arm configs, isolated workspaces, transcript + token capture
   for Claude Code (`claude -p --output-format stream-json`) and one local model harness.
2. Build 10–15 pilot tasks (families 1, 4, 5 first), run 3 trials × 4 arms, then revise targets.
3. Report results here with uncertainty, including failed and aborted runs.
