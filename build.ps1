#requires -Version 7.0
<#
.SYNOPSIS
    Builds the local Freehand desktop harness and installs it over the per-user app.

.DESCRIPTION
    Refuses to touch a running service that has a model turn, keep-alive ping, cache probe, or integrated
    terminal. Prints KEY=value lines and never writes tokens. run.ps1 is the agent-facing entry point.

.PARAMETER Action
    status     inspect the installed app, daemon, busy state, and autostart task
    build      produce desktop/dist/win-unpacked (does not stop the running app)
    update     build (unless -SkipBuild), replace the install if idle, restart if it was open
    autostart  create the current-user logon task when it is missing

.PARAMETER SkipBuild
    Reuse an existing unpacked build instead of running npm run app.

.PARAMETER DryRun
    Report what would change; do not copy files, stop processes, or register a task.

.PARAMETER NoRestart
    After a successful install, leave the app stopped even if it was running.

.PARAMETER Force
    Override confirmed activity during update. Never target standalone session processes.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('status', 'update', 'build', 'autostart')]
    [string]$Action = 'update',
    [switch]$SkipBuild,
    [switch]$DryRun,
    [switch]$NoRestart,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# * ===== Configuration =====
$RepoRoot = $PSScriptRoot
$DesktopDir = Join-Path $RepoRoot 'desktop'
$DefaultInstall = Join-Path $env:LOCALAPPDATA 'Programs\freehand-desktop'
$InstallRoot = if ($env:FREEHAND_HARNESS_INSTALL) { $env:FREEHAND_HARNESS_INSTALL } else { $DefaultInstall }
$TaskName = if ($env:FREEHAND_HARNESS_TASK) { $env:FREEHAND_HARNESS_TASK } else { 'Freehand' }
$UnpackedDir = if ($env:FREEHAND_HARNESS_UNPACKED) {
    $env:FREEHAND_HARNESS_UNPACKED
} else {
    Join-Path $DesktopDir 'dist\win-unpacked'
}
$AppExeName = 'Freehand.exe'
$DaemonRel = Join-Path 'resources' (Join-Path 'freehand' 'freehand.exe')
$StopTimeoutSec = 15
$StartTimeoutSec = 45
$BusyExitCode = 2

function Write-Field {
    param([Parameter(Mandatory)][string]$Name, $Value)
    $line = '{0}={1}' -f $Name, $(if ($null -eq $Value) { '' } else { [string]$Value })
    # * Console.Out keeps KEY=value off the success stream so `exit $code` can still capture an int.
    [Console]::Out.WriteLine($line)
}

function Get-HarnessHome {
    if ($env:FREEHAND_HOME) { return $env:FREEHAND_HOME }
    return (Join-Path $HOME '.freehand')
}

function Protect-SecretText {
    param([string]$Text)
    if ([string]::IsNullOrEmpty($Text)) { return $Text }
    $Text = [regex]::Replace($Text, '(?i)Bearer\s+\S+', 'Bearer <redacted>')
    return [regex]::Replace($Text, '(?i)([?&]token=)[^&\s]+', '${1}<redacted>')
}

function Get-AppExe { Join-Path $InstallRoot $AppExeName }
function Get-DaemonExe { Join-Path $InstallRoot $DaemonRel }

function Get-MatchingProcesses {
    param([string]$Executable)
    if (-not $IsWindows) { return @() }
    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable)) { return @() }
    $wanted = [System.IO.Path]::GetFullPath($Executable)
    # * Both installed executables use the same image name. Query command lines only for matching process IDs.
    $name = [IO.Path]::GetFileNameWithoutExtension($wanted)
    foreach ($candidate in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) {
        if ($candidate.Path -and $candidate.Path -ne $wanted) { continue }
        $filter = 'ProcessId = {0}' -f $candidate.Id
        Get-CimInstance Win32_Process -Filter $filter | Where-Object {
            $_.ExecutablePath -and ([IO.Path]::GetFullPath($_.ExecutablePath) -eq $wanted)
        }
    }
}

function Get-MainApps {
    $exe = Get-AppExe
    @(Get-MatchingProcesses $exe | Where-Object {
        $_ -and (-not $_.CommandLine -or $_.CommandLine -notmatch '--type=')
    })
}

function Get-Daemons {
    $exe = Get-DaemonExe
    @(Get-MatchingProcesses $exe | Where-Object {
        $_ -and $_.CommandLine -and $_.CommandLine -match 'web --daemon'
    })
}

