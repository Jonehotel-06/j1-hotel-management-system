<#
    Removes the J-ONE Reader Agent from this Windows user account.
    Keeps vendor SDK/RTE and driver packages intact. Keeps the local key unless
    -Purge is supplied. Never deletes hotel records.
#>
param([switch]$Purge)
$ErrorActionPreference = "SilentlyContinue"
$taskName = "J-ONE Reader Agent"
$root = Join-Path $env:LOCALAPPDATA "JONE\ReaderAgent"

Write-Host "Stopping the J-ONE Reader Agent..."
Stop-ScheduledTask -TaskName $taskName
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "JONE-Reader-Agent"
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*jone_reader_agent.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Remove-Item -Path "HKCU:\Software\Classes\jone-reader" -Recurse -Force
Remove-Item (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\J-ONE Fingerprint Reader.lnk") -Force
Remove-Item (Join-Path $root "app") -Recurse -Force
Remove-Item (Join-Path $root "runtime") -Recurse -Force
Remove-Item (Join-Path $root "agent_status.json") -Force
Remove-Item (Join-Path $root "logs") -Recurse -Force
Remove-Item (Join-Path $root "spool") -Recurse -Force
if ($Purge) {
    Remove-Item (Join-Path $root "config.json") -Force
    Remove-Item (Join-Path $root "gallery.bin") -Force
    Remove-Item (Join-Path $root "machine_key.bin") -Force
    Write-Host "Agent removed and the local key/gallery deleted. Revoke the agent in J-ONE if this PC leaves service."
} else {
    Write-Host "Agent removed. The local key/gallery were kept so reinstalling needs no new setup code."
}
Write-Host "Vendor SDK/RTE and drivers were left unchanged."
