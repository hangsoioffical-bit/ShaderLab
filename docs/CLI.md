# CLI reference

`uv run shaderlab [--home DIR] [--pretty] <tool> [--param value ...]`

* Every MCP tool is a subcommand with the same name (underscores or hyphens) and the same parameters
  (`snake_case` → `--kebab-case`). `uv run shaderlab <tool> --help` shows each parameter's description.
* `--home DIR` selects the evidence store (default `$SHADERLAB_HOME` or `./.shaderlab`).
* `--mode compact|standard|full` controls response detail (default compact).
* List/dict parameters take JSON or `@file.json` (a `.json` file under the current directory or the
  repository, at most 32 MiB); list-of-strings also accepts comma-separated values.
* `--grep` filters by literal substrings; `|` separates alternatives (it is not a regex).
  Values starting with `-` need `=`: `--args=-O0`.
* Output: one JSON envelope on stdout. Exit code 0 = the tool ran (any verdict), 1 = `status:"error"`,
  2 = usage error.
* `shaderlab tools` lists tools with `read_only` / `idempotent` flags.

## Examples

```powershell
uv run shaderlab get_environment --mode standard
uv run shaderlab compile_shader --source "RWStructuredBuffer<uint> O : register(u0); [numthreads(1,1,1)] void main(){ O[0]=1u; }"
uv run shaderlab inspect_shader --artifact-id sha256:1c3193cb05d1 --grep "dx.op" --limit 10
uv run shaderlab create_test_case --testcase "@corpus/handwritten/root_constants_affine.json"
uv run shaderlab run_differential_test --testcase-id tc_… --configs '[{"adapter":"hw:0","args":["-O3"]},{"adapter":"warp","args":["-O0"]}]'
uv run shaderlab get_run --run-id run_… --section mismatches --limit 5
uv run shaderlab record_result --hypothesis-id hyp_… --status supported --run-ids '["diff_…"]' --note "all configs agree"
uv run shaderlab reproduce_run --bundle .shaderlab/reproducers/diff_….json
```

## Python API

`from shaderlab.api import ShaderLab` — the same methods, keyword arguments, and envelope dicts.

## MCP

`uv run shaderlab-mcp` (stdio). Configuration examples: `examples/mcp/`.