function Read-WebState {
    $path = Join-Path (Get-HarnessHome) 'web.json'
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8
        $state = $raw | ConvertFrom-Json
        if (-not $state.url -or -not $state.token) { return $null }
        return $state
    } catch {
        return $null
    }
}

function Invoke-HarnessApi {
    param(
        [Parameter(Mandatory)]$State,
        [ValidateSet('GET', 'POST')][string]$Method,
        [Parameter(Mandatory)][string]$Path,
        $Body
    )
    $base = ([string]$State.url).Split('/?')[0]
    $headers = @{ Authorization = ('Bearer {0}' -f $State.token) }
    $uri = $base + $Path
    try {
        if ($Method -eq 'GET') {
            return Invoke-RestMethod -Method Get -Uri $uri -Headers $headers -TimeoutSec 5
        }
        return Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json' `
            -Body ($(if ($null -eq $Body) { '{}' } else { ($Body | ConvertTo-Json -Compress) })) -TimeoutSec 5
    } catch {
        if ($_.Exception -is [Microsoft.PowerShell.Commands.HttpResponseException] -and
            [int]$_.Exception.Response.StatusCode -eq 409) { throw 'HTTP_CONFLICT' }
        throw (Protect-SecretText $_.Exception.Message)
    }
}

function Test-LeasePython([string]$Python) {
    if (-not $Python) { return $false }
    $valid = & $Python -IS -c 'import sys; print(sys.version_info >= (3, 12))' 2>$null
    return $LASTEXITCODE -eq 0 -and $valid -ceq 'True'
}

