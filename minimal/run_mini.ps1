<#
.SYNOPSIS
    Minimalny launcher PowerShell dla minimal/qwen_mini_harness.py (1 czat, tryb approve lub turbo).
.EXAMPLE
    .\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --mode approve --strict
    .\minimal\run_mini.ps1 C:\Dev\MojProjekt --profile qwen --turbo --strict
    .\minimal\run_mini.ps1 --check --profile qwen --url https://qwen.local
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$MiniDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir = Split-Path -Parent $MiniDir
$ScriptPy = Join-Path $MiniDir "qwen_mini_harness.py"

$PythonExe = Join-Path $MiniDir ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $py) {
        Write-Error "Nie znaleziono .venv\Scripts\python.exe ani python w PATH."
        exit 2
    }
    $PythonExe = $py.Source
}

& $PythonExe @($ScriptPy) @Rest
exit $LASTEXITCODE
