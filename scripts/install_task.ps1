<#
.SYNOPSIS
    Register or remove the Autoposter Windows Scheduled Task (runs at user log-on).
.DESCRIPTION
    Runs as the current interactive user (NOT SYSTEM) so Windows Credential Manager
    and toast notifications work properly. Restarts on failure, prevents duplicates.
    Optional -WakeAt "HH:mm" adds a daily WakeToRun trigger.
#>
param(
    [switch]$Uninstall,
    [string]$WakeAt = "",
    [string]$TaskName = "DAVIN_Autoposter"
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$TaskName'."
    exit 0
}

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$RunBat = Join-Path $RepoRoot "run.bat"
if (-not (Test-Path $RunBat)) {
    throw "run.bat not found at $RunBat"
}

$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$RunBat`" serve" -WorkingDirectory "$RepoRoot"
$Triggers = @(
    New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
)

if ($WakeAt -ne "") {
    if ($WakeAt -notmatch '^\d{2}:\d{2}$') {
        throw "WakeAt must be HH:mm (24-hour format), e.g. 08:30"
    }
    $Triggers += New-ScheduledTaskTrigger -Daily -At $WakeAt
}

$Settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 2) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

if ($WakeAt -ne "") {
    $Settings.WakeToRun = $true
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Triggers `
    -Settings $Settings `
    -Description "Autoposter local video queue dashboard and worker" `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' for user $env:USERNAME."
if ($WakeAt -ne "") {
    Write-Host "NOTE: For -WakeAt ($WakeAt) to wake a sleeping PC, enable 'Allow wake timers' in Windows Power Plan -> Sleep settings."
}
Write-Host "NOTE: Lid-close sleep or full shutdown cannot be prevented by SetThreadExecutionState."
