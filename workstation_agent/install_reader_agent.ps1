<#
    J-ONE Reader Agent -- one-time workstation installer (Windows 10/11).

    By default this uses the zero-paid-SDK WinUSB + ISO 19794-2 biometric stack
    with Microsoft's signed inbox WinUSB driver (%SystemRoot%\INF\winusb.inf),
    requiring NO proprietary HID/DigitalPersona SDK license.

    It does NOT treat a running Python process or a detected USB device as a
    working fingerprint reader. It verifies driver mode, Python architecture,
    driver binding, device open, and capture-ready status before reporting
    success.

    If an authorized vendor SDK/RTE and legacy driver package are explicitly
    supplied (-SdkPackage / -DriverPackage or prerequisites\vendor-manifest.json),
    those are still validated via Authenticode and SHA-256 before use.
#>
[CmdletBinding()]
param(
    [string]$ProvisionPayload = "",
    [string]$Python = "",
    [string]$PythonPackage = "",
    [switch]$AllowPythonDownload,
    [string]$SdkPackage = "",
    [string]$DriverPackage = "",
    [string]$VendorManifest = "",
    [switch]$AcceptVendorLicense,
    [switch]$RepairDriver,
    [switch]$KeepWbfDriver,
    [switch]$NoElevate,
    [switch]$NoAutoStart
)

$ErrorActionPreference = "Stop"
$source = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Join-Path $env:LOCALAPPDATA "JONE\ReaderAgent"
$appDir = Join-Path $root "app"
$runtimeDir = Join-Path $root "runtime"
$taskName = "J-ONE Reader Agent"
$pythonEmbedUrl = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
$pythonEmbedSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"

