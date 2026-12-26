<#
.SYNOPSIS
    Buduje (offline, bez npm) i instaluje lokalną wtyczkę VS Code dla harness-ai.
.EXAMPLE
    .\vscode-extension\install.ps1                  # zbuduj .vsix i zainstaluj w VS Code
    .\vscode-extension\install.ps1 -BuildOnly       # tylko zbuduj pakiet .vsix do ręcznej instalacji
    .\vscode-extension\install.ps1 -Uninstall       # odinstaluj wtyczkę z VS Code
#>
[CmdletBinding()]
param(
    [switch]$BuildOnly,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ExtDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir = Split-Path -Parent $ExtDir
$Pkg = Get-Content (Join-Path $ExtDir "package.json") -Raw | ConvertFrom-Json
$ExtFullId = "$($Pkg.publisher).$($Pkg.name)"
$ExtFolderName = "$ExtFullId-$($Pkg.version)"

$CodeCmd = Get-Command code -ErrorAction SilentlyContinue

if ($Uninstall) {
    if ($null -ne $CodeCmd) {
        & $CodeCmd.Source --uninstall-extension $ExtFullId
    }
    $manualDir = Join-Path $env:USERPROFILE ".vscode\extensions\$ExtFolderName"
    if (Test-Path -LiteralPath $manualDir) {
        Remove-Item -Recurse -Force $manualDir
    }
    Write-Host "[VSCODE EXT] Odinstalowano rozszerzenie $ExtFullId."
    exit 0
}

$PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $py) {
        Write-Error "Nie znaleziono .venv\Scripts\python.exe ani python w PATH."
        exit 2
    }
    $PythonExe = $py.Source
}

$BuildPy = Join-Path $ExtDir "build_vsix.py"
$VsixOut = Join-Path $ExtDir "dist\$($Pkg.name)-$($Pkg.version).vsix"
& $PythonExe $BuildPy --out $VsixOut
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($BuildOnly) {
    Write-Host "[VSCODE EXT] Gotowy pakiet offline VSIX: $VsixOut"
    Write-Host "Instalacja na innej maszynie: code --install-extension `"$VsixOut`" --force"
    exit 0
}

if ($null -ne $CodeCmd) {
    Write-Host "[VSCODE EXT] Instaluję przez VS Code CLI ($($CodeCmd.Source))..."
    & $CodeCmd.Source --install-extension $VsixOut --force
    if ($LASTEXITCODE -eq 0) {
        Write-Host "[VSCODE EXT] Zainstalowano $ExtFullId v$($Pkg.version)! Przeładuj okno VS Code (Ctrl+Shift+P -> Developer: Reload Window)."
        exit 0
    }
    Write-Warning "code --install-extension zwrócił kod $LASTEXITCODE — przełączam na instalację lokalną do %USERPROFILE%\.vscode\extensions."
}

$TargetDir = Join-Path $env:USERPROFILE ".vscode\extensions\$ExtFolderName"
if (Test-Path -LiteralPath $TargetDir) { Remove-Item -Recurse -Force $TargetDir }
New-Item -ItemType Directory -Path (Join-Path $TargetDir "media") -Force | Out-Null
foreach ($rel in @("package.json", "extension.js", "command_builder.js", "README.md", "media\icon.svg")) {
    Copy-Item -LiteralPath (Join-Path $ExtDir $rel) -Destination (Join-Path $TargetDir $rel) -Force
}
Write-Host "[VSCODE EXT] Zainstalowano lokalnie w: $TargetDir"
Write-Host "Przeładuj VS Code (Ctrl+Shift+P -> Developer: Reload Window), a po lewej pojawi się ikona 'Harness AI'."
