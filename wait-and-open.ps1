# Waits for the dashboard to actually start listening, then opens the browser.
# Started by start-dashboard.bat. Polling beats a fixed sleep: a cold start can
# take 15s+, and opening the browser too early shows ERR_CONNECTION_REFUSED with
# nothing on screen to explain it.
$port = 8502
for ($i = 0; $i -lt 60; $i++) {
    try {
        $c = New-Object Net.Sockets.TcpClient
        $c.Connect('127.0.0.1', $port)
        $c.Close()
        Start-Process "http://localhost:$port"
        exit 0
    } catch {
        Start-Sleep -Seconds 1
    }
}
Write-Host "Dashboard did not start within 60s - check the Job Tracker window for errors."
Start-Sleep -Seconds 5
