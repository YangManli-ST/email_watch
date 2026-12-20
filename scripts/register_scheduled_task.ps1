param(
    [string]$TaskName = "MailwatchDaily",
    [string]$Python = "",
    [string]$ProjectDir = (Split-Path -Parent $PSScriptRoot),
    [string]$At = "01:00",
    [switch]$WhatIfOnly
)

$ErrorActionPreference = "Stop"

if (-not $Python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) {
        throw "python not found in PATH; pass -Python <path-to-python.exe>"
    }
    $Python = $cmd.Source
}

$configPath = Join-Path $ProjectDir "config\config.yaml"
if (-not (Test-Path $configPath)) {
    throw "config\config.yaml not found under $ProjectDir"
}

$action = New-ScheduledTaskAction -Execute $Python -Argument "-m mailwatch run" -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

if ($WhatIfOnly) {
    Write-Output "TaskName: $TaskName"
    Write-Output "Execute: $Python -m mailwatch run"
    Write-Output "WorkingDirectory: $ProjectDir"
    Write-Output "Daily at: $At"
    return
}

try {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Description "Mailwatch daily IMAP fetch and report" `
        -Force -ErrorAction Stop | Out-Null
} catch {
    Write-Error "Registered scheduled task failed: $($_.Exception.Message)。请用管理员权限的 PowerShell 执行本脚本。"
    exit 1
}

Write-Output "Registered scheduled task '$TaskName' daily at $At."
Write-Output "Check with: Get-ScheduledTask -TaskName $TaskName"
