<#
.SYNOPSIS
    Wygodny launcher PowerShell (5.1+ / 7+) dla harness-ai — bez ręcznej aktywacji .venv.
.DESCRIPTION
    Automatycznie używa .venv\Scripts\python.exe obok tego skryptu.
    Przykłady:
      .\harness.ps1 doctor
      .\harness.ps1 doctor C:\projekty\MojaApka
      .\harness.ps1 browser deepseek
      .\harness.ps1 check deepseek
      .\harness.ps1 probe qwen --save-profile qwen
      .\harness.ps1 run C:\projekty\MojaApka --profile deepseek --launch-browser
      .\harness.ps1 smoke csharp-bugfix deepseek --launch-browser
      .\harness.ps1 stats
      .\harness.ps1 dashboard dashboard.html
      .\harness.ps1 export-log ostatnia_sesja.md
      .\harness.ps1 test
      .\harness.ps1 test-cdp
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Command = "help",

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $pyCmd) {
        Write-Error "Nie znaleziono $PythonExe ani python w PATH."
        exit 2
    }
    $PythonExe = $pyCmd.Source
}

$HarnessPy = Join-Path $RepoDir "web_agent_harness.py"
$SmokePy = Join-Path $RepoDir "smoke_live.py"

function Invoke-Py {
    param([string[]]$ArgList)
    & $PythonExe @ArgList
    exit $LASTEXITCODE
}

function Get-TailArgs {
    param([string[]]$Items, [int]$Skip)
    $list = New-Object System.Collections.Generic.List[string]
    for ($i = $Skip; $i -lt $Items.Count; $i++) {
        $list.Add($Items[$i])
    }
    return ,$list.ToArray()
}

function Show-HarnessHelp {
    Write-Host "harness-ai launcher (PowerShell) — używa: $PythonExe"
    Write-Host ""
    Write-Host "Komendy:"
    Write-Host "  .\harness.ps1 doctor [workspace]                Diagnostyka środowiska, narzędzi i CDP"
    Write-Host "  .\harness.ps1 compliance [--json]               Sprawdzenie licencji pakietów (.venv) i skan importów AST"
    Write-Host "  .\harness.ps1 init <workspace> [--force]        Przygotuj projekt: .harness.json + CRITERIA.md + zadania VS Code"
    Write-Host "  .\harness.ps1 mini <workspace> [--turbo] [...]  Minimalny 1-plikowy harness pod Qwena (--mode approve | --turbo)"
    Write-Host "  .\harness.ps1 install-vscode-ext [--build-only] Zbuduj (offline .vsix) i zainstaluj natywną wtyczkę VS Code"
    Write-Host "  .\harness.ps1 browser [profil]                  Uruchom Edge/Chrome z CDP 9222 i otwórz czat"
    Write-Host "  .\harness.ps1 tabs [--cdp URL]                  Wypisz ponumerowane otwarte karty CDP (do --tab / --dev-tab / --judge-tab)"
    Write-Host "  .\harness.ps1 presets                           Wypisz gotowe presety Dual-Chat (deepseek-dual, qwen-dual, ...)"
    Write-Host "  .\harness.ps1 wizard [workspace]                Interaktywny kreator konfiguracji (zapis projektowy lub globalny)"
    Write-Host "  .\harness.ps1 config <akcja> [argumenty...]     Profesjonalne zarządzanie konfiguracją (show|keys|set|get|unset|reset|validate|profile|preset)"
    Write-Host "  .\harness.ps1 check [profil] [flagi...]         Sprawdź selektory DOM profilu (zero wiadomości)"
    Write-Host "  .\harness.ps1 probe [profil] [flagi...]         Wykryj selektory DOM (np. --save-profile qwen)"
    Write-Host "  .\harness.ps1 run <workspace> [flagi...]        Uruchom agenta na wskazanym projekcie"
    Write-Host "  .\harness.ps1 dual <ws> [dev] [judge] [flagi..] Tryb v3.0: 2 chaty (Developer + Sędzia/Tester, PS + Python)"
    Write-Host "  .\harness.ps1 smoke [scenariusz] [profil] [...] Smoke test E2E (bugfix|web-bugfix|ps-bugfix|csharp-bugfix)"
    Write-Host "  .\harness.ps1 smoke-dual [scen] [dev] [judge]   Smoke test Dual-Chat v3.0 (domyślnie ps-py-dual: deepseek+gemini)"
    Write-Host "  .\harness.ps1 compare <p1,p2> [scenariusz] [...] Porównaj 2+ profile na tym samym zadaniu + raport HTML"
    Write-Host "  .\harness.ps1 stats [flagi...]                  Raport statystyk z stats.jsonl"
    Write-Host "  .\harness.ps1 sessions [workspace]              Lista ostatnich sesji do wznowienia (--resume)"
    Write-Host "  .\harness.ps1 dashboard [plik.html]             Wygeneruj offline dashboard HTML"
    Write-Host "  .\harness.ps1 export-log [plik.md]              Wyeksportuj najnowszy log sesji do Markdown"
    Write-Host "  .\harness.ps1 test                              Uruchom wszystkie testy jednostkowe"
    Write-Host "  .\harness.ps1 test-cdp                          Uruchom prawdziwe testy E2E na bezgłowym Edge CDP"
}

