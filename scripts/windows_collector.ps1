param([switch]$Install)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$secretPath = Join-Path $env:LOCALAPPDATA 'MarketSignal\db.dpapi'
$taskName = 'MarketSignal-LocalCollector'
if ($Install) {
    $null = New-Item -ItemType Directory -Path (Split-Path $secretPath) -Force
    $secret = Read-Host 'Local MySQL password' -AsSecureString
    $secret | ConvertFrom-SecureString | Set-Content -LiteralPath $secretPath
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute "$PSHOME\powershell.exe" -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"')
    $onLogon = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $null = Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $onLogon -Principal $principal -Settings $settings -Force
}
if (Get-NetTCPConnection -ErrorAction SilentlyContinue -State Listen -LocalPort 8767) { return }
$env:MARKET_SIGNAL_DB_PASSWORD = [System.Net.NetworkCredential]::new('',(Get-Content -LiteralPath $secretPath | ConvertTo-SecureString)).Password
$python = 'D:\miniforge3\envs\quant\python.exe'
if (!(Test-Path -LiteralPath $python)) { $python = Join-Path $root '.venv\Scripts\python.exe' }
$server = Start-Process -FilePath $python -ArgumentList '-m','market_signal','serve','--port','8767' -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $root 'work\product-web-out.log') -RedirectStandardError (Join-Path $root 'work\product-web-err.log') -PassThru
for ($attempt = 0; $attempt -lt 30 -and !$server.HasExited; $attempt++) {
    $listener = Get-NetTCPConnection -ErrorAction SilentlyContinue -State Listen -LocalAddress 127.0.0.1 -LocalPort 8767
    if ($listener.OwningProcess -eq $server.Id) {
        [IO.File]::WriteAllText((Join-Path $root 'work\market-signal-server.pid'), [string]$server.Id)
        return
    }
    Start-Sleep -Seconds 1
}
throw 'The local research service did not acquire its expected port.'
