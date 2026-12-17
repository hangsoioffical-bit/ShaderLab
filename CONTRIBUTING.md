# Contributing

1. Read [AGENTS.md](AGENTS.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
2. `uv sync`, build the runner (see README), `uv run pytest -q`.
3. Keep changes small and evidence-backed:
   * verify upstream APIs against the pinned versions (`uv.lock`, Windows SDK) before using them;
   * add tests (unit tests must not need a GPU; mark GPU tests via the existing `requires_native` skip);
   * keep tool outputs bounded and facts separate from heuristics;
   * enforce limits in code, never only in prompts or docs.
4. Record experiments in `docs/EXPERIMENT_LEDGER.md` (including failed and rejected ones) and new
   limitations in `docs/KNOWN_LIMITATIONS.md`.
5. Test cases added to `corpus/` must be original or appropriately licensed, UB-free where claimed, and
   carry an honest `oracle.kind`. Synthetic injected defects must be labelled as synthetic.
6. Code, docs and tool schemas are in English.

By contributing you agree that your contribution is licensed under Apache-2.0.
