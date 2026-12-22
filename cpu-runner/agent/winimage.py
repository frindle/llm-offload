"""Windows guest for the CI VMs (agent/ci.py): the pinned inputs of the base image and the files the build and every job VM
run inside Windows. Pure data and string builders; nothing here touches the host.

Image build: Windows Server 2025 Evaluation (Desktop Experience) is installed unattended from Microsoft's eval ISO, with
an autounattend.xml (plus provision.ps1 and logon.ps1) on a second CD labelled CIBUILD. First logon of the local `runner`
user runs provision.ps1, which installs the pinned tools, switches off what a throwaway CI guest does not need, sets up
autologon and a logon task, prints BUILD_MARKER on COM1 and powers off.
Job VM: autologon -> the logon task (in the desktop session, not a service) reads `jit` from the seed CD (label cidata),
runs `run.cmd --jitconfig`, then powers off. Progress goes to COM1 (the host's serial log); the jit never does."""

BUILD_MARKER = "CI-BUILD-OK"
BUILD_LABEL = "CIBUILD"
USER = "runner"

# Microsoft's evaluation ISO (Windows Server 2025, en-US, 180 days). The fwlink redirects to this file; Microsoft does not
# publish a hash for it, so the agent records the sha256 of the first download in its state dir and checks every reuse
# against that (WIN_ISO_SHA256 below pins it once someone has verified it by hand).
WIN_ISO_URL = "https://go.microsoft.com/fwlink/?linkid=2293312"
WIN_ISO_NAME = "26100.1742.240906-0331.ge_release_svc_refresh_SERVER_EVAL_x64FRE_en-us.iso"
WIN_ISO_SIZE = 6014152704
WIN_ISO_SHA256 = ""
WIN_IMAGE_NAME = "Windows Server 2025 SERVERSTANDARD"        # the Standard edition WITH Desktop Experience (the GUI steps need it); UNVERIFIED name: confirm against the ISO's install.wim on the first build

# (url, algorithm, hash, size). Bump together with the version in the file name.
PINS = {
    "pwsh": ("https://github.com/PowerShell/PowerShell/releases/download/v7.6.11/PowerShell-7.6.11-win-x64.msi",
             "SHA256", "630c66f5d33cc658b30a3d1df597da9a02324a8704f4a912d20a99a09ab9db87", 118083584),
    "dotnet": ("https://builds.dotnet.microsoft.com/dotnet/Sdk/8.0.428/dotnet-sdk-8.0.428-win-x64.exe", "SHA512",
               "467d78366e61261813e1842da88bcee4fde520b851e290abda1dd2adb9b18f619a32f9bacbd129b79cd80444c13500cdcd57109f33cb35873cfa6a9dc7bdfb33",
               223456224),
    "git": ("https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe", "SHA256",
            "4666c08263a3d9e2b2631cc27a4b4b4fac67ce9815470b8fe10219dc09bd8b1f", 75244576),
    "ffmpeg": ("https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip", "SHA256",
               "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd", 119467219),
}
FFMPEG_DIR = "ffmpeg-9.1-essentials_build"
# the Actions runner: same version as the Linux image; the sha256 is from that release's notes (BEGIN SHA win-x64)
RUNNER_SHA256_WIN = "a1f17aa987fc8158bc7521d284912267a0d01b7c2c4684b33c86783b5e8221cc"
RUNNER_URL = "https://github.com/actions/runner/releases/download/v%(v)s/actions-runner-win-x64-%(v)s.zip"

_COM = r'''try { $script:com = New-Object System.IO.Ports.SerialPort 'COM1',115200; $script:com.Open() } catch { $script:com = $null }
function Log($m) { if ($script:com) { try { $script:com.WriteLine("CI-WIN: $m") } catch {} } }
'''

