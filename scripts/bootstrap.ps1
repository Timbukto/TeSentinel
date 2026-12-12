<#
.SYNOPSIS
  Bootstrap Tesla Sentry AI on a fresh Windows machine (laptop or the 4060 desktop).
.PARAMETER WithML
  Also install the optional ML extras (Ultralytics/PyTorch) — use on the desktop.
.PARAMETER WithWeb
  Also install the web UI extras (FastAPI/Uvicorn).
.PARAMETER WithDecrypt
  Also install the decrypt extras (pycryptodome/requests) for 2026.20+ encrypted clips.
.EXAMPLE
  .\scripts\bootstrap.ps1
  .\scripts\bootstrap.ps1 -WithML -WithWeb
#>
param([switch]$WithML, [switch]$WithWeb, [switch]$WithDecrypt)

$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating .venv ..."
    python -m venv .venv
}

$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --upgrade pip

$extras = @()
if ($WithML) { $extras += "ml" }
if ($WithWeb) { $extras += "web" }
if ($WithDecrypt) { $extras += "decrypt" }
if ($extras.Count -gt 0) {
    $spec = ".[" + ($extras -join ",") + "]"
    Write-Host "Installing project + extras: $spec ..."
    & $py -m pip install -e "$spec"
} else {
    Write-Host "Installing project (core only) ..."
    & $py -m pip install -e .
}

Write-Host "`nRunning doctor ..."
& $py -m tesla_sentry_ai doctor

Write-Host "`nDone. Next steps:"
Write-Host "  1) Copy configs\desktop-4060.yaml to configs\local.yaml and tweak paths (desktop), or use configs\laptop.yaml (dev)."
Write-Host "  2) Try the synthetic demo:  $py -m tesla_sentry_ai demo --library demo_output"
Write-Host "  3) With the real thumbstick:  $py -m tesla_sentry_ai pipeline --source <USB>:\TeslaDashcam --library <library> --config configs\desktop-4060.yaml"
Write-Host "  4) Web review UI (needs -WithWeb):  $py -m tesla_sentry_ai serve --library <library>"
