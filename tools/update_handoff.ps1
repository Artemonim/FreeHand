#requires -Version 7.0
<#
.SYNOPSIS
    Windows boundaries for the private update worker. Use run.ps1 for operator commands.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('identity', 'processes', 'register', 'remove', 'build', 'sync', 'install', 'restart')]
    [string]$Operation,
    [ValidatePattern('\A[a-f0-9]{32}\z')][string]$RequestId,
    [string]$Interpreter
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if (-not $IsWindows) { throw 'Update handoff requires Windows.' }

# * The worker loads a frozen copy of the builder. Only the reviewed build inputs come from the advanced checkout.
. (Join-Path $PSScriptRoot '../build.ps1')
$RepoRoot = (Get-Location).ProviderPath
$DesktopDir = Join-Path $RepoRoot 'desktop'
$UnpackedDir = Join-Path $DesktopDir 'dist/win-unpacked'
$current = [Security.Principal.WindowsIdentity]::GetCurrent()
$sid = $current.User.Value
$sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId

function Get-InstalledProcesses {
    $app = Get-AppExe
    $daemon = Get-DaemonExe
    $identifyError = 'Cannot identify a Freehand process.'
    $bindingError = 'Cannot bind the running installation to this user and session.'
    $maxAttempts = 6
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        # * A process can exit between enumeration and owner lookup. Never publish a partial snapshot.
        $failure = $null
        $rows = foreach ($proc in Get-CimInstance Win32_Process -Filter "Name = 'Freehand.exe'") {
            $properties = $proc.PSObject.Properties
            if (-not $properties['ExecutablePath'] -or -not $proc.ExecutablePath) {
                $failure = $identifyError
                continue
            }
            try {
                $path = [IO.Path]::GetFullPath($proc.ExecutablePath)
            } catch {
                $failure = $identifyError
                continue
            }
            if ($path -notin $app, $daemon) { continue }
            try {
                $owner = Invoke-CimMethod -InputObject $proc -MethodName GetOwnerSid
            } catch {
                $failure = $bindingError
                continue
            }
            if ($null -eq $owner -or -not $owner.PSObject.Properties['ReturnValue'] -or $owner.ReturnValue -ne 0) {
                $failure = $bindingError
                continue
            }
            # ! A confirmed mismatch must not disappear behind a retry for another row.
            if (-not $owner.PSObject.Properties['Sid'] -or $owner.Sid -ne $sid -or
                -not $properties['SessionId'] -or $proc.SessionId -ne $sessionId) { throw $bindingError }
            if (-not $properties['CommandLine'] -or -not $proc.CommandLine) {
                $failure = $bindingError
                continue
            }
            if (-not $properties['ProcessId'] -or -not $proc.ProcessId -or
                -not $properties['CreationDate'] -or $proc.CreationDate -isnot [DateTime]) {
                $failure = $identifyError
                continue
            }
            $role = if ($path -eq $app) {
                if ($proc.CommandLine -match '\s--type=') { 'child' } else { 'app' }
            } elseif ($proc.CommandLine -match '\sweb\s+--daemon\s*$') { 'daemon' } else { 'other' }
            [ordered]@{ role = $role; pid = $proc.ProcessId; started = $proc.CreationDate.ToUniversalTime().Ticks }
        }
        if (-not $failure) { return $rows }
        if ($attempt -eq $maxAttempts) { throw $failure }
        Start-Sleep -Milliseconds 150
    }
}