function Get-BusyLeases {
    $helper = Join-Path $RepoRoot 'src/freehand/runtime/filelock.py'
    $sessions = Join-Path (Get-HarnessHome) 'sessions'
    $python = Join-Path $RepoRoot $(if ($IsWindows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
    if (-not (Test-Path -LiteralPath $python) -or -not (Test-LeasePython $python)) {
        $python = if (Get-Command uv -ErrorAction SilentlyContinue) {
            uv python find --offline --no-project '>=3.12' 2>$null
        } elseif ($IsWindows) { 'python' } else { 'python3' }
        if (-not (Test-LeasePython $python)) { throw 'Lease probe requires Python 3.12 or newer' }
    }
    $raw = & $python -IB $helper $sessions 2>$null
    if ($LASTEXITCODE -ne 0 -or $raw -isnot [string]) { throw 'Lease probe failed' }
    $probe = ConvertFrom-Json -InputObject $raw -NoEnumerate
    if ($probe -isnot [pscustomobject] -or $probe.busy -isnot [array] -or
        @($probe.PSObject.Properties).Count -ne 1) { throw 'Invalid lease report' }
    foreach ($id in $probe.busy) {
        if ($id -isnot [string] -or $id -cnotmatch '\A[A-Za-z0-9_.-]+\z') { throw 'Invalid lease ID' }
        $id
    }
}

function Get-OverviewBusySessions {
    param($State)
    $overview = Invoke-HarnessApi $State 'GET' '/api/state'
    $rows = [System.Collections.Generic.List[object]]::new()
    foreach ($row in @($overview.sessions)) { $rows.Add($row) }
    foreach ($row in @($overview.pinned)) { $rows.Add($row) }
    if ($overview.PSObject.Properties['no_project'] -and $overview.no_project) {
        foreach ($row in @($overview.no_project.sessions)) { $rows.Add($row) }
    }
    foreach ($project in @($overview.projects)) {
        foreach ($row in @($project.sessions)) { $rows.Add($row) }
    }
    foreach ($row in $rows) {
        if ($row.busy -isnot [bool]) { throw 'Invalid session state' }
        if ($row.busy) {
            if ($row.id -isnot [string] -or $row.id -cnotmatch '\A[A-Za-z0-9_.-]+\z') { throw 'Invalid session ID' }
            $row.id
        }
    }
}

function Get-ServiceReport {
    $report = [ordered]@{
        AppRunning     = 0
        AppPid         = ''
        DaemonRunning  = 0
        DaemonPid      = ''
        Ping           = 'miss'
        Busy           = 0
        Warming        = 0
        SessionBusy    = 0
        LeaseBusy      = 'unknown'
        ActiveSessions = @()
        BusyReason     = 'none'
        Version        = ''
        Build          = ''
        ServerPid      = ''
    }
    $mains = @(Get-MainApps)
    $daemons = @(Get-Daemons)
    $report.AppRunning = [int](@($mains).Count -gt 0)
    if (@($mains).Count -eq 1) { $report.AppPid = [string]$mains[0].ProcessId }
    elseif (@($mains).Count -gt 1) { $report.AppPid = 'multiple' }
    $report.DaemonRunning = [int](@($daemons).Count -gt 0)
    if (@($daemons).Count -eq 1) { $report.DaemonPid = [string]$daemons[0].ProcessId }
    elseif (@($daemons).Count -gt 1) { $report.DaemonPid = 'multiple' }

    $unknown = $report.AppPid -eq 'multiple' -or $report.DaemonPid -eq 'multiple'
    try {
        $report.ActiveSessions = @(Get-BusyLeases)
        $report.LeaseBusy = $report.ActiveSessions.Count
    } catch { $unknown = $true }
    $state = Read-WebState
    if ($null -eq $state) {
        if ($report.AppRunning -or $report.DaemonRunning) { $unknown = $true }
    } else {
        try {
            $ping = Invoke-HarnessApi $state 'GET' '/api/ping'
            $report.Ping = 'ok'
            if ($ping.busy -isnot [bool]) { throw 'Invalid service state' }
            $report.Busy = [int]$ping.busy
            if ($ping.PSObject.Properties['warming']) {
                if ($ping.warming -isnot [bool]) { throw 'Invalid warming state' }
                $report.Warming = [int]$ping.warming
            }
            $report.Version = [string]$ping.version
            $report.Build = [string]$ping.build
            $report.ServerPid = [string]$ping.pid
            $web = @(Get-OverviewBusySessions $state)
            $report.ActiveSessions = @(($report.ActiveSessions + $web) | Sort-Object -CaseSensitive -Unique)
        } catch {
            if ($report.Ping -eq 'ok' -or $report.AppRunning -or $report.DaemonRunning) { $unknown = $true }
            $report.Ping = 'failed'
        }
    }
    $report.SessionBusy = $report.ActiveSessions.Count
    if ($unknown) { $report.BusyReason = 'unknown'; $report.Busy = 1 }
    elseif ($report.Busy) { $report.BusyReason = 'service' }
    elseif ($report.Warming) { $report.BusyReason = 'keepalive' }
    elseif ($report.SessionBusy -gt 0) { $report.BusyReason = 'session' }
    return [pscustomobject]$report
}

function Test-HarnessBusy {
    param($Report)
    return [bool]($Report.Busy -or $Report.Warming -or $Report.SessionBusy -gt 0)
}

function Test-UpdateBlocked {
    param($Report)
    if ($Report.BusyReason -eq 'unknown') { return $true }
    if (-not (Test-HarnessBusy $Report)) { return $false }
    if (-not $Force) { return $true }
    Write-Field 'FORCE_SCOPE' 'installed-app-and-daemon-only'
    return $false
}

function Write-ServiceReport {
    param($Report)
    Write-Field 'APP_RUNNING' $Report.AppRunning
    Write-Field 'APP_PID' $Report.AppPid
    Write-Field 'DAEMON_RUNNING' $Report.DaemonRunning
    Write-Field 'DAEMON_PID' $Report.DaemonPid
    Write-Field 'PING' $Report.Ping
    Write-Field 'BUSY' $Report.Busy
    Write-Field 'WARMING' $Report.Warming
    Write-Field 'SESSION_BUSY' $Report.SessionBusy
    Write-Field 'LEASE_BUSY' $Report.LeaseBusy
    Write-Field 'ACTIVE_SESSIONS' ($Report.ActiveSessions -join ',')
    Write-Field 'BUSY_REASON' $Report.BusyReason
    Write-Field 'VERSION' $Report.Version
    Write-Field 'BUILD' $Report.Build
    Write-Field 'SERVER_PID' $Report.ServerPid
    Write-Field 'INSTALL' $InstallRoot
    Write-Field 'APP_EXE' (Get-AppExe)
}

function Stop-ProcessTree {
    param($Instance, [string]$Executable)
    $process = Get-Process -Id $Instance.ProcessId -ErrorAction SilentlyContinue
    if (-not $process) { return }
    if ($process.Path -ne [IO.Path]::GetFullPath($Executable)) { throw 'Process identity changed' }
    if ($Force) { $process.Kill($true) } else { $process.Kill() }
    if (-not $process.WaitForExit($StopTimeoutSec * 1000)) {
        throw 'Freehand process did not exit'
    }
}

function Stop-Harness {
    $mains = @(Get-MainApps)
    $daemons = @(Get-Daemons)
    if (@($mains).Count -gt 1 -or @($daemons).Count -gt 1) {
        throw 'More than one Freehand app or daemon is running; refusing to replace the shared service.'
    }
    $state = Read-WebState
    $shutdown = 'skipped'
    if ($state) {
        try {
            Invoke-HarnessApi $state 'POST' '/api/shutdown' @{} | Out-Null
            $shutdown = 'ok'
        } catch {
            if ($_.Exception.Message -eq 'HTTP_CONFLICT') {
                if (-not $Force) { throw 'BUSY:service refused shutdown because it is busy' }
                Write-Field 'FORCE_SCOPE' 'installed-app-and-daemon-only'
                $shutdown = 'forced'
            } else {
                if ($mains.Count -or $daemons.Count) { throw 'Cannot confirm service shutdown' }
                $shutdown = 'failed'
            }
        }
    } else {
        if ($mains.Count -or $daemons.Count) { throw 'Cannot verify running service' }
        $shutdown = 'no-web-json'
    }
    Write-Field 'SHUTDOWN' $shutdown
    foreach ($app in $mains) {
        Stop-ProcessTree $app (Get-AppExe)
        foreach ($child in @(Get-MatchingProcesses (Get-AppExe))) {
            if ($child.CommandLine -match '--type=') { Stop-ProcessTree $child (Get-AppExe) }
        }
    }
    $deadline = (Get-Date).AddSeconds(12)
    do {
        Start-Sleep -Milliseconds 300
        $leftDaemons = @(Get-Daemons)
    } while ($shutdown -ne 'forced' -and $leftDaemons.Count -gt 0 -and (Get-Date) -lt $deadline)
    if ($leftDaemons.Count) {
        if ($leftDaemons.Count -ne 1 -or !$daemons.Count -or $leftDaemons[0].ProcessId -ne $daemons[0].ProcessId) {
            throw 'Daemon identity changed during shutdown'
        }
        Stop-ProcessTree $leftDaemons[0] (Get-DaemonExe)
    }
    if (@(Get-MainApps).Count -or @(Get-Daemons).Count) {
        throw 'Failed to stop Freehand app or daemon'
    }
}

function Invoke-DesktopBuild {
    if (-not (Test-Path -LiteralPath (Join-Path $DesktopDir 'package.json'))) {
        throw 'desktop/package.json is missing'
    }
    $npm = Get-Command npm -ErrorAction SilentlyContinue
    if (-not $npm) { throw 'npm is not on PATH' }
    $log = Join-Path $DesktopDir 'dist\harness-build.log'
    $dist = Split-Path $log -Parent
    if (-not (Test-Path -LiteralPath $dist)) {
        New-Item -ItemType Directory -Path $dist | Out-Null
    }
    Write-Field 'BUILD_LOG' $log
    Push-Location $DesktopDir
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $DesktopDir 'node_modules\electron'))) {
            & npm ci
            if ($LASTEXITCODE -ne 0) { throw ('npm ci failed with {0}' -f $LASTEXITCODE) }
        }
        & npm run app *>&1 | Tee-Object -FilePath $log | Out-Null
        if ($LASTEXITCODE -ne 0) { throw ('npm run app failed with {0}; see {1}' -f $LASTEXITCODE, $log) }
    } finally {
        Pop-Location
    }
}