function Write-Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Write-Ok($text)   { Write-Host "    $text" -ForegroundColor Green }
function Write-Warn($text) { Write-Host "    $text" -ForegroundColor Yellow }
function Write-Fail($text) { Write-Host "    $text" -ForegroundColor Red }
function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Get-PythonProbe([string]$exe) {
    if (-not $exe -or -not (Test-Path $exe -PathType Leaf)) { return $null }
    try {
        $json = & $exe -c "import sys,json,struct,platform; print(json.dumps({'executable':sys.executable,'version':'%d.%d.%d'%sys.version_info[:3],'major':sys.version_info[0],'minor':sys.version_info[1],'bits':struct.calcsize('P')*8,'machine':platform.machine()}))" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $json) { return $null }
        return ($json | ConvertFrom-Json)
    } catch { return $null }
}
function Resolve-PyLauncher([string]$version) {
    $py = Get-Command py -ErrorAction SilentlyContinue
    if (-not $py) { return $null }
    try {
        $exe = & py "-$version" -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe)) { return $exe.Trim() }
    } catch {}
    return $null
}
function Select-CompatiblePython {
    $desiredBits = if ([Environment]::Is64BitOperatingSystem) { 64 } else { 32 }
    $candidates = @()
    if ($Python) { $candidates += $Python }
    $candidates += (Join-Path $runtimeDir "python.exe")
    $candidates += (Resolve-PyLauncher "3.12")
    $candidates += (Resolve-PyLauncher "3.13")
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    foreach ($candidate in $candidates) {
        $probe = Get-PythonProbe $candidate
        if (-not $probe) { continue }
        if ($probe.major -ne 3 -or $probe.minor -lt 10 -or $probe.minor -gt 13) { continue }
        if ($probe.bits -ne $desiredBits) { continue }
        return $probe
    }
    return $null
}
function Enable-IsolatedAppPath([string]$dir) {
    Get-ChildItem -Path $dir -Filter "*._pth" -File -ErrorAction SilentlyContinue | ForEach-Object {
        $lines = Get-Content $_.FullName -ErrorAction SilentlyContinue
        if ($lines -notcontains "..\app") {
            Add-Content -Path $_.FullName -Value "..\app" -Encoding ASCII
        }
    }
}
function Install-IsolatedPython {
    $existing = Get-PythonProbe (Join-Path $runtimeDir "python.exe")
    if ($existing -and $existing.major -eq 3 -and $existing.minor -ge 10 -and $existing.minor -le 13) {
        Enable-IsolatedAppPath $runtimeDir
        Write-Ok "Reusing isolated Python $($existing.version) ($($existing.bits)-bit)"
        return $existing
    }
    $zip = $PythonPackage
    if (-not $zip) {
        $bundledZip = Join-Path $source "prerequisites\python-3.12.10-embed-amd64.zip"
        if (Test-Path $bundledZip -PathType Leaf) {
            $zip = $bundledZip
        }
    }
    if (-not $zip) {
        if (-not $AllowPythonDownload) {
            throw "No compatible isolated Python was found. Provide -PythonPackage <official python-3.12.10-embed-amd64.zip> or rerun with -AllowPythonDownload. The system Python is not modified."
        }
        Write-Step "Downloading official isolated Python 3.12.10 (python.org)"
        $zip = Join-Path $env:TEMP "jone-python-3.12.10-embed-amd64.zip"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $pythonEmbedUrl -OutFile $zip -UseBasicParsing
    }
    if (-not (Test-Path $zip -PathType Leaf)) { throw "Python package not found: $zip" }
    $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($hash -ne $pythonEmbedSha256) {
        throw "Python package SHA-256 mismatch. Expected $pythonEmbedSha256, got $hash. Refusing to install."
    }
    if (Test-Path $runtimeDir) { Remove-Item $runtimeDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $runtimeDir | Out-Null
    Expand-Archive -Path $zip -DestinationPath $runtimeDir -Force
    Enable-IsolatedAppPath $runtimeDir
    $probe = Get-PythonProbe (Join-Path $runtimeDir "python.exe")
    if (-not $probe) { throw "Isolated Python did not run after extraction." }
    Write-Ok "Isolated Python $($probe.version) ($($probe.bits)-bit) installed at $runtimeDir"
    return $probe
}
function Stop-PreviousAgent {
    Write-Step "Stopping previous J-ONE Reader Agent / legacy bridge for this user"
    try {
        Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like "*jone_reader_agent.py*" -or $_.CommandLine -like "*fingerprint_bridge_service.py*" } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    } catch {}
    try {
        $bridgeTask = Get-ScheduledTask -TaskName "J-ONE Fingerprint Bridge" -ErrorAction SilentlyContinue
        if ($bridgeTask) {
            Stop-ScheduledTask -TaskName "J-ONE Fingerprint Bridge" -ErrorAction SilentlyContinue
            Disable-ScheduledTask -TaskName "J-ONE Fingerprint Bridge" -ErrorAction SilentlyContinue | Out-Null
            Write-Warn "Legacy J-ONE Fingerprint Bridge scheduled task stopped/disabled so it cannot compete for the reader."
        }
    } catch {}
    Start-Sleep -Milliseconds 500
}
function Backup-ExistingInstall {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $backup = Join-Path $root "backup\pre-repair-$stamp"
    New-Item -ItemType Directory -Force -Path $backup | Out-Null
    if (Test-Path $appDir) {
        Copy-Item (Join-Path $appDir "*") $backup -Recurse -Force -ErrorAction SilentlyContinue
    }
    $previous = @{ backup_dir = $backup; timestamp = $stamp; app_dir = $appDir }
    try {
        $schemeKey = "HKCU:\Software\Classes\jone-reader\shell\open\command"
        if (Test-Path $schemeKey) { $previous.scheme_command = (Get-ItemProperty $schemeKey)."(default)" }
    } catch {}
    try {
        $runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
        if (Test-Path $runKey) { $previous.run_value = (Get-ItemProperty $runKey)."JONE-Reader-Agent" }
    } catch {}
    $previous | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $backup "previous_install.json") -Encoding UTF8
    Write-Ok "Previous agent files/settings backed up to $backup"
}
function Copy-AgentFiles {
    Write-Step "Installing agent files to $appDir"
    New-Item -ItemType Directory -Force -Path $appDir | Out-Null
    $files = @(
        "jone_reader_agent.py",
        "agent_core.py",
        "agent_store.py",
        "dp_sdk.py",
        "dp_winusb.py",
        "dp_wbf.py",
        "open_biometrics.py"
    )
    foreach ($file in $files) {
        $from = Join-Path $source $file
        if (-not (Test-Path $from -PathType Leaf)) { throw "Missing agent file: $file (run the installer from the workstation_agent folder)" }
        Copy-Item $from (Join-Path $appDir $file) -Force
    }
    Write-Ok "$($files.Count) agent files copied"
}
function Invoke-InboxWinUsbBind([string]$pythonExe, [string]$winusbScript, [bool]$isAdmin) {
    Write-Step "Binding Windows built-in signed WinUSB driver (inbox winusb.inf) to DigitalPersona 4500"
    if ($isAdmin) {
        & $pythonExe $winusbScript --bind-winusb
        if ($LASTEXITCODE -ne 0) {
            throw "WinUSB driver binding failed (exit code $LASTEXITCODE)."
        }
        Write-Ok "WinUSB driver bound and DeviceInterfaceGUIDs configured"
        return $true
    }
    if ($NoElevate) {
        Write-Warn "Administrator privileges are required to bind Windows' inbox WinUSB driver (-NoElevate was specified)."
        return $false
    }
    Write-Warn "Requesting one-time Administrator approval (UAC) only to bind Windows' built-in WinUSB driver..."
    $resultFile = Join-Path $root "winusb_bind_result.json"
    if (Test-Path $resultFile) { Remove-Item $resultFile -Force -ErrorAction SilentlyContinue }
    $proc = Start-Process -FilePath $pythonExe -ArgumentList ('"{0}" --bind-winusb --result-file "{1}"' -f $winusbScript, $resultFile) -Verb RunAs -Wait -PassThru
    $res = $null
    if (Test-Path $resultFile) {
        try { $res = (Get-Content $resultFile -Raw | ConvertFrom-Json) } catch {}
    }
    if ($proc.ExitCode -ne 0) {
        $reason = if ($res -and $res.error) { $res.error } else { "exit code $($proc.ExitCode)" }
        throw "Elevated WinUSB driver binding failed ($reason)."
    }
    Write-Ok "WinUSB driver bound and DeviceInterfaceGUIDs configured"
    return $true
}
function Read-VendorManifest {
    $path = $VendorManifest
    if (-not $path) { $path = Join-Path $source "prerequisites\vendor-manifest.json" }
    if (-not (Test-Path $path -PathType Leaf)) { return $null }
    try { return (Get-Content $path -Raw | ConvertFrom-Json) }
    catch { throw "Vendor manifest could not be parsed: $path" }
}
function Test-VendorHash([string]$path, $entry) {
    if (-not (Test-Path $path -PathType Leaf)) { throw "Vendor package not found: $path" }
    if ($entry -and $entry.sha256) {
        $hash = (Get-FileHash $path -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $entry.sha256.ToLowerInvariant()) {
            throw "Vendor package SHA-256 mismatch for $path. Refusing to install."
        }
        Write-Ok "Vendor package SHA-256 verified: $path"
    }
}
function Test-VendorSigner([string]$path) {
    $sig = Get-AuthenticodeSignature $path
    if ($sig.Status -ne "Valid") {
        throw "Vendor installer is not validly signed ($($sig.Status)): $path. Use an authorized HID/DigitalPersona package."
    }
    $subject = $sig.SignerCertificate.Subject
    if ($subject -notmatch "HID|DigitalPersona|Crossmatch|Cross Match") {
        throw "Vendor installer signer is not recognized as HID/DigitalPersona/Crossmatch: $subject"
    }
    Write-Ok "Vendor signer verified: $path ($subject)"
}
function Expand-VendorArchive([string]$package) {
    $dest = Join-Path $env:TEMP ("jone-vendor-" + [IO.Path]::GetFileNameWithoutExtension($package) + "-" + (Get-Date -Format "yyyyMMddHHmmss"))
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    Expand-Archive -Path $package -DestinationPath $dest -Force
    return $dest
}
function Resolve-VendorInstaller([string]$package, $entry) {
    $ext = [IO.Path]::GetExtension($package).ToLowerInvariant()
    $installer = $null
    $args = @()
    if ($entry -and $entry.arguments) {
        $args = @($entry.arguments | ForEach-Object { $_.Replace("{package}", $package) })
    }
    if ($ext -eq ".msi") {
        Test-VendorSigner $package
        return @{ installer = "msiexec.exe"; args = (@("/i", $package) + $args); verify = $null }
    }
    if ($ext -eq ".zip") {
        $dest = Expand-VendorArchive $package
        $candidate = $null
        if ($entry -and $entry.installer) {
            $named = Join-Path $dest $entry.installer
            if (Test-Path $named -PathType Leaf) { $candidate = $named }
        }
        if (-not $candidate) {
            $preferred = if ([Environment]::Is64BitOperatingSystem) { "setup_x64.msi" } else { "setup_x86.msi" }
            $candidate = Get-ChildItem -Path $dest -Recurse -File -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -ieq $preferred } | Select-Object -First 1 -ExpandProperty FullName
        }
        if (-not $candidate) {
            $candidate = Get-ChildItem -Path $dest -Recurse -File -Include "*.msi","*.exe" -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match "setup|install|dp4500|digitalpersona|hid" } |
                Select-Object -First 1 -ExpandProperty FullName
        }
        if (-not $candidate) { throw "Could not find a vendor installer inside $package. Set prerequisites\vendor-manifest.json installer explicitly." }
        Test-VendorSigner $candidate
        if ([IO.Path]::GetExtension($candidate).ToLowerInvariant() -eq ".msi") {
            return @{ installer = "msiexec.exe"; args = (@("/i", $candidate) + $args); verify = $null }
        }
        return @{ installer = $candidate; args = $args; verify = $null }
    }
    if ($entry -and $entry.installer) { $installer = $entry.installer } else { $installer = $package }
    if (-not (Test-Path $installer -PathType Leaf)) { throw "Vendor installer not found: $installer" }
    Test-VendorSigner $installer
    if ([IO.Path]::GetExtension($installer).ToLowerInvariant() -eq ".msi") {
        return @{ installer = "msiexec.exe"; args = (@("/i", $installer) + $args); verify = $null }
    }
    return @{ installer = $installer; args = $args; verify = $null }
}
function Install-VendorPackage([string]$kind, [string]$package, $entry) {
    if (-not $package) { return $false }
    if (-not (Test-IsAdmin)) {
        throw "Installing the $kind package requires administrator rights. Rerun this installer as administrator."
    }
    if (-not $AcceptVendorLicense) {
        throw "Installing the $kind package requires -AcceptVendorLicense after reviewing the vendor EULA."
    }
    Test-VendorHash $package $entry
    Write-Step "Installing authorized $kind package"
    $resolved = Resolve-VendorInstaller $package $entry
    $proc = Start-Process -FilePath $resolved.installer -ArgumentList $resolved.args -Wait -PassThru
    $success = @(0, 3010)
    if ($entry -and $entry.success_codes) { $success = @($entry.success_codes) }
    if ($success -notcontains $proc.ExitCode) {
        throw "$kind installer exited with code $($proc.ExitCode)."
    }
    if ($proc.ExitCode -eq 3010) { Write-Warn "$kind installer requests a reboot. Reboot before hardware verification." }
    Write-Ok "$kind package installed"
    return $true
}
function Get-AgentDiagnose([string]$pythonExe, [string]$entry) {
    try {
        $output = & $pythonExe $entry --diagnose 2>$null | Out-String
        if ($output) { return ($output | ConvertFrom-Json) }
    } catch {}
    return @{ reader_ready = $false; sdk_error = @{ code = "DIAGNOSE_FAILED"; message = "Agent diagnostics did not produce JSON." } }
}
function Register-AgentStartup([string]$pythonw, [string]$entry) {
    Write-Step "Registering jone-reader: URL scheme (current user)"
    $scheme = "HKCU:\Software\Classes\jone-reader"
    New-Item -Path $scheme -Force | Out-Null
    Set-ItemProperty -Path $scheme -Name "(Default)" -Value "URL:J-ONE Reader Agent"
    Set-ItemProperty -Path $scheme -Name "URL Protocol" -Value ""
    New-Item -Path "$scheme\shell\open\command" -Force | Out-Null
    $command = '"{0}" "{1}" --uri "%1"' -f $pythonw, $entry
    Set-ItemProperty -Path "$scheme\shell\open\command" -Name "(Default)" -Value $command
    Write-Ok "jone-reader: registered"

    if ($NoAutoStart) { return }
    Write-Step "Registering automatic startup"
    $runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    if (-not (Test-Path $runKey)) { New-Item -Path $runKey -Force | Out-Null }
    Set-ItemProperty -Path $runKey -Name "JONE-Reader-Agent" -Value ('"{0}" "{1}" --run' -f $pythonw, $entry)
    try {
        $action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"{0}" --run' -f $entry) -WorkingDirectory $appDir
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType InteractiveToken -RunLevel LeastPrivilege
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -ExecutionTimeLimit (New-TimeSpan -Hours 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
        Write-Ok "Scheduled task '$taskName' registered (logon + restart on failure)"
    } catch {
        Write-Warn "Scheduled task registration failed ($($_.Exception.Message)); the HKCU Run entry remains as fallback."
    }
    $startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    try {
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut((Join-Path $startMenu "J-ONE Fingerprint Reader.lnk"))
        $link.TargetPath = $pythonw
        $link.Arguments = '"{0}" --run' -f $entry
        $link.WorkingDirectory = $appDir
        $link.Description = "Starts the J-ONE fingerprint reader agent"
        $link.Save()
    } catch {}
}
function Start-AgentAndVerify([string]$pythonw, [string]$entry, [string]$pythonExe) {
    Write-Step "Starting the background reader agent"
    try {
        Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    } catch {}
    $running = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*jone_reader_agent.py*" }
    if (-not $running) {
        Start-Process -FilePath $pythonw -ArgumentList ('"{0}" --run' -f $entry) -WorkingDirectory $appDir -WindowStyle Hidden
    }
    $statusFile = Join-Path $root "agent_status.json"
    $alive = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $statusFile) {
            try {
                $status = Get-Content $statusFile -Raw | ConvertFrom-Json
                $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$status.timestamp
                if ($age -lt 10 -and (Get-Process -Id $status.pid -ErrorAction SilentlyContinue)) {
                    $alive = $true
                    break
                }
            } catch {}
        }
    }
    if ($alive) { Write-Ok "Agent process is alive and writing local status" }
    else { Write-Fail "Agent process did not confirm liveness within 15 seconds" }
    return $alive
}

