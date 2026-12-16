<#
.SYNOPSIS
Run the full KOReader Morning Paper daily pipeline on Windows.

.DESCRIPTION
Executes:
  1. scripts/paper-feeds.py   (collect RSS/Atom feeds -> candidates.json / queue.txt)
  2. optional curate_command  (if configured in config.json)
  3. scripts/paper-build.py   (fetch articles, build dated EPUB, publish to Calibre/OPDS)

Logs timestamped output to <data_dir>\pipeline.log.
#>
[CmdletBinding()]
param(
    [string]$Config = "",
    [string]$Date = "",
    [switch]$SkipFeeds
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8:replace"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Python = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

if ($Config) {
    $env:MORNING_PAPER_CONFIG = (Resolve-Path $Config).Path
} elseif (-not $env:MORNING_PAPER_CONFIG) {
    $DefaultCfg = Join-Path $RepoRoot "config.json"
    if (Test-Path $DefaultCfg) {
        $env:MORNING_PAPER_CONFIG = $DefaultCfg
    }
}

$InspectCode = "import json, pathlib, sys; sys.path.insert(0, r'$RepoRoot\scripts'); from paper_config import load; c = load(); print(json.dumps({'data_dir': str(pathlib.Path(c['data_dir']).expanduser()), 'curate_command': str(c.get('curate_command') or '').strip(), 'curation_enabled': bool(c.get('curation_enabled', True))}))"
$MetaJson = & $Python -c $InspectCode
if ($LASTEXITCODE -ne 0) {
    throw "Failed to load configuration using $Python"
}
$Meta = $MetaJson | ConvertFrom-Json
$DataDir = $Meta.data_dir
$CurateCommand = $Meta.curate_command
$CurationEnabled = [bool]$Meta.curation_enabled

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
$env:MORNING_PAPER_DATA_DIR = $DataDir
$LogFile = Join-Path $DataDir "pipeline.log"

function Write-Log {
    param([string]$Message)
    $Line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Write-Output $Line
    Add-Content -Path $LogFile -Value $Line -Encoding UTF8
}

function Invoke-Logged {
    param([scriptblock]$Command, [string]$Label)
    $PrevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        & $Command 2>&1 | ForEach-Object {
            $Text = $_.ToString()
            Write-Output $Text
            Add-Content -Path $LogFile -Value $Text -Encoding UTF8
        }
        $Code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $PrevPref
    }
    if ($Code -and $Code -ne 0) {
        throw "$Label exited with code $Code"
    }
}

Push-Location $RepoRoot
try {
    Write-Log "=== Starting KOReader Morning Paper pipeline ==="

    if (-not $SkipFeeds) {
        Write-Log "Step 1/3: Running paper-feeds.py"
        $FeedsScript = Join-Path $RepoRoot "scripts\paper-feeds.py"
        Invoke-Logged -Label "paper-feeds.py" -Command { & $Python $FeedsScript }
    } else {
        Write-Log "Step 1/3: Skipped paper-feeds.py (-SkipFeeds)"
    }

    if ($CurateCommand) {
        Write-Log "Step 2/3: Running custom curate_command: $CurateCommand"
        Invoke-Logged -Label "curate_command" -Command { Invoke-Expression $CurateCommand }
    } elseif ($CurationEnabled -and -not $SkipFeeds) {
        Write-Log "Step 2/3: Running paper-curate.py (Gemini)"
        $CurateScript = Join-Path $RepoRoot "scripts\paper-curate.py"
        Invoke-Logged -Label "paper-curate.py" -Command { & $Python $CurateScript }
    } else {
        Write-Log "Step 2/3: Curation disabled or skipped"
    }

    Write-Log "Step 3/3: Running paper-build.py"
    $BuildArgs = @((Join-Path $RepoRoot "scripts\paper-build.py"))
    if ($Date) {
        $BuildArgs += @("--date", $Date)
    }
    Invoke-Logged -Label "paper-build.py" -Command { & $Python @BuildArgs }

    Write-Log "=== Pipeline finished successfully ==="
    exit 0
}
catch {
    Write-Log "ERROR: $($_.Exception.Message)"
    exit 1
}
finally {
    Pop-Location
}