function Invoke-WorkerTask {
    if (-not $RequestId -or -not [IO.Path]::IsPathFullyQualified($Interpreter) -or
        [IO.Path]::GetFileName($Interpreter) -ine 'pythonw.exe') { throw 'Invalid worker binding.' }
    $name = 'Freehand-Update-{0}' -f $RequestId
    $file = Join-Path $env:USERPROFILE ('.freehand-update/{0}/tools/update_handoff.py' -f $RequestId)
    $arguments = '-ISB "{0}" worker --id {1}' -f $file, $RequestId
    if ($Operation -eq 'remove') {
        $task = Get-ScheduledTask -TaskPath '\' | Where-Object { $_.TaskName -eq $name }
        if (-not $task) { return }
        $account = $task.Principal.UserId
        if ($account -notmatch '^S-1-') {
            $account = [Security.Principal.NTAccount]::new($account).Translate(
                [Security.Principal.SecurityIdentifier]).Value
        }
        if (@($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ne $Interpreter -or
            $task.Actions[0].Arguments -cne $arguments -or $task.Actions[0].WorkingDirectory -ne $RepoRoot -or
            $account -ne $sid) { throw 'Task binding changed.' }
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
        return
    }
    $principal = New-ScheduledTaskPrincipal -UserId $sid -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -DontStopOnIdleEnd -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    $action = New-ScheduledTaskAction -Execute $Interpreter -Argument $arguments -WorkingDirectory $RepoRoot
    $task = Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings
    try {
        Start-ScheduledTask -InputObject $task
    } catch {
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
        throw
    }
}

if ($Operation -in 'register', 'remove') {
    Invoke-WorkerTask
    exit 0
}
if ($Operation -in 'build', 'sync', 'install', 'restart') {
    # * Refuse direct calls from a checkout, where no reviewed request owns the replacement.
    $snapshot = Split-Path $PSScriptRoot -Parent
    $id = Split-Path $snapshot -Leaf
    if ($id -cnotmatch '\A[a-f0-9]{32}\z' -or
        (Split-Path $snapshot -Parent) -ne (Join-Path $env:USERPROFILE '.freehand-update')) {
        throw 'A staged update worker is required.'
    }
    $state = Get-Content -LiteralPath (Join-Path $snapshot 'state.json') -Raw | ConvertFrom-Json
    $reopening = $Operation -ceq 'restart' -and $state.status -ceq 'failed' -and
        $state.phase -cin 'pre-ff', 'ff' -and $state.PSObject.Properties['resume'] -and
        $state.resume.version -eq 1 -and $state.resume_status -ceq 'reopening' -and
        $state.was_running -is [bool] -and $state.was_running -and $state.resume_revision -and
        $state.base -cmatch '\A[a-f0-9]{40}\z' -and $state.head -ceq $state.base
    if ($state.id -cne $id -or (-not $reopening -and
        ($state.status -cne 'applying' -or $state.phase -cne $Operation))) {
        throw 'The request does not own this phase.'
    }
}
if ($env:FREEHAND_HARNESS_INSTALL -or $env:FREEHAND_HARNESS_TASK -or $env:FREEHAND_HARNESS_UNPACKED -or
    $env:FREEHAND_HARNESS_STARTUP -or $env:FREEHAND_BIN -or $env:FREEHAND_WEB_BUILD -or
    $env:FREEHAND_DESKTOP_SMOKE -or $env:FREEHAND_DESKTOP_SMOKE_HOME) {
    throw 'Update handoff supports only the standard per-user Desktop installation.'
}
switch ($Operation) {
    'identity' {
        $tool = Get-FreehandTool
        [ordered]@{
            sid = $sid
            session = $sessionId
            prefix = $tool.Prefix
            bin = $tool.Bin
            uv = $tool.Uv
            install = $InstallRoot
            home = Get-HarnessHome
        } | ConvertTo-Json -Compress
    }
    'processes' {
        ConvertTo-Json -Compress -InputObject @(Get-InstalledProcesses)
    }
    'build' {
        Invoke-DesktopBuild
        if (-not (Test-UnpackedBuild)) { throw 'Incomplete Desktop build.' }
    }
    'sync' { Sync-FreehandTool (Get-FreehandTool) }
    'install' {
        Install-UnpackedApp
        Register-HarnessAutostart | Out-Null
    }
    'restart' {
        if ($reopening) {
            $queue = Split-Path $snapshot -Parent
            $latest = Get-Content -LiteralPath (Join-Path $queue 'latest.json') -Raw | ConvertFrom-Json
            if ($latest.id -cne $id -or (Test-Path -LiteralPath (Join-Path $queue 'generation.pending')) -or
                (Test-Path -LiteralPath (Join-Path (Get-HarnessHome) 'web.json')) -or @(Get-InstalledProcesses).Count) {
                throw 'The previous installation is no longer idle.'
            }
            $owner = [IO.File]::Open((Join-Path $snapshot 'worker.lock'), 'Open', 'ReadWrite', 'ReadWrite')
            try {
                try {
                    $owner.Lock(0, 1)
                    throw 'The recovery worker is no longer running.'
                } catch [IO.IOException] {
                    # * Only ERROR_LOCK_VIOLATION proves that the worker still owns this request.
                    if (($_.Exception.GetBaseException().HResult -band 0xFFFF) -ne 33) { throw }
                }
            } finally { $owner.Dispose() }
            # * A lost scheduler ACK must not make a second launch possible even in the same phase.
            [IO.File]::Open((Join-Path $snapshot 'reopen.once'), 'CreateNew', 'Write', 'None').Dispose()
        }
        $launch = @{}
        if ($state.PSObject.Properties['resume']) { $launch.LaunchId = $id }
        $started = Start-HarnessApp -ProcessOnly @launch
        Write-Field 'APP_PID' $started
    }
}
exit 0
