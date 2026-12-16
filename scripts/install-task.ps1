<#
.SYNOPSIS
Register or remove the daily Windows Task Scheduler job for KOReader Morning Paper.

.EXAMPLE
.\scripts\install-task.ps1 -Time "06:00"

.EXAMPLE
.\scripts\install-task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$TaskName = "KOReaderMorningPaper",
    [string]$Time = "06:00",
    [string]$Config = "",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    $Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($Existing) {
        try {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        } catch {
            & schtasks.exe /Delete /TN $TaskName /F | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to remove scheduled task '$TaskName'. Try running PowerShell as Administrator."
            }
        }
        Write-Output "Removed scheduled task '$TaskName'."
    } else {
        Write-Output "Scheduled task '$TaskName' does not exist."
    }
    exit 0
}

$Runner = (Resolve-Path (Join-Path $PSScriptRoot "run-morning-paper.ps1")).Path
$ArgList = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Runner`""
if ($Config) {
    $ResolvedCfg = (Resolve-Path $Config).Path
    $ArgList += " -Config `"$ResolvedCfg`""
}

$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ArgList -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
$Trigger = New-ScheduledTaskTrigger -Daily -At $Time
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

try {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Description "Builds the daily KOReader Morning Paper EPUB and publishes it to Calibre / OPDS." `
        -Force `
        -ErrorAction Stop | Out-Null
}
catch {
    Write-Output "Register-ScheduledTask denied (non-admin shell); trying current-user schtasks.exe..."
    $Cmd = "powershell.exe $ArgList"
    & schtasks.exe /Create /TN $TaskName /SC DAILY /ST $Time /TR $Cmd /F
    if ($LASTEXITCODE -ne 0) {
        throw "Could not register scheduled task '$TaskName'. Re-run this script in PowerShell as Administrator."
    }
}

Write-Output "Registered scheduled task '$TaskName' to run daily at $Time."
Write-Output "Test it anytime with: Start-ScheduledTask -TaskName $TaskName"
