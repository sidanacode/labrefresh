# labrefresh setup for Windows. Virtualenv, Chromium, and a scheduled task
# that refreshes the lab before it expires.
param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
$TaskName = "labrefresh"
$Hours = 3
if ($env:REFRESH_HOURS) { $Hours = [int]$env:REFRESH_HOURS }

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the labrefresh schedule. The folder and your sign-in are still here."
    exit 0
}

$launcher = $null
foreach ($name in @("py", "python")) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { $launcher = $cmd.Source; break }
}
if (-not $launcher) {
    throw "Python 3.9+ is not on PATH. Install it from python.org and check 'Add python.exe to PATH'."
}

& $launcher -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt
& .\.venv\Scripts\python.exe -m playwright install chromium

if (-not (Test-Path config.json)) {
    Copy-Item config.example.json config.json
    Write-Host ""
    Write-Host "Created config.json."
    Write-Host "Sign in once: .\labrefresh.cmd --login"
    Write-Host "An enrolled course with a lab is chosen automatically."
    Write-Host ""
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root "debug") | Out-Null

$taskCmd = Join-Path $Root "labrefresh-task.cmd"
$action = New-ScheduledTaskAction -Execute $taskCmd -Argument "$Hours" -WorkingDirectory $Root
$start = (Get-Date).AddMinutes(1)
$trigger = New-ScheduledTaskTrigger -Once -At $start `
    -RepetitionInterval (New-TimeSpan -Hours $Hours) `
    -RepetitionDuration (New-TimeSpan -Days 9999)
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Refresh the Databricks lab key before it expires" -Force | Out-Null

Write-Host "labrefresh is installed."
Write-Host "Schedule: every ${Hours}h (change with `$env:REFRESH_HOURS=2; .\setup.ps1)"
Write-Host "Log: $Root\debug\refresh.log"
Write-Host "Sign in, if you have not yet: .\labrefresh.cmd --login"
Write-Host "Refresh by hand: .\labrefresh.cmd"
Write-Host "Remove the schedule: .\setup.ps1 -Uninstall"
