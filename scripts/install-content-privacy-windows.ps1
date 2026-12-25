param([string]$Root = 'D:\OpenChroniclePrivacy')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$expected = '9c262cbe68a0c8a50590a648ef8341a2b7d3be1fa11dfb79893fe0b03ce57b5c'
if ((Get-FileHash "$Root\original\model.safetensors" -Algorithm SHA256).Hash.ToLower() -ne $expected) {
    throw 'Privacy model checksum mismatch'
}
if (!(Test-Path "$Root\remote-token") -or !(Test-Path "$Root\remote-admin-token") -or !(Test-Path "$Root\venv-gpu\Scripts\python.exe") -or !(Test-Path "$Root\content-privacy-supervisor.py")) {
    throw 'Prepare separate inspection/admin tokens, supervisor and isolated CUDA runtime first'
}
if ((Get-Content "$Root\remote-token" -Raw).Trim() -eq (Get-Content "$Root\remote-admin-token" -Raw).Trim()) {
    throw 'Management credentials must differ from inspection credentials'
}
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$principal = $identity.Name
$sid = '*' + $identity.User.Value
& icacls.exe $Root /inheritance:r /grant:r "${sid}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) {throw 'Private directory ACL failed'}
foreach ($tokenFile in @('remote-token', 'remote-admin-token')) {
    & icacls.exe "$Root\$tokenFile" /inheritance:r /grant:r "${sid}:F" '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null
    if ($LASTEXITCODE -ne 0) {throw 'Private token ACL failed'}
}
$escaped = $Root.Replace("'", "''")
$runner = @'
$ErrorActionPreference = 'Continue'
$root = '__ROOT__'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:TIKTOKEN_CACHE_DIR = "$root\tokenizer-cache"
$env:OPF_MOE_TRITON = '0'
Set-Location $root
while ($true) {
    & "$root\venv-gpu\Scripts\python.exe" "$root\content-privacy-supervisor.py" --root $root 1>$null 2>$null
    @{event='supervisor_exited';exitCode=$LASTEXITCODE;time=(Get-Date).ToUniversalTime().ToString('o')} | ConvertTo-Json -Compress | Set-Content -Encoding ascii "$root\service-state.json"
    Start-Sleep -Seconds 30
}
'@
$runner.Replace('__ROOT__', $escaped) | Set-Content -Encoding UTF8 "$Root\run-service.ps1"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$Root\run-service.ps1`"" -WorkingDirectory $Root
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'OpenChroniclePrivacy' -Action $action -Principal $taskPrincipal -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $settings -Description 'Private offline Privacy Filter supervisor and inference; Tailscale HTTPS frontend.' -Force | Out-Null
Start-ScheduledTask -TaskName 'OpenChroniclePrivacy'
Get-ScheduledTask -TaskName 'OpenChroniclePrivacy' | Select-Object TaskName,State
