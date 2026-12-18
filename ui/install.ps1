# Gate Recognition - install / update the camocr-ui service. Run as Administrator.
$ErrorActionPreference = "Stop"
$UI = $PSScriptRoot; $ROOT = Split-Path $UI -Parent; $PY = Join-Path $ROOT "venv\Scripts\python.exe"
$NSSM = (Get-Command nssm -ErrorAction SilentlyContinue).Source; if (-not $NSSM) { $NSSM = "C:\Program Files\WinGet\Links\nssm.exe" }
if (-not (Test-Path "$UI\.env")) {
  $sec = -join ((1..48) | ForEach-Object { "{0:x}" -f (Get-Random -Maximum 16) })
  (Get-Content "$UI\.env.example" -Raw) -replace "UI_SESSION_SECRET=", "UI_SESSION_SECRET=$sec" | Set-Content "$UI\.env" -Encoding UTF8
  Write-Output "Created .env"
}
$svc = Get-Service camocr-ui -ErrorAction SilentlyContinue
if (-not $svc) { & $NSSM install camocr-ui $PY "$UI\app.py" | Out-Null }
& $NSSM set camocr-ui Application $PY | Out-Null
& $NSSM set camocr-ui AppParameters "$UI\app.py" | Out-Null
& $NSSM set camocr-ui AppDirectory $UI | Out-Null
& $NSSM set camocr-ui DisplayName "camocr Gate Recognition UI (8090)" | Out-Null
& $NSSM set camocr-ui Start SERVICE_AUTO_START | Out-Null
& $NSSM set camocr-ui AppPriority BELOW_NORMAL_PRIORITY_CLASS | Out-Null
& $NSSM set camocr-ui AppStdout "$UI\service.log" | Out-Null
& $NSSM set camocr-ui AppStderr "$UI\service.log" | Out-Null
& $NSSM set camocr-ui AppRotateFiles 1 | Out-Null
& $NSSM set camocr-ui AppRotateBytes 5000000 | Out-Null
& $NSSM set camocr-ui AppExit Default Restart | Out-Null
if (-not (Get-NetFirewallRule -Name camocr-ui-8090 -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name camocr-ui-8090 -DisplayName "camocr-ui-8090 (Gate Recognition, company networks only)" -Direction Inbound -Protocol TCP -LocalPort 8090 -RemoteAddress LocalSubnet -Action Allow -Profile Any | Out-Null
  Write-Output "Firewall rule added"
}
& $NSSM restart camocr-ui | Out-Null
Start-Sleep 3
& $NSSM status camocr-ui