PROVISION_PS1 = _COM + r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
function Get-Pinned($name, $url, $algo, $want) {
    $out = Join-Path $env:TEMP $name
    Log "download $name"
    Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing
    if ((Get-FileHash $out -Algorithm $algo).Hash -ne $want.ToUpper()) { throw "hash mismatch: $name" }
    Log "verified $name"
    return $out
}
function Run($file, $argv) {
    $p = Start-Process -FilePath $file -ArgumentList $argv -Wait -PassThru
    if ($p.ExitCode -notin 0, 3010) { throw "$file exited $($p.ExitCode)" }
}
function Policy($path, $name, $value) {
    # New-Item -Force on an existing key deletes and recreates it (wiping its values; failed the 12-21 build)
    if (-not (Test-Path $path)) { New-Item -Path $path -Force | Out-Null }
    Set-ItemProperty -Path $path -Name $name -Value $value -Type DWord
}
try {
    Log 'provision start'
    # an isolated throwaway CI guest: no updates, no sleep, no lock screen, no real-time scanning, no Server Manager window
    Policy 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' NoAutoUpdate 1
    foreach ($s in 'wuauserv', 'UsoSvc') { try { Stop-Service $s -Force; Set-Service $s -StartupType Disabled } catch {} }
    powercfg /h off | Out-Null
    foreach ($k in 'standby-timeout-ac', 'monitor-timeout-ac', 'hibernate-timeout-ac', 'disk-timeout-ac') { powercfg /change $k 0 | Out-Null }
    Policy 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' NoLockScreen 1
    Policy 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' InactivityTimeoutSecs 0
    Policy 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Reliability' ShutdownReasonOn 0
    Policy 'HKLM:\SOFTWARE\Microsoft\ServerManager' DoNotOpenServerManagerAtLogon 1
    Policy 'HKLM:\SOFTWARE\Policies\Microsoft\Windows Defender' DisableAntiSpyware 1
    Policy 'HKLM:\SOFTWARE\Policies\Microsoft\Windows Defender\Real-Time Protection' DisableRealtimeMonitoring 1
    try { Set-MpPreference -DisableRealtimeMonitoring $true } catch { Log "defender: $($_.Exception.Message)" }
    Log 'switches done'

    $f = Get-Pinned 'pwsh.msi' '@@PWSH_URL@@' '@@PWSH_ALGO@@' '@@PWSH_HASH@@'
    Run 'msiexec.exe' "/i `"$f`" /qn /norestart ADD_PATH=1"
    Log 'installed pwsh'
    $f = Get-Pinned 'dotnet.exe' '@@DOTNET_URL@@' '@@DOTNET_ALGO@@' '@@DOTNET_HASH@@'
    Run $f '/install /quiet /norestart'
    Log 'installed dotnet sdk'
    $f = Get-Pinned 'git.exe' '@@GIT_URL@@' '@@GIT_ALGO@@' '@@GIT_HASH@@'
    Run $f '/VERYSILENT /NORESTART /SUPPRESSMSGBOXES /SP-'
    Log 'installed git'
    $f = Get-Pinned 'ffmpeg.zip' '@@FFMPEG_URL@@' '@@FFMPEG_ALGO@@' '@@FFMPEG_HASH@@'
    Expand-Archive -Path $f -DestinationPath 'C:\' -Force
    Log 'installed ffmpeg'
    $f = Get-Pinned 'runner.zip' '@@RUNNER_URL@@' 'SHA256' '@@RUNNER_SHA@@'
    New-Item -ItemType Directory -Path 'C:\actions-runner' -Force | Out-Null
    Expand-Archive -Path $f -DestinationPath 'C:\actions-runner' -Force
    Log 'installed runner'

    $mp = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    [Environment]::SetEnvironmentVariable('Path', "$mp;C:\@@FFMPEG_DIR@@\bin", 'Machine')
    [Environment]::SetEnvironmentVariable('DOTNET_CLI_TELEMETRY_OPTOUT', '1', 'Machine')
    [Environment]::SetEnvironmentVariable('DOTNET_NOLOGO', '1', 'Machine')

    # the job hook (refuses forks, pull_request_target, workflow_run and a repo other than the one this VM booted for)
    New-Item -ItemType Directory -Path 'C:\ci' -Force | Out-Null
    Copy-Item "$PSScriptRoot\logon.ps1" 'C:\ci\logon.ps1'
    Copy-Item "$PSScriptRoot\job-started.ps1" 'C:\ci\job-started.ps1'
    Set-Content -Path 'C:\actions-runner\.env' -Value 'ACTIONS_RUNNER_HOOK_JOB_STARTED=C:\ci\job-started.ps1'

    # autologon of the local runner user, and the logon task that runs in that desktop session (NOT a service)
    $wl = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    Set-ItemProperty $wl AutoAdminLogon '1'
    Set-ItemProperty $wl DefaultUserName '@@USER@@'
    Set-ItemProperty $wl DefaultPassword '@@PASS@@'
    Remove-ItemProperty $wl AutoLogonCount -ErrorAction SilentlyContinue
    $act = New-ScheduledTaskAction -Execute 'C:\Program Files\PowerShell\7\pwsh.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File C:\ci\logon.ps1'
    $trg = New-ScheduledTaskTrigger -AtLogOn -User '@@USER@@'
    $pri = New-ScheduledTaskPrincipal -UserId '@@USER@@' -LogonType Interactive -RunLevel Highest
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName 'ci-job' -Action $act -Trigger $trg -Principal $pri -Settings $set | Out-Null
    Log 'logon task registered'
    Log '@@MARKER@@'
} catch {
    Log "FAILED: $($_.Exception.Message)"
}
Start-Sleep -Seconds 2
Stop-Computer -Force
'''

LOGON_PS1 = _COM + r'''
$ErrorActionPreference = 'Continue'
Log 'CI-LOGON'
$seed = $null
for ($i = 0; $i -lt 60 -and -not $seed; $i++) {
    $seed = Get-Volume | Where-Object { $_.FileSystemLabel -eq 'cidata' -and $_.DriveLetter } | Select-Object -First 1
    if (-not $seed) { Start-Sleep -Seconds 1 }
}
if (-not $seed) { Log 'CI-NO-SEED'; Stop-Computer -Force; exit }
$d = "$($seed.DriveLetter):\"
$jit = (Get-Content -Raw (Join-Path $d 'jit')).Trim()
Copy-Item (Join-Path $d 'expect') 'C:\ci\expect.json' -ErrorAction SilentlyContinue
Log 'CI-JOB-START'
$p = Start-Process -FilePath 'C:\actions-runner\run.cmd' -ArgumentList '--jitconfig', $jit -WorkingDirectory 'C:\actions-runner' -Wait -PassThru
Log "CI-JOB-END rc=$($p.ExitCode)"
Stop-Computer -Force
'''

JOB_STARTED_PS1 = r'''# Second layer behind the host poller (same rules as the Linux hook). Fails closed: no expect = refuse.
$ev = "$env:GITHUB_EVENT_NAME"
$repo = "$env:GITHUB_REPOSITORY".ToLower()
function Refuse($m) { [Console]::Error.WriteLine("refused: $m"); exit 1 }
if ($ev -in 'pull_request_target', 'workflow_run') { Refuse "event $ev is never run here" }
try { $want = Get-Content -Raw 'C:\ci\expect.json' | ConvertFrom-Json } catch { Refuse 'no expected run recorded for this VM' }
if (-not $repo -or "$($want.repo)".ToLower() -ne $repo) { Refuse 'this VM was booted for another repository' }
if ($ev -in 'pull_request', 'pull_request_review', 'pull_request_review_comment') {
    try { $d = Get-Content -Raw $env:GITHUB_EVENT_PATH | ConvertFrom-Json } catch { $d = $null }
    if ("$($d.pull_request.head.repo.full_name)".ToLower() -ne $repo) { Refuse "head repository is not $repo" }
}
'''


def autounattend_xml(password):
    """BIOS/MBR install of the Desktop Experience edition onto disk 0, a local administrator `runner` (autologon), UTC, and
    provision.ps1 from the CIBUILD CD at first logon. password: random per build (the guest has no inbound network)."""
    from xml.sax.saxutils import escape
    pw = escape(password)
    run = ("powershell -NoProfile -ExecutionPolicy Bypass -Command \". ((Get-Volume -FileSystemLabel %s).DriveLetter + "
           "':\\provision.ps1')\"" % BUILD_LABEL)
    return '''<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <DiskConfiguration>
        <Disk wcm:action="add">
          <DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>
          <CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>Primary</Type><Size>100</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Label>System</Label><Format>NTFS</Format><Active>true</Active></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID><Label>Windows</Label><Letter>C</Letter><Format>NTFS</Format></ModifyPartition>
          </ModifyPartitions>
        </Disk>
      </DiskConfiguration>
      <ImageInstall><OSImage>
        <InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/NAME</Key><Value>%(image)s</Value></MetaData></InstallFrom>
        <InstallTo><DiskID>0</DiskID><PartitionID>2</PartitionID></InstallTo>
      </OSImage></ImageInstall>
      <UserData><AcceptEula>true</AcceptEula></UserData>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <ComputerName>CI</ComputerName><TimeZone>UTC</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <OOBE><HideEULAPage>true</HideEULAPage><HideLocalAccountScreen>true</HideLocalAccountScreen><HideOEMRegistrationScreen>true</HideOEMRegistrationScreen><HideOnlineAccountScreens>true</HideOnlineAccountScreens><HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><ProtectYourPC>3</ProtectYourPC></OOBE>
      <UserAccounts>
        <AdministratorPassword><Value>%(pw)s</Value><PlainText>true</PlainText></AdministratorPassword>
        <LocalAccounts><LocalAccount wcm:action="add"><Name>%(user)s</Name><Group>Administrators</Group><Password><Value>%(pw)s</Value><PlainText>true</PlainText></Password></LocalAccount></LocalAccounts>
      </UserAccounts>
      <AutoLogon><Enabled>true</Enabled><LogonCount>3</LogonCount><Username>%(user)s</Username><Password><Value>%(pw)s</Value><PlainText>true</PlainText></Password></AutoLogon>
      <FirstLogonCommands>
        <SynchronousCommand wcm:action="add"><Order>1</Order><CommandLine>%(run)s</CommandLine><Description>provision</Description></SynchronousCommand>
      </FirstLogonCommands>
    </component>
  </settings>
</unattend>
''' % {"image": WIN_IMAGE_NAME, "pw": pw, "user": USER, "run": escape(run)}


def provision_script(rver, password):
    """provision.ps1 with every pin filled in."""
    subs = {"USER": USER, "PASS": password.replace("'", "''"), "MARKER": BUILD_MARKER, "FFMPEG_DIR": FFMPEG_DIR,
            "RUNNER_URL": RUNNER_URL % {"v": rver}, "RUNNER_SHA": RUNNER_SHA256_WIN}
    for key, name in (("pwsh", "PWSH"), ("dotnet", "DOTNET"), ("git", "GIT"), ("ffmpeg", "FFMPEG")):
        url, algo, h, _ = PINS[key]
        subs.update({name + "_URL": url, name + "_ALGO": algo, name + "_HASH": h})
    out = PROVISION_PS1
    for k, v in subs.items():
        out = out.replace("@@%s@@" % k, v)
    assert "@@" not in out
    return out


def build_files(rver, password):
    """Files of the CIBUILD CD: autounattend.xml and the scripts it runs."""
    return {"autounattend.xml": autounattend_xml(password), "provision.ps1": provision_script(rver, password),
            "logon.ps1": LOGON_PS1, "job-started.ps1": JOB_STARTED_PS1}