function Test-UnpackedBuild {
    $exe = Join-Path $UnpackedDir $AppExeName
    $daemon = Join-Path $UnpackedDir $DaemonRel
    return (Test-Path -LiteralPath $exe) -and (Test-Path -LiteralPath $daemon)
}

function Install-UnpackedApp {
    if (-not (Test-UnpackedBuild)) {
        throw ('Unpacked build is missing at {0}' -f $UnpackedDir)
    }
    if (-not (Test-Path -LiteralPath $InstallRoot)) {
        New-Item -ItemType Directory -Path $InstallRoot | Out-Null
    }
    $from = $UnpackedDir
    $to = $InstallRoot
    & robocopy $from $to /E /NFL /NDL /NJH /NJS /NP /R:2 /W:1 | Out-Null
    $copied = $LASTEXITCODE
    # * Robocopy uses 0-7 for success (files copied / extras / mismatches).
    if ($copied -ge 8) { throw ('robocopy failed with exit {0}' -f $copied) }
    Write-Field 'ROBOCOPY' $copied
    if (-not (Test-Path -LiteralPath (Get-AppExe))) { throw 'Installed Freehand.exe is missing after copy' }
    if (-not (Test-Path -LiteralPath (Get-DaemonExe))) { throw 'Installed freehand.exe is missing after copy' }
}

