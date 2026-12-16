<#
.SYNOPSIS
Optional curation hook between paper-feeds.py and paper-build.py.

.DESCRIPTION
Contract:
  Input : $DataDir\candidates.json  (written by scripts/paper-feeds.py)
  Output: URLs appended to $DataDir\queue.txt, one URL per line.

Copy this file to curate.ps1, customize the selection logic (e.g. call Gemini,
Claude, OpenAI, Ollama, or a custom keyword filter), and set `curate_command`
in config.json:

  "curate_command": "powershell -ExecutionPolicy Bypass -File curate.ps1"

When `curate_command` is empty in config.json, paper-feeds.py appends feed URLs
directly to queue.txt and this hook is skipped.
#>
param(
    [string]$DataDir = $(if ($env:MORNING_PAPER_DATA_DIR) { $env:MORNING_PAPER_DATA_DIR } else { Join-Path $HOME "morning-paper-data" })
)

$CandidatesFile = Join-Path $DataDir "candidates.json"
$QueueFile = Join-Path $DataDir "queue.txt"

if (-not (Test-Path $CandidatesFile)) {
    Write-Error "Candidates file not found: $CandidatesFile"
    exit 1
}

$Data = Get-Content -Path $CandidatesFile -Raw -Encoding UTF8 | ConvertFrom-Json
$Candidates = @($Data.candidates)

if ($Candidates.Count -eq 0) {
    Write-Output "No candidates to curate."
    exit 0
}

# Example placeholder: take the newest 10 candidates.
# Replace this block with your LLM / scoring call.
$Selected = $Candidates | Select-Object -First 10

foreach ($Item in $Selected) {
    Add-Content -Path $QueueFile -Value $Item.url -Encoding UTF8
}

Write-Output "Curated $($Selected.Count) of $($Candidates.Count) candidate(s) into $QueueFile"