$cmdLower = $Command.ToLowerInvariant()
switch ($cmdLower) {
    "help" { Show-HarnessHelp; exit 0 }
    "-h" { Show-HarnessHelp; exit 0 }
    "--help" { Show-HarnessHelp; exit 0 }

    "doctor" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, $Rest[0], "--doctor") + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--doctor") + $Rest)
        }
    }

    "compliance" {
        $normComp = New-Object System.Collections.Generic.List[string]
        foreach ($tok in $Rest) {
            if ($tok -eq "--json") { $normComp.Add("--compliance-json") } else { $normComp.Add($tok) }
        }
        Invoke-Py (@($HarnessPy, "--compliance-audit") + $normComp.ToArray())
    }

    "init" {
        if ($Rest.Count -eq 0 -or $Rest[0].StartsWith("-")) {
            Write-Error "Podaj istniejący katalog projektu: .\harness.ps1 init <sciezka_projektu> [--force]"
            exit 2
        }
        $ws = $Rest[0]
        [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
        & $PythonExe @($HarnessPy, $ws, "--init-project-config", "--init-criteria") @extra
        $rc1 = $LASTEXITCODE
        if ($rc1 -ne 0) { exit $rc1 }
        & $PythonExe @($HarnessPy, $ws, "--init-vscode") @extra
        exit $LASTEXITCODE
    }

    "mini" {
        $miniPy = Join-Path $RepoDir "minimal\qwen_mini_harness.py"
        Invoke-Py (@($miniPy) + $Rest)
    }

    "install-vscode-ext" {
        $instPs1 = Join-Path $RepoDir "vscode-extension\install.ps1"
        $instParams = @{}
        foreach ($tok in $Rest) {
            $low = $tok.ToLowerInvariant()
            if ($low -in @("--build-only", "-buildonly", "build-only")) { $instParams["BuildOnly"] = $true }
            elseif ($low -in @("--uninstall", "-uninstall", "uninstall")) { $instParams["Uninstall"] = $true }
        }
        & $instPs1 @instParams
        exit $LASTEXITCODE
    }

    "browser" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, "--launch-browser", "--profile", $Rest[0]) + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--launch-browser", "--profile", "deepseek") + $Rest)
        }
    }

    "tabs" {
        Invoke-Py (@($HarnessPy, "--list-tabs") + $Rest)
    }

    "presets" {
        Invoke-Py (@($HarnessPy, "--list-dual-presets") + $Rest)
    }

    "wizard" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, $Rest[0], "--wizard") + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--wizard") + $Rest)
        }
    }

    "config" {
        $action = if ($Rest.Count -gt 0) { $Rest[0].ToLowerInvariant() } else { "show" }
        [string[]]$tail = Get-TailArgs -Items $Rest -Skip 1
        switch ($action) {
            "show" {
                if ($tail.Count -gt 0 -and -not $tail[0].StartsWith("-")) {
                    [string[]]$extra = Get-TailArgs -Items $tail -Skip 1
                    Invoke-Py (@($HarnessPy, $tail[0], "--config-show") + $extra)
                } else {
                    Invoke-Py (@($HarnessPy, "--config-show") + $tail)
                }
            }
            "keys" {
                Invoke-Py (@($HarnessPy, "--config-keys") + $tail)
            }
            "validate" {
                if ($tail.Count -gt 0 -and -not $tail[0].StartsWith("-")) {
                    [string[]]$extra = Get-TailArgs -Items $tail -Skip 1
                    Invoke-Py (@($HarnessPy, $tail[0], "--validate-config") + $extra)
                } else {
                    Invoke-Py (@($HarnessPy, "--validate-config") + $tail)
                }
            }
            "set" {
                if ($tail.Count -lt 2) {
                    Write-Error "Użycie: .\harness.ps1 config set <klucz> <wartość> [--project <katalog>]"
                    exit 2
                }
                $k = $tail[0]
                $v = $tail[1]
                [string[]]$restSet = Get-TailArgs -Items $tail -Skip 2
                $pyArgs = New-Object System.Collections.Generic.List[string]
                $pyArgs.Add($HarnessPy)
                $projPath = $null
                $extraOut = New-Object System.Collections.Generic.List[string]
                for ($i = 0; $i -lt $restSet.Count; $i++) {
                    if ($restSet[$i] -eq "--project" -and ($i + 1) -lt $restSet.Count) {
                        $projPath = $restSet[$i + 1]
                        $i++
                    } else {
                        $extraOut.Add($restSet[$i])
                    }
                }
                if ($null -ne $projPath) {
                    $pyArgs.Add($projPath)
                    $pyArgs.Add("--config-scope")
                    $pyArgs.Add("project")
                }
                $pyArgs.Add("--config-set")
                $pyArgs.Add("$k=$v")
                foreach ($e in $extraOut) { $pyArgs.Add($e) }
                Invoke-Py $pyArgs.ToArray()
            }
            "get" {
                if ($tail.Count -lt 1) {
                    Write-Error "Użycie: .\harness.ps1 config get <klucz> [workspace]"
                    exit 2
                }
                $k = $tail[0]
                [string[]]$extra = Get-TailArgs -Items $tail -Skip 1
                if ($extra.Count -gt 0 -and -not $extra[0].StartsWith("-")) {
                    [string[]]$more = Get-TailArgs -Items $extra -Skip 1
                    Invoke-Py (@($HarnessPy, $extra[0], "--config-get", $k) + $more)
                } else {
                    Invoke-Py (@($HarnessPy, "--config-get", $k) + $extra)
                }
            }
            "unset" {
                if ($tail.Count -lt 1) {
                    Write-Error "Użycie: .\harness.ps1 config unset <klucz> [--project <katalog>]"
                    exit 2
                }
                $k = $tail[0]
                [string[]]$restUn = Get-TailArgs -Items $tail -Skip 1
                $pyArgs = New-Object System.Collections.Generic.List[string]
                $pyArgs.Add($HarnessPy)
                $projPath = $null
                $extraOut = New-Object System.Collections.Generic.List[string]
                for ($i = 0; $i -lt $restUn.Count; $i++) {
                    if ($restUn[$i] -eq "--project" -and ($i + 1) -lt $restUn.Count) {
                        $projPath = $restUn[$i + 1]
                        $i++
                    } else {
                        $extraOut.Add($restUn[$i])
                    }
                }
                if ($null -ne $projPath) {
                    $pyArgs.Add($projPath)
                    $pyArgs.Add("--config-scope")
                    $pyArgs.Add("project")
                }
                $pyArgs.Add("--config-unset")
                $pyArgs.Add($k)
                foreach ($e in $extraOut) { $pyArgs.Add($e) }
                Invoke-Py $pyArgs.ToArray()
            }
            "reset" {
                $pyArgs = New-Object System.Collections.Generic.List[string]
                $pyArgs.Add($HarnessPy)
                $projPath = $null
                $extraOut = New-Object System.Collections.Generic.List[string]
                for ($i = 0; $i -lt $tail.Count; $i++) {
                    if ($tail[$i] -eq "--project" -and ($i + 1) -lt $tail.Count) {
                        $projPath = $tail[$i + 1]
                        $i++
                    } else {
                        $extraOut.Add($tail[$i])
                    }
                }
                if ($null -ne $projPath) {
                    $pyArgs.Add($projPath)
                    $pyArgs.Add("--config-scope")
                    $pyArgs.Add("project")
                }
                $pyArgs.Add("--config-reset")
                foreach ($e in $extraOut) { $pyArgs.Add($e) }
                Invoke-Py $pyArgs.ToArray()
            }
            "profile" {
                if ($tail.Count -lt 3) {
                    Write-Error "Użycie: .\harness.ps1 config profile <profil> <klucz> <wartość>  (np. config profile qwen url http://192.168.1.50:3000)"
                    exit 2
                }
                [string[]]$more = Get-TailArgs -Items $tail -Skip 3
                Invoke-Py (@($HarnessPy, "--profile-set", $tail[0], "$($tail[1])=$($tail[2])") + $more)
            }
            "preset" {
                if ($tail.Count -lt 3) {
                    Write-Error "Użycie: .\harness.ps1 config preset <nazwa> <dev_profil> <judge_profil> [--tab-mode new ...]"
                    exit 2
                }
                [string[]]$more = Get-TailArgs -Items $tail -Skip 3
                Invoke-Py (@($HarnessPy, "--preset-save", $tail[0], "--profile", $tail[1], "--judge-profile", $tail[2]) + $more)
            }
            default {
                Write-Host "Zarządzanie konfiguracją harness-ai:"
                Write-Host "  .\harness.ps1 config show [workspace]                      Tabela efektywnych ustawień ze źródłami"
                Write-Host "  .\harness.ps1 config keys                                  Pełny słownik kluczy i ich opisów"
                Write-Host "  .\harness.ps1 config set <klucz> <wartość> [--project dir] Zapisz ustawienie globalnie lub w projekcie"
                Write-Host "  .\harness.ps1 config get <klucz> [workspace]               Odczytaj wartość i źródło klucza"
                Write-Host "  .\harness.ps1 config unset <klucz> [--project dir]         Usuń ustawienie z wybranej warstwy"
                Write-Host "  .\harness.ps1 config reset [--project dir]                 Zresetuj plik konfiguracji"
                Write-Host "  .\harness.ps1 config validate [workspace]                  Sprawdź poprawność wszystkich plików konfiguracji"
                Write-Host "  .\harness.ps1 config profile <profil> <klucz> <wartość>    Zmień pole profilu w profiles.json"
                Write-Host "  .\harness.ps1 config preset <nazwa> <dev> <judge> [...]    Zapisz preset w dual_presets.json"
                exit 0
            }
        }
    }

    "check" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, "--profile", $Rest[0], "--check") + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--profile", "deepseek", "--check") + $Rest)
        }
    }

    "probe" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, "--profile", $Rest[0], "--probe") + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--profile", "qwen", "--probe") + $Rest)
        }
    }

    "run" {
        if ($Rest.Count -eq 0) {
            Write-Error "Podaj katalog projektu: .\harness.ps1 run <sciezka_projektu> [--profile deepseek ...]"
            exit 2
        }
        Invoke-Py (@($HarnessPy) + $Rest)
    }

    "dual" {
        if ($Rest.Count -eq 0) {
            Write-Error "Podaj katalog projektu: .\harness.ps1 dual <sciezka_projektu> [devProfile| --preset NAZWA] [judgeProfile] [flagi...]"
            exit 2
        }
        $ws = $Rest[0]
        # Normalizuj skrót --preset -> --dual-preset
        $normRest = New-Object System.Collections.Generic.List[string]
        foreach ($tok in $Rest) {
            if ($tok -eq "--preset") { $normRest.Add("--dual-preset") } else { $normRest.Add($tok) }
        }
        [string[]]$rArr = $normRest.ToArray()
        $hasPreset = ($rArr -contains "--dual-preset")
        if ($rArr.Count -gt 1 -and -not $rArr[1].StartsWith("-")) {
            $devProf = $rArr[1]
            $judgeProf = $devProf
            $skip = 2
            if ($rArr.Count -gt 2 -and -not $rArr[2].StartsWith("-")) {
                $judgeProf = $rArr[2]
                $skip = 3
            }
            [string[]]$extra = Get-TailArgs -Items $rArr -Skip $skip
            Invoke-Py (@($HarnessPy, $ws, "--dual", "--profile", $devProf, "--judge-profile", $judgeProf) + $extra)
        } else {
            [string[]]$extra = Get-TailArgs -Items $rArr -Skip 1
            Invoke-Py (@($HarnessPy, $ws, "--dual") + $extra)
        }
    }

    "smoke-dual" {
        $normRest = New-Object System.Collections.Generic.List[string]
        foreach ($tok in $Rest) {
            if ($tok -eq "--preset") { $normRest.Add("--dual-preset") } else { $normRest.Add($tok) }
        }
        [string[]]$rArr = $normRest.ToArray()
        $hasPreset = ($rArr -contains "--dual-preset")
        $scen = "ps-py-dual"
        $skip = 0
        if ($rArr.Count -gt 0 -and -not $rArr[0].StartsWith("-")) {
            $scen = $rArr[0]
            $skip = 1
        }
        if ($rArr.Count -gt $skip -and -not $rArr[$skip].StartsWith("-")) {
            $devProf = $rArr[$skip]
            $judgeProf = $devProf
            $skip = $skip + 1
            if ($rArr.Count -gt $skip -and -not $rArr[$skip].StartsWith("-")) {
                $judgeProf = $rArr[$skip]
                $skip = $skip + 1
            }
            [string[]]$extra = Get-TailArgs -Items $rArr -Skip $skip
            Invoke-Py (@($SmokePy, "--dual", "--scenario", $scen, "--profile", $devProf, "--judge-profile", $judgeProf) + $extra)
        } else {
            [string[]]$extra = Get-TailArgs -Items $rArr -Skip $skip
            if ($hasPreset) {
                Invoke-Py (@($SmokePy, "--dual", "--scenario", $scen) + $extra)
            } else {
                Invoke-Py (@($SmokePy, "--dual", "--scenario", $scen, "--profile", "deepseek", "--judge-profile", "deepseek") + $extra)
            }
        }
    }

    "smoke" {
        $scen = "bugfix"
        $prof = "deepseek"
        $skip = 0
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            $scen = $Rest[0]
            $skip = 1
            if ($Rest.Count -gt 1 -and -not $Rest[1].StartsWith("-")) {
                $prof = $Rest[1]
                $skip = 2
            }
        }
        [string[]]$extra = Get-TailArgs -Items $Rest -Skip $skip
        Invoke-Py (@($SmokePy, "--scenario", $scen, "--profile", $prof) + $extra)
    }

    "compare" {
        if ($Rest.Count -eq 0) {
            Write-Error "Podaj profile po przecinku: .\harness.ps1 compare deepseek,gemini [csharp-bugfix]"
            exit 2
        }
        $profs = ($Rest[0].Trim() -replace '[\s;]+', ',')
        $scen = "csharp-bugfix"
        $skip = 1
        if ($Rest.Count -gt 1 -and -not $Rest[1].StartsWith("-")) {
            $scen = $Rest[1]
            $skip = 2
        }
        [string[]]$extra = Get-TailArgs -Items $Rest -Skip $skip
        $baseArgs = @($SmokePy, "--compare", $profs, "--scenario", $scen, "--new-thread", "--record-stats")
        if (-not ($extra -contains "--html-report")) {
            $baseArgs += @("--html-report", "compare.html")
        }
        Invoke-Py ($baseArgs + $extra)
    }

    "stats" {
        Invoke-Py (@($HarnessPy, "--stats") + $Rest)
    }

    "sessions" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, $Rest[0], "--sessions") + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--sessions") + $Rest)
        }
    }

    "dashboard" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, "--stats-html", $Rest[0]) + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--stats-html", "dashboard.html") + $Rest)
        }
    }

    "export-log" {
        if ($Rest.Count -gt 0 -and -not $Rest[0].StartsWith("-")) {
            [string[]]$extra = Get-TailArgs -Items $Rest -Skip 1
            Invoke-Py (@($HarnessPy, "--export-log", "--export-out", $Rest[0]) + $extra)
        } else {
            Invoke-Py (@($HarnessPy, "--export-log", "--export-out", "ostatnia_sesja.md") + $Rest)
        }
    }

    "test" {
        Push-Location $RepoDir
        try {
            [string[]]$pyArgs = @("-m", "unittest", "discover", "-s", "tests", "-v") + $Rest
            & $PythonExe @pyArgs
            exit $LASTEXITCODE
        } finally {
            Pop-Location
        }
    }

    "test-cdp" {
        Push-Location $RepoDir
        $prev = $env:HARNESS_REAL_CDP_TESTS
        try {
            $env:HARNESS_REAL_CDP_TESTS = "1"
            [string[]]$pyArgs = @("-m", "unittest", "tests.test_real_cdp_e2e", "-v") + $Rest
            & $PythonExe @pyArgs
            exit $LASTEXITCODE
        } finally {
            if ($null -eq $prev) {
                Remove-Item Env:HARNESS_REAL_CDP_TESTS -ErrorAction SilentlyContinue
            } else {
                $env:HARNESS_REAL_CDP_TESTS = $prev
            }
            Pop-Location
        }
    }

    default {
        # Przekaż nierozpoznane argumenty wprost do web_agent_harness.py
        Invoke-Py (@($HarnessPy, $Command) + $Rest)
    }
}
