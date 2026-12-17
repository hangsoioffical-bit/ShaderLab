# Configure and build the native D3D12 runner (Release, x64).
# Usage: pwsh scripts/build_native.ps1 [-Clean]
param([switch]$Clean)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$src = Join-Path $root "native/d3d12_runner"
$out = Join-Path $root "build/native"
if ($Clean -and (Test-Path $out)) { Remove-Item -Recurse -Force $out }
cmake -S $src -B $out -G "Visual Studio 17 2022" -A x64
if ($LASTEXITCODE -ne 0) { throw "cmake configure failed ($LASTEXITCODE)" }
cmake --build $out --config Release
if ($LASTEXITCODE -ne 0) { throw "cmake build failed ($LASTEXITCODE)" }
$exe = Join-Path $out "Release/shaderlab-d3d12-runner.exe"
if (-not (Test-Path $exe)) { throw "runner not found at $exe" }
& $exe list-adapters | Out-Null
if ($LASTEXITCODE -ne 0) { throw "runner smoke check failed ($LASTEXITCODE)" }
Write-Output "built $exe"