function Get-AutostartTask {
    return Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Get-OtherAutostart {
    $found = [System.Collections.Generic.List[string]]::new()
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        $props = Get-ItemProperty -LiteralPath $runKey -ErrorAction Stop
        foreach ($name in $props.PSObject.Properties.Name) {
            if ($name -like 'PS*') { continue }
            $val = [string]$props.PSObject.Properties[$name].Value
            if ($val -match '(?i)Freehand') { $found.Add('run_key') }
        }
    } catch { }
    $startup = if ($env:FREEHAND_HARNESS_STARTUP) {
        $env:FREEHAND_HARNESS_STARTUP
    } else {
        Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
    }
    if (Test-Path -LiteralPath $startup) {
        $hits = @(Get-ChildItem -LiteralPath $startup -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match '(?i)Freehand' })
        if (@($hits).Count) { $found.Add('startup_folder') }
    }
    if ($found.Count) { return ($found | Select-Object -Unique) -join ',' }
    return 'none'
}

function Register-HarnessAutostart {
    if ((Get-OtherAutostart) -ne 'none' -and -not (Get-AutostartTask)) {
        return 'present'
    }
    $exe = Get-AppExe
    if (-not (Test-Path -LiteralPath $exe)) {
        throw ('Cannot register autostart; {0} is missing' -f $exe)
    }
    $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $InstallRoot
    $user = $env:USERNAME
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $existing = Get-AutostartTask
    if ($existing) {
        Set-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
            -Principal $principal -ErrorAction Stop | Out-Null
        return 'updated'
    }
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description 'Start Freehand at user logon.' | Out-Null
    return 'created'
}

function Start-HarnessApp {
    $exe = Get-AppExe
    if (-not (Test-Path -LiteralPath $exe)) { throw ('Cannot start missing {0}' -f $exe) }
    # * The Schedule service launches Desktop outside the updater's job so its daemon survives updater exit.
    $launchName = '{0}-Launch-{1}' -f $TaskName, [guid]::NewGuid().ToString('N')
    $task = $null
    try {
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $InstallRoot
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -DontStopOnIdleEnd -ExecutionTimeLimit ([TimeSpan]::Zero)
        $task = Register-ScheduledTask -TaskName $launchName -Action $action -Principal $principal -Settings $settings
        Start-ScheduledTask -InputObject $task
        Write-Field 'LAUNCH_MODE' 'scheduled_task'
        $timer = [Diagnostics.Stopwatch]::StartNew()
        # * Start-ScheduledTask only queues the action. Keep the definition until the app actually appears.
        do {
            Start-Sleep -Milliseconds 500
            $apps = @(Get-MainApps)
        } while ($apps.Count -eq 0 -and $timer.Elapsed.TotalSeconds -lt $StartTimeoutSec)
        if ($apps.Count -eq 0) { throw ('Desktop did not appear within {0}s' -f $StartTimeoutSec) }
        if ($apps.Count -gt 1) { throw 'Cannot identify the launched Desktop process among multiple instances' }
        $startedPid = [string]$apps[0].ProcessId
        Write-Field 'STARTED_PID' $startedPid
    } catch {
        throw ('Desktop launch via scheduled task {0} failed. {1}' -f $launchName, $_.Exception.Message)
    } finally {
        if ($null -ne $task) {
            try {
                Unregister-ScheduledTask -InputObject $task -Confirm:$false
            } catch {
                throw ('Cannot remove launch task {0}. {1}' -f $launchName, $_.Exception.Message)
            }
        }
    }

    do {
        $report = Get-ServiceReport
        if ($report.AppPid -ne $startedPid) { throw ('Desktop PID {0} did not stay running' -f $startedPid) }
        if ($report.Ping -eq 'ok') { return $report }
        Start-Sleep -Milliseconds 500
    } while ($timer.Elapsed.TotalSeconds -lt $StartTimeoutSec)
    throw ('New server did not answer /api/ping within {0}s' -f $StartTimeoutSec)
}

function Write-AutostartReport {
    $task = Get-AutostartTask
    Write-Field 'TASK_NAME' $TaskName
    Write-Field 'TASK' $(if ($task) { 'present' } else { 'missing' })
    Write-Field 'TASK_OTHER' (Get-OtherAutostart)
}

