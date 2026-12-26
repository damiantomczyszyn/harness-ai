<#
.SYNOPSIS
    Bezpieczna publikacja repozytorium harness-ai na GitHub (audyt przed wysłaniem + push main i wszystkich tagów).
.EXAMPLE
    # 1. Tylko sprawdzenie gotowości do publikacji (bez wysyłania):
    .\publish_github.ps1 -CheckOnly

    # 2. Podpięcie istniejącego pustego repo na GitHub i push (main + wszystkie tagi):
    .\publish_github.ps1 -RepoUrl "https://github.com/TWOJ_LOGIN/harness-ai.git"

    # 3. Automatyczne utworzenie prywatnego repozytorium przez GitHub CLI (gh) i push:
    .\publish_github.ps1 -CreatePrivate -RepoName "harness-ai"
#>
[CmdletBinding()]
param(
    [string]$RepoUrl = "",
    [string]$RepoName = "harness-ai",
    [switch]$CreatePrivate,
    [switch]$CreatePublic,
    [switch]$CheckOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $RepoDir
try {
    Write-Host "================ AUDYT PRZED PUBLIKACJĄ NA GITHUB ================"

    # 1. Czystość drzewa roboczego
    $dirty = git status --short
    if ($dirty) {
        Write-Warning "Masz niezacommitowane zmiany w repozytorium:`n$dirty"
        Write-Host "Zacommituj je najpierw albo użyj czystego stanu przed publikacją."
        exit 2
    }
    Write-Host "[OK]   Drzewo Git jest czyste (gałąź: $(git branch --show-current))."

    # 2. Sprawdzenie, czy nie ma śledzonych katalogów prywatnych/tymczasowych
    $tracked = git ls-files
    $forbidden = @($tracked | Where-Object { $_ -match "^(sandbox/|sandbox2/|\.env|.*\.vsix$|.*\.log$|dashboard\.html$|compare\.html$)" })
    if ($forbidden.Count -gt 0) {
        Write-Error "Wykryto niedozwolone pliki w indeksie Git: $($forbidden -join ', ')"
        exit 2
    }
    Write-Host "[OK]   Brak prywatnych katalogów (sandbox/, sandbox2/, .env, .vsix, .log) w indeksie Git."

    # 3. Skan PII / ścieżek użytkownika w plikach produkcyjnych (poza syntetycznymi tokenami w tests/)
    $userName = $env:USERNAME
    $piiHits = @()
    foreach ($f in $tracked) {
        if ($f -like "tests/*") { continue }
        if (Test-Path -LiteralPath $f) {
            if ($userName -and $userName.Length -ge 3) {
                $m1 = Select-String -LiteralPath $f -Pattern ("C:\\Users\\" + [regex]::Escape($userName)) -ErrorAction SilentlyContinue
                if ($m1) { $piiHits += $m1 }
            }
            $m2 = Select-String -LiteralPath $f -Pattern "(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)" -ErrorAction SilentlyContinue
            if ($m2) { $piiHits += $m2 }
        }
    }
    if ($piiHits.Count -gt 0) {
        Write-Warning "Znaleziono potencjalne ścieżki osobiste lub sekrety:"
        $piiHits | Format-Table Path, LineNumber, Line -AutoSize
        exit 2
    }
    Write-Host "[OK]   0 ścieżek osobistych i 0 sekretów w śledzonych plikach."

    # 4. Audyt compliance i licencji
    & (Join-Path $RepoDir "harness.ps1") compliance | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Audyt compliance nie przeszedł — sprawdź .\harness.ps1 compliance."
        exit 2
    }
    Write-Host "[OK]   Sprawdzenie licencji i importów AST: PASS."

    $tagCount = @(git tag -l).Count
    Write-Host "[INFO] Liczba wersji (tagów Git) gotowych do wypchnięcia: $tagCount"
    Write-Host "=================================================================="

    if ($CheckOnly) {
        Write-Host "[GOTOWE] Repozytorium przeszło audyt i jest w 100% gotowe do publikacji na GitHub."
        exit 0
    }

    if ($CreatePrivate -or $CreatePublic) {
        $gh = Get-Command gh -ErrorAction SilentlyContinue
        if ($null -eq $gh) {
            Write-Error "Nie znaleziono GitHub CLI (gh). Podaj ręcznie -RepoUrl https://github.com/TWOJ_LOGIN/harness-ai.git"
            exit 2
        }
        $vis = if ($CreatePublic) { "--public" } else { "--private" }
        Write-Host "[GITHUB] Tworzę repozytorium '$RepoName' ($vis) i wypycham main + tagi..."
        & $gh.Source repo create $RepoName $vis --source . --remote origin --push
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        git push origin --tags
        exit $LASTEXITCODE
    }

    if ($RepoUrl) {
        $existing = git remote get-url origin 2>$null
        if ($LASTEXITCODE -eq 0 -and $existing) {
            git remote set-url origin $RepoUrl
        } else {
            git remote add origin $RepoUrl
        }
        Write-Host "[GITHUB] Wypycham gałąź main oraz wszystkie tagi ($tagCount) do $RepoUrl..."
        git push -u origin main
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        git push origin --tags
        exit $LASTEXITCODE
    }

    Write-Host ""
    Write-Host "Aby wypchnąć projekt na swojego GitHuba, uruchom jedną z komend:"
    Write-Host "  1) Przez GitHub CLI (tworzy prywatne repo i robi push):"
    Write-Host "     .\publish_github.ps1 -CreatePrivate -RepoName harness-ai"
    Write-Host "  2) Na istniejące puste repo GitHub:"
    Write-Host "     .\publish_github.ps1 -RepoUrl https://github.com/TWOJ_LOGIN/harness-ai.git"
    Write-Host ""
    Write-Host "Następnie na docelowej maszynie (3 komendy):"
    Write-Host "  git clone https://github.com/TWOJ_LOGIN/harness-ai.git C:\DevTools\harness-ai"
    Write-Host "  cd C:\DevTools\harness-ai ; python -m venv .venv ; .\.venv\Scripts\python.exe -m pip install -r requirements.txt"
    Write-Host "  .\harness.ps1 install-vscode-ext"
} finally {
    Pop-Location
}
