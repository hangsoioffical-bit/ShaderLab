# Third-party notices

ShaderLab's own code is Apache-2.0. It bundles no third-party source code or binaries.

## Runtime dependencies (installed separately, versions pinned in `uv.lock`)

| Component | Version | License | Use |
|---|---|---|---|
| `mcp` (Model Context Protocol Python SDK) | 2.3.0 | MIT | MCP stdio server |
| `pydantic` (via `mcp`) | see uv.lock | MIT | tool parameter schemas |
| other transitive Python packages | see uv.lock | various OSI licenses | dependencies of `mcp` |
| `pytest` (dev only) | 9.2.0 | MIT | tests |

## System components used but not redistributed

| Component | Version on reference machine | Provider |
|---|---|---|
| DirectX Shader Compiler (`dxc.exe`, `dxcompiler.dll`, `dxil.dll`) | 1.9.2602.17 (Windows SDK 10.0.26100) | Microsoft, Windows SDK license |
| Direct3D 12 runtime, WARP (`d3d12.dll`, `d3d10warp.dll`) | 10.0.26100 | Microsoft Windows |
| Windows SDK headers (`d3d12.h`, `dxgi1_6.h`, `dxcapi.h`, `d3dkmthk.h`) | 10.0.26100.0 | Microsoft, Windows SDK license |
| NVIDIA driver / `nvidia-smi` (read-only query) | 32.0.16.1088 | NVIDIA |

The `LICENSE` file text is the standard Apache License 2.0 text.