function Invoke-Status {
    $report = Get-ServiceReport
    Write-ServiceReport $report
    Write-AutostartReport
    Write-Field 'UNPACKED' $(if (Test-UnpackedBuild) { 'present' } else { 'missing' })
    $busy = Test-HarnessBusy $report
    Write-Field 'IDLE' $([int](-not $busy))
    if ($busy) {
        Write-Field 'STATUS' 'busy'
        return $BusyExitCode
    }
    Write-Field 'STATUS' 'idle'
    return 0
}

function Invoke-BuildOnly {
    if ($DryRun) {
        Write-Field 'BUILD' 'dry-run'
        Write-Field 'STATUS' 'ok'
        return 0
    }
    Invoke-DesktopBuild
    if (-not (Test-UnpackedBuild)) { throw ('npm run app did not produce {0}' -f $UnpackedDir) }
    Write-Field 'UNPACKED' $UnpackedDir
    Write-Field 'BUILD' 'ok'
    Write-Field 'STATUS' 'ok'
    return 0
}

function Invoke-AutostartOnly {
    Write-AutostartReport
    if ($DryRun) {
        $task = Get-AutostartTask
        $exists = [bool]$task -or ((Get-OtherAutostart) -ne 'none')
        Write-Field 'AUTOSTART' $(if ($exists) { 'present' } else { 'would-create' })
        Write-Field 'STATUS' 'ok'
        return 0
    }
    $result = Register-HarnessAutostart
    Write-Field 'AUTOSTART' $result
    Write-AutostartReport
    Write-Field 'STATUS' 'ok'
    return 0
}

function Invoke-Update {
    $before = Get-ServiceReport
    Write-ServiceReport $before
    Write-AutostartReport
    $wasRunning = [bool]$before.AppRunning
    Write-Field 'WAS_RUNNING' $([int]$wasRunning)
    if (Test-UpdateBlocked $before) {
        Write-Field 'STATUS' 'busy'
        return $BusyExitCode
    }
    if ($DryRun) {
        Write-Field 'BUILD' $(if ($SkipBuild) { 'skip' } else { 'would-build' })
        Write-Field 'INSTALL_PLAN' 'would-replace'
        Write-Field 'RESTART_PLAN' $(if ($wasRunning -and -not $NoRestart) { 'would-restart' } else { 'leave-stopped' })
        Write-Field 'STATUS' 'ok'
        return 0
    }
    if (-not $SkipBuild) {
        Invoke-DesktopBuild
    } elseif (-not (Test-UnpackedBuild)) {
        throw ('-SkipBuild requires an unpacked app at {0}' -f $UnpackedDir)
    }
    Write-Field 'UNPACKED' $UnpackedDir
    $afterBuild = Get-ServiceReport
    Write-ServiceReport $afterBuild
    if (Test-UpdateBlocked $afterBuild) {
        Write-Field 'STATUS' 'busy'
        Write-Field 'BUILD' 'ready'
        return $BusyExitCode
    }
    try {
        Stop-Harness
    } catch {
        if ($_.Exception.Message -like 'BUSY:*') {
            Write-Field 'STATUS' 'busy'
            Write-Field 'BUSY_REASON' 'service'
            Write-Field 'BUILD' 'ready'
            return $BusyExitCode
        }
        throw
    }
    Install-UnpackedApp
    $auto = Register-HarnessAutostart
    Write-Field 'AUTOSTART' $auto
    Write-AutostartReport
    if ($wasRunning -and -not $NoRestart) {
        $started = Start-HarnessApp
        Write-ServiceReport $started
        Write-Field 'RESTART' 'ok'
    } else {
        Write-Field 'RESTART' 'skipped'
        Write-Field 'PING' 'n/a'
    }
    Write-Field 'STATUS' 'ok'
    return 0
}

Write-Field 'ACTION' $Action
Write-Field 'FORCE' $([int][bool]$Force)
Write-Field 'DRY_RUN' $([int][bool]$DryRun)
Write-Field 'SKIP_BUILD' $([int][bool]$SkipBuild)
try {
    $code = switch ($Action) {
        'status' { Invoke-Status }
        'build' { Invoke-BuildOnly }
        'autostart' { Invoke-AutostartOnly }
        'update' { Invoke-Update }
    }
    exit $code
} catch {
    Write-Field 'REASON' (Protect-SecretText $_.Exception.Message)
    Write-Field 'STATUS' 'failed'
    exit 1
}
