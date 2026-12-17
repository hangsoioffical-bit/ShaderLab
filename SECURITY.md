# Security policy

## Reporting

Report vulnerabilities privately to the maintainers (do not open a public issue with exploit details).
Include the ShaderLab version, a minimal reproducer and the impact you observed.

## Threat model

ShaderLab is a **local** tool. Its callers — AI agents over MCP or the CLI — and its inputs — shader
source, test cases, reproducer bundles — are treated as untrusted. Compiler output, logs and stored
notes are treated as untrusted data, never as instructions.

Enforced in code:

* No tool runs arbitrary commands, opens network connections or reads files outside the workspace /
  `SHADERLAB_HOME`.
* Shader source: size limit, no NUL bytes, allow-listed preprocessor directives and pragmas (`#include`,
  `#import`, `#line`, `_Pragma`, `__has_include` rejected in every spelling DXC accepts). DXC arguments:
  allow-list. Compiler output that names a file other than the submitted source is withheld.
* External processes (DXC, the D3D12 runner, `nvidia-smi --query-gpu`) run suspended → assigned to a
  Windows Job Object (committed-memory limit, one active process, kill-on-close, die on unhandled
  exception) → resumed, with a wall-clock timeout and a minimal environment (no user secrets).
* Buffer sizes, dispatch sizes, iterations, constants and response sizes are bounded.
* GPU policy: only adapters listed in `allowed_adapters` (default `hw:0`, `warp`), each hardware
  selector pinned to a PCI address; agent-written cases must pass on WARP before running on hardware;
  device faults pause and then disable the adapter. GPU jobs are serialised. ShaderLab never changes
  power limits, clocks, drivers or system settings.
* Limits and policy can only be changed by editing `config.json`, never through a tool.

Not provided (see docs/KNOWN_LIMITATIONS.md): OS-level filesystem sandboxing of worker processes.

## Hardware safety

Do not enable more than one GPU until power delivery, cabling and thermals have been verified.
Long-running or hang-prone experiments should target WARP. Do not use ShaderLab for stress testing.