Write-Step "J-ONE Reader Agent installer"
$isAdmin = Test-IsAdmin
Write-Ok "Windows $([Environment]::OSVersion.VersionString); administrator=$isAdmin"
Stop-PreviousAgent

$probe = Select-CompatiblePython
if (-not $probe) {
    Write-Warn "No compatible Python 3.10-3.13 with matching architecture was selected."
    $probe = Install-IsolatedPython
}
$pythonExe = $probe.executable
$pythonw = Join-Path (Split-Path -Parent $pythonExe) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $pythonExe }
Write-Ok "Selected Python $($probe.version) $($probe.bits)-bit at $pythonExe"

Backup-ExistingInstall
Copy-AgentFiles
$entry = Join-Path $appDir "jone_reader_agent.py"
$manifest = Read-VendorManifest
$sdkEntry = if ($manifest) { $manifest.sdk } else { $null }
$driverEntry = if ($manifest) { $manifest.driver } else { $null }
if (-not $SdkPackage -and $sdkEntry -and $sdkEntry.file) {
    $SdkPackage = Join-Path (Split-Path -Parent $VendorManifest) $sdkEntry.file
    if (-not (Test-Path $SdkPackage)) { $SdkPackage = Join-Path $source ("prerequisites\" + $sdkEntry.file) }
}
if (-not $DriverPackage -and $driverEntry -and $driverEntry.file) {
    $DriverPackage = Join-Path (Split-Path -Parent $VendorManifest) $driverEntry.file
    if (-not (Test-Path $DriverPackage)) { $DriverPackage = Join-Path $source ("prerequisites\" + $driverEntry.file) }
}

Write-Step "Checking biometric engine, driver mode, and reader readiness"
$diag = Get-AgentDiagnose $pythonExe $entry
$sdkAvailable = $false
if ($diag.sdk) { $sdkAvailable = [bool]$diag.sdk.sdk_available }
$readerReady = [bool]$diag.reader_ready
if ($diag.sdk_error) { Write-Warn "Diagnostics: $($diag.sdk_error.code) - $($diag.sdk_error.message)" }
if ($diag.sdk) {
    Write-Ok "Engine=$($diag.sdk.sdk_version); available=$($diag.sdk.sdk_available); Python arch=$($diag.sdk.python_arch)"
    Write-Ok "USB present=$($diag.sdk.usb_present); driver mode=$($diag.sdk.driver_mode); reader open=$($diag.sdk.reader_open); reader ready=$($diag.sdk.reader_ready)"
}
if (-not $sdkAvailable -and $SdkPackage) {
    Install-VendorPackage "DigitalPersona U.are.U SDK/RTE" $SdkPackage $sdkEntry | Out-Null
    $diag = Get-AgentDiagnose $pythonExe $entry
    $sdkAvailable = if ($diag.sdk) { [bool]$diag.sdk.sdk_available } else { $false }
    $readerReady = [bool]$diag.reader_ready
}
if (-not $readerReady -and $diag.sdk -and $diag.sdk.usb_present) {
    if ($RepairDriver -and $DriverPackage) {
        Install-VendorPackage "DigitalPersona 4500 legacy (non-WBF) driver" $DriverPackage $driverEntry | Out-Null
        Write-Warn "If the reader was not re-enumerated automatically, unplug and replug it, then rerun diagnostics."
        $diag = Get-AgentDiagnose $pythonExe $entry
        $readerReady = [bool]$diag.reader_ready
    } elseif (-not $KeepWbfDriver -and ($diag.sdk.driver_mode -in @("WBF", "UNKNOWN", "WINUSB") -or ($diag.sdk.driver_mode -eq "LEGACY_SDK" -and -not $diag.sdk.reader_open -and -not $SdkPackage))) {
        $winusbScript = Join-Path $appDir "dp_winusb.py"
        try {
            if (Invoke-InboxWinUsbBind $pythonExe $winusbScript $isAdmin) {
                Start-Sleep -Milliseconds 1500
                $diag = Get-AgentDiagnose $pythonExe $entry
                $sdkAvailable = if ($diag.sdk) { [bool]$diag.sdk.sdk_available } else { $sdkAvailable }
                $readerReady = [bool]$diag.reader_ready
                if ($diag.sdk) {
                    Write-Ok "Post-bind check: driver mode=$($diag.sdk.driver_mode); reader open=$($diag.sdk.reader_open); reader ready=$($diag.sdk.reader_ready)"
                }
            }
        } catch {
            Write-Fail "WinUSB driver setup failed: $($_.Exception.Message)"
        }
    } elseif ($diag.sdk.driver_mode -eq "WBF") {
        Write-Warn "The reader is using a WBF/Windows Hello driver. Run without -KeepWbfDriver (or provide -RepairDriver -DriverPackage <authorized legacy driver>)."
    }
}
if (-not $sdkAvailable) {
    Write-Fail "BIOMETRIC ENGINE UNAVAILABLE. Verify all agent files or supply an authorized DigitalPersona U.are.U SDK package (-SdkPackage)."
}
if (-not $readerReady) {
    Write-Fail "Reader is NOT capture-ready. Do not treat the agent process or USB detection as a working scanner."
    if ($diag.sdk -and $diag.sdk.detail) { Write-Warn $diag.sdk.detail }
}

Register-AgentStartup $pythonw $entry
if ($ProvisionPayload) {
    Write-Step "Applying the one-click setup code"
    & $pythonExe $entry --provision $ProvisionPayload
}
$agentAlive = $false
if (-not $NoAutoStart) {
    $agentAlive = Start-AgentAndVerify $pythonw $entry $pythonExe
} else {
    Write-Warn "Auto-start disabled; agent was not started."
}

Write-Host ""
if ($readerReady -and $agentAlive) {
    Write-Ok "INSTALL COMPLETE: agent running and DigitalPersona 4500 capture-ready."
    Write-Host "NEXT: Open J-ONE > Workforce > Fingerprint reader and provision this computer once if not already provisioned."
    exit 0
}
Write-Fail "INSTALL INCOMPLETE: agentInstalled=$agentAlive readerReady=$readerReady"
Write-Host "Resolve the SDK/driver prerequisite above, then rerun this installer. No fingerprint readiness is claimed."
exit 3
