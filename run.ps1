<#
.SYNOPSIS
    Launcher dla minimalnego harnessa Python (gałąź minimal-qwen).
    Automatycznie używa .venv z katalogu harnessa, ale działa na BIEŻĄCYM katalogu
    otwartym w terminalu VS Code (albo na ścieżce wskazanej przez --workspace).
.EXAMPLE
    # Będąc w terminalu VS Code dowolnego otwartego projektu:
    C:\Tools\qwen-harness\run.ps1
    C:\Tools\qwen-harness\run.ps1 --domain chat.local --pick-tab --loop
    C:\Tools\qwen-harness\run.ps1 --active --turbo --test-cmd "pytest -q"
    C:\Tools\qwen-harness\run.ps1 --probe --save-config
    C:\Tools\qwen-harness\run.ps1 --list-tabs
#>
$ErrorActionPreference = "Stop"

$HarnessDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ScriptPy   = Join-Path $HarnessDir "qwen_harness.py"
$VenvPy     = Join-Path $HarnessDir ".venv\Scripts\python.exe"
$ConfigJson = Join-Path $HarnessDir "config.json"

if (Test-Path -LiteralPath $VenvPy) {
    $PyExe = $VenvPy
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PyExe = "python"
} else {
    Write-Error "Nie znaleziono Pythona ani .venv w '$HarnessDir'. Utwórz środowisko: python -m venv .venv ; .\.venv\Scripts\python.exe -m pip install -r requirements.txt"
    exit 1
}

# Domyślnie nie podpinaj --workspace przy samych flagach diagnostycznych (--list-tabs / --check / --probe / --help)
$passedArgs = @($args)
$hasWorkspace = $false
$hasConfig    = $false
$isDiagOnly   = $false

foreach ($a in $passedArgs) {
    if ($a -eq "--workspace" -or $a -eq "-w") { $hasWorkspace = $true }
    if ($a -eq "--config" -or $a -eq "-c")    { $hasConfig = $true }
    if ($a -in @("--list-tabs", "--check", "--probe", "--audit", "-h", "--help")) { $isDiagOnly = $true }
}

$finalArgs = @($ScriptPy)
if (-not $hasConfig -and (Test-Path -LiteralPath $ConfigJson)) {
    $finalArgs += @("--config", $ConfigJson)
}
if (-not $hasWorkspace -and -not $isDiagOnly) {
    $finalArgs += @("--workspace", (Get-Location).Path)
}
$finalArgs += $passedArgs

& $PyExe @finalArgs
exit $LASTEXITCODE
