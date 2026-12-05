# Runs one radar command from the scheduled task (default: the daily cycle of feed scan, queue
# refresh, Codex digest, podcast audio, build). Called by install_schedule.ps1. Logs to data\logs\.
param([string]$Command = "daily")
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$logDir = Join-Path $repo "data\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null

# "retry" (the late-morning task): run the daily cycle only if today has no finished digest yet,
# for example because the early run hit the Codex usage limit or hung.
if ($Command -eq "retry") {
    $Command = "daily"
    $log = Join-Path $logDir ("daily-{0:yyyy-MM-dd}.log" -f (Get-Date))
    $today = "{0:yyyy-MM-dd}" -f (Get-Date)
    $done = Get-ChildItem (Join-Path $repo "data\digests") -Directory -Filter "$today*" -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.FullName "codex_result.json") }
    if ($done) {
        Add-Content -Encoding utf8 $log ("{0:s} retry: today's digest exists ({1}); nothing to do." -f (Get-Date), $done[0].Name)
        exit 0
    }
    Add-Content -Encoding utf8 $log ("{0:s} retry: no finished digest today; running the daily cycle again." -f (Get-Date))
}
$log = Join-Path $logDir ("{0}-{1:yyyy-MM-dd}.log" -f $Command, (Get-Date))

if ($Command -eq "daily") {
    # Make sure Ollama is serving before the scan needs it.
    try { Invoke-RestMethod -Uri "http://localhost:11434/api/tags" -TimeoutSec 5 | Out-Null }
    catch { Start-Process -WindowStyle Hidden ollama "serve"; Start-Sleep -Seconds 8 }
}

# Unbuffered output: if the run hangs and the task's time limit kills it, the log still shows how far it got.
$env:PYTHONUNBUFFERED = "1"
& "$repo\.venv\Scripts\radar.exe" $Command *>> $log
exit $LASTEXITCODE
