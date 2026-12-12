param(
    [switch]$Yes,
    [switch]$SkipOllama,
    [switch]$SkipModels,
    [switch]$SkipLauncher,
    [string]$AppDir
)

$ErrorActionPreference = "Stop"
$installer = Join-Path $PSScriptRoot "dist\racer-installer.exe"
$arguments = @()

if ($Yes) { $arguments += "--yes" }
if ($SkipOllama) { $arguments += "--skip-ollama" }
if ($SkipModels) { $arguments += "--skip-models" }
if ($SkipLauncher) { $arguments += "--skip-launcher" }
if ($AppDir) { $arguments += "--app-dir"; $arguments += $AppDir }

if (Test-Path $installer) {
    & $installer @arguments
    exit $LASTEXITCODE
}

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw "Python 3.10 or newer is required, but winget is unavailable."
        }
        winget install --id Python.Python.3.14 --exact `
            --accept-package-agreements --accept-source-agreements
    }
}

if (Get-Command python -ErrorAction SilentlyContinue) {
    & python (Join-Path $PSScriptRoot "installer.py") @arguments
} else {
    & py -3 (Join-Path $PSScriptRoot "installer.py") @arguments
}
