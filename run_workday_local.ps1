# Fetches Workday jobs from THIS PC and adds the new ones to the Job Queue sheet.
#
# Why: Workday blocks GitHub's servers (HTTP 429), so the cloud run gets almost no
# Workday jobs. This PC's own internet connection isn't blocked. The sheet is the
# shared memory, so anything the cloud run and this script both find is added once.
#
# Run by the "JobQueue Workday (PC)" scheduled task (see README). Safe to run by hand.
# Needs SHEET_WEBHOOK_URL and SHEET_SECRET in .env next to this file.

$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = "utf-8"

$py  = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$log = Join-Path $PSScriptRoot ".feed_state\local_workday.log"
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null

"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -Encoding utf8 $log
& $py -u build_feed.py --sink sheet --sources workday --state-dir .feed_state 2>&1 |
    Out-File -Append -Encoding utf8 $log
$code = $LASTEXITCODE
"exit code: $code" | Out-File -Append -Encoding utf8 $log

# Keep the log from growing forever.
if ((Get-Item $log).Length -gt 2MB) {
    Get-Content $log -Tail 3000 | Set-Content $log -Encoding utf8
}
exit $code
