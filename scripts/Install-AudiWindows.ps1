# Windows PowerShell 5.1 and PowerShell 7
[CmdletBinding()]
param([string]$PythonExecutable)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root '.venv'
$python = Join-Path $venv 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    if ($PythonExecutable) {
        & $PythonExecutable -m venv $venv
    } else {
        & py -3.13 -m venv $venv
    }
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.13 virtual environment creation failed.' }
}

& $python -m pip install -r (Join-Path $root 'requirements.lock')
if ($LASTEXITCODE -ne 0) { throw 'Runtime dependency installation failed.' }
& $python -m pip install --no-deps $root
if ($LASTEXITCODE -ne 0) { throw 'Application installation failed.' }
& $python -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Installed dependency verification failed.' }
