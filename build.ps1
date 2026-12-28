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
    update     build (unless -SkipBuild), sync the editable uv tool and replace Desktop if idle, restart if open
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
$ApiTimeoutSec = 5
$OverviewRetryTimeoutSec = 15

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
        $Body,
        [int]$TimeoutSec = $ApiTimeoutSec
    )
    $base = ([string]$State.url).Split('/?')[0]
    $headers = @{ Authorization = ('Bearer {0}' -f $State.token) }
    $uri = $base + $Path
    try {
        if ($Method -eq 'GET') {
            return Invoke-RestMethod -Method Get -Uri $uri -Headers $headers -TimeoutSec $TimeoutSec
        }
        return Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json' `
            -Body ($(if ($null -eq $Body) { '{}' } else { ($Body | ConvertTo-Json -Compress) })) -TimeoutSec $TimeoutSec
    } catch [System.OperationCanceledException], [System.TimeoutException] {
        throw [System.TimeoutException]::new('Harness API request timed out')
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
    param($State, $Report)
    try {
        $overview = Invoke-HarnessApi $State 'GET' '/api/state'
    } catch [System.TimeoutException] {
        # * Older daemons can read hundreds of transcripts for the sidebar. Only retry this read-only request.
        $Report.OverviewRetried = 1
        $overview = Invoke-HarnessApi $State 'GET' '/api/state' -TimeoutSec $OverviewRetryTimeoutSec
    }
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

function Update-ServicePing {
    param($State, $Report)
    $ping = Invoke-HarnessApi $State 'GET' '/api/ping'
    $Report.Ping = 'invalid'
    if ($ping.busy -isnot [bool]) { throw 'Invalid service state' }
    $Report.Busy = [int]($Report.Busy -or $ping.busy)
    if ($ping.PSObject.Properties['warming']) {
        if ($ping.warming -isnot [bool]) { throw 'Invalid warming state' }
        $Report.Warming = [int]($Report.Warming -or $ping.warming)
    }
    if ($Report.ServerPid -and $Report.ServerPid -ne [string]$ping.pid) { throw 'Service changed during probe' }
    $Report.Version = [string]$ping.version
    $Report.Build = [string]$ping.build
    $Report.ServerPid = [string]$ping.pid
    $Report.Ping = 'ok'
}

function Get-ServiceReport {
    $report = [ordered]@{
        AppRunning     = 0
        AppPid         = ''
        DaemonRunning  = 0
        DaemonPid      = ''
        Ping           = 'miss'
        Overview       = 'skipped'
        OverviewRetried = 0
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
    $web = @()
    $state = Read-WebState
    if ($null -eq $state) {
        if ($report.AppRunning -or $report.DaemonRunning) { $unknown = $true }
    } else {
        try {
            Update-ServicePing $state $report
        } catch {
            if ($report.Ping -eq 'invalid' -or $report.AppRunning -or $report.DaemonRunning) { $unknown = $true }
            $report.Ping = if ($_.Exception -is [System.TimeoutException]) { 'timeout' } else { 'failed' }
        }
    }
    if ($report.Ping -eq 'ok') {
        try {
            $web = @(Get-OverviewBusySessions $state $report)
            $report.Overview = 'ok'
        } catch {
            $unknown = $true
            $report.Overview = if ($_.Exception -is [System.TimeoutException]) { 'timeout' } else { 'failed' }
        }
    }
    # * A new lease or terminal can appear while a slow overview is in flight.
    try {
        $report.ActiveSessions = @(Get-BusyLeases)
        $report.LeaseBusy = $report.ActiveSessions.Count
    } catch { $unknown = $true }
    $report.ActiveSessions = @(($report.ActiveSessions + $web) | Sort-Object -CaseSensitive -Unique)
    if ($report.OverviewRetried -and $report.Overview -eq 'ok') {
        try {
            Update-ServicePing $state $report
        } catch {
            $unknown = $true
            $report.Ping = if ($_.Exception -is [System.TimeoutException]) { 'timeout' } else { 'failed' }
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
    Write-Field 'OVERVIEW' $Report.Overview
    Write-Field 'OVERVIEW_RETRIED' $Report.OverviewRetried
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
        if ($IsWindows) {
            # * A stopped pre-admission Desktop cannot advertise its protocol over HTTP.
            $bundle = Join-Path $DesktopDir 'dist/win-unpacked'
            $marker = Join-Path $bundle 'update-admission.json'
            Get-AdmissionBuild $bundle | ConvertTo-Json -Compress | Set-Content -LiteralPath $marker -Encoding utf8
        }
    } finally {
        Pop-Location
    }
}

function Get-AdmissionBuild {
    param([Parameter(Mandatory)][string]$Directory)
    $hashes = [ordered]@{ protocol = 1 }
    foreach ($relative in @($AppExeName, $DaemonRel, 'resources/app.asar')) {
        $hashes[$relative] = (Get-FileHash -LiteralPath (Join-Path $Directory $relative) -Algorithm SHA256).Hash
    }
    return $hashes
}

function Test-UnpackedBuild {
    $exe = Join-Path $UnpackedDir $AppExeName
    $daemon = Join-Path $UnpackedDir $DaemonRel
    return (Test-Path -LiteralPath $exe) -and (Test-Path -LiteralPath $daemon)
}

function Get-FreehandTool {
    param([switch]$Verify)
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uv -or $uv.CommandType -notin 'Application', 'ExternalScript') { throw 'uv is required on PATH' }
    $tools = & $uv tool dir 2>$null
    if ($LASTEXITCODE -ne 0 -or $tools -isnot [string] -or -not [IO.Path]::IsPathFullyQualified($tools)) {
        throw 'Cannot locate the uv tool directory. Check uv tool dir.'
    }
    $bin = & $uv tool dir --bin 2>$null
    if ($LASTEXITCODE -ne 0 -or $bin -isnot [string] -or -not [IO.Path]::IsPathFullyQualified($bin)) {
        throw 'Cannot locate the uv executable directory. Check uv tool dir --bin.'
    }
    $prefix = Join-Path $tools 'freehand-ai'
    $python = Join-Path $prefix 'Scripts\python.exe'
    $hint = 'Check uv tool list --show-paths and run update from the existing editable freehand-ai checkout.'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw $hint }
    # * The receipt records install options. PEP 610 and the actual import must independently agree with it.
    $probe = @'
import filecmp, json, shutil, subprocess, sys, tomllib
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

root, prefix, bin_dir = (Path(arg).resolve() for arg in sys.argv[1:4])

def matches_checkout(value):
    if value.startswith('file:'):
        url = urlsplit(value)
        if url.netloc not in ('', 'localhost') or url.query or url.fragment:
            return False
        value = url2pathname(url.path)
    return Path(value).is_absolute() and Path(value).resolve() == root

project = tomllib.loads((root / 'pyproject.toml').read_text('utf-8'))['project']
if Path(sys.prefix).resolve() != prefix or project['name'] != 'freehand-ai':
    sys.exit(1)
receipt = tomllib.loads((prefix / 'uv-receipt.toml').read_text('utf-8'))
tool = receipt['tool']
request = tool.get('python')
if (receipt.keys() != {'tool'} or tool.keys() - {'requirements', 'entrypoints', 'python', 'options'}
        or tool.get('options')
        or len(tool['requirements']) != 1 or len(tool['entrypoints']) != 1
        or (request is not None and (not isinstance(request, str) or not request or request.startswith('-')))):
    sys.exit(2)
requirement, = tool['requirements']
entry, = tool['entrypoints']
if requirement['name'] != 'freehand-ai' or not matches_checkout(requirement['editable']):
    sys.exit(1)
if requirement.keys() - {'name', 'editable'}:
    sys.exit(2)
launcher = Path(shutil.which(str(bin_dir / 'freehand')) or '')
if (entry['name'] not in ('freehand', 'freehand.exe') or entry.get('from', 'freehand-ai') != 'freehand-ai'
        or not launcher.is_file() or Path(entry['install-path']) != launcher):
    sys.exit(3)
# * Different uv tool environments can share a bin directory. Each Windows launcher embeds its interpreter path.
local_launcher = prefix / 'Scripts' / launcher.name
if not local_launcher.is_file() or not filecmp.cmp(launcher, local_launcher, shallow=False):
    sys.exit(3)
dist = distribution('freehand-ai')
source = json.loads(dist.read_text('direct_url.json'))
if (not dist.locate_file('').resolve().is_relative_to(prefix) or source['dir_info']['editable'] is not True
        or not source['url'].startswith('file:') or not matches_checkout(source['url'])
        or Path(find_spec('freehand').origin).resolve() != root / 'src/freehand/__init__.py'):
    sys.exit(1)
if sys.argv[4] == '1':
    from freehand import __version__, images
    from PIL import features
    if not callable(images.webp) or not features.check('webp') or dist.version != __version__:
        sys.exit(1)
    version = subprocess.run([str(launcher), '--version'], capture_output=True, check=True, text=True)
    if version.stdout.strip() != 'freehand ' + __version__:
        sys.exit(1)
print(json.dumps({'python': request}))
'@
    $raw = & $python -IB -c $probe $RepoRoot $prefix $bin ([int][bool]$Verify) 2>$null
    if ($LASTEXITCODE -eq 2) {
        throw 'Custom uv tool requirements or options cannot be preserved automatically. Review uv-receipt.toml.'
    }
    if ($LASTEXITCODE -eq 3) {
        throw 'Missing or mismatched freehand launcher. Check UV_TOOL_DIR and UV_TOOL_BIN_DIR for this checkout.'
    }
    if ($LASTEXITCODE -ne 0 -or $raw -isnot [string]) {
        if ($Verify) { throw 'Cannot verify the updated editable freehand-ai tool, Pillow/WebP or freehand --version.' }
        throw $hint
    }
    $settings = ConvertFrom-Json -InputObject $raw
    return [pscustomobject]@{ Uv = $uv.Path; Python = $settings.python; Prefix = $prefix; Bin = $bin }
}

function Sync-FreehandTool {
    param($Tool)
    $options = @()
    if ($Tool.Python) { $options = @('--python', $Tool.Python) }
    # * Editable source changes do not refresh dependencies. Keep resolver diagnostics with private URLs off stdout.
    & $Tool.Uv tool install --reinstall --editable $RepoRoot @options *> $null
    if ($LASTEXITCODE -ne 0) {
        throw ('uv tool install failed with exit {0}. Check the editable install.' -f $LASTEXITCODE)
    }
    $installed = Get-FreehandTool -Verify
    if ($Tool.Python -cne $installed.Python) { throw 'uv changed the Python request. Review uv-receipt.toml.' }
    Write-Field 'UV_TOOL' 'synced'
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
    param(
        [switch]$ProcessOnly,
        [ValidatePattern('\A[a-f0-9]{32}\z', Options = 'None')][string]$LaunchId
    )
    $exe = Get-AppExe
    if (-not (Test-Path -LiteralPath $exe)) { throw ('Cannot start missing {0}' -f $exe) }
    # * The Schedule service launches Desktop outside the updater's job so its daemon survives updater exit.
    $launchName = '{0}-Launch-{1}' -f $TaskName, [guid]::NewGuid().ToString('N')
    $task = $null
    try {
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $options = if ($ProcessOnly) { @{ Argument = '--freehand-update-restart' } } else { @{} }
        if ($LaunchId) {
            if (-not $ProcessOnly) { throw 'A launch ID requires a handoff restart.' }
            $options.Argument += ' --freehand-update-id={0}' -f $LaunchId
        }
        $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $InstallRoot @options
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
        # * A manual launch can win Electron's single-instance lock. Only attest the scheduled command's CIM row.
        if ($LaunchId) {
            $app = $apps[0]
            $arguments = '\s{0}\s*\z' -f [regex]::Escape($options.Argument)
            if ($app.CommandLine -cmatch $arguments -and $app.PSObject.Properties['CreationDate'] -and
                $app.CreationDate -is [datetime]) {
                Write-Field 'APP_LAUNCH_STARTED' $app.CreationDate.ToUniversalTime().Ticks
            }
        }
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

    if ($ProcessOnly) { return $startedPid }
    do {
        $report = Get-ServiceReport
        if ($report.AppPid -ne $startedPid) { throw ('Desktop PID {0} did not stay running' -f $startedPid) }
        if ($report.Ping -eq 'ok' -and $report.Overview -eq 'ok') { return $report }
        Start-Sleep -Milliseconds 500
    } while ($timer.Elapsed.TotalSeconds -lt $StartTimeoutSec)
    throw ('New server did not pass /api/ping and /api/state checks within {0}s' -f $StartTimeoutSec)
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
        Write-Field 'UV_TOOL' 'would-sync'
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
    $tool = Get-FreehandTool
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
    Sync-FreehandTool $tool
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

# * The one-shot worker loads the reviewed, staged functions without dispatching the ordinary updater.
if ($MyInvocation.InvocationName -eq '.') { return }

Write-Field 'ACTION' $Action
Write-Field 'FORCE' $([int][bool]$Force)
Write-Field 'DRY_RUN' $([int][bool]$DryRun)
Write-Field 'SKIP_BUILD' $([int][bool]$SkipBuild)
$admission = $null
try {
    if ($IsWindows -and $Action -ne 'status' -and -not $DryRun) {
        $guard = Join-Path $env:USERPROFILE '.freehand-update'
        [IO.Directory]::CreateDirectory($guard) | Out-Null
        $admission = [IO.File]::Open((Join-Path $guard 'admission.lock'), 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
    }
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
} finally {
    if ($admission) { $admission.Dispose() }
}
