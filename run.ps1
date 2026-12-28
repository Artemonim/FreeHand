#requires -Version 7.0
<#
.SYNOPSIS
    Thin agent-facing entry point for build.ps1.

.DESCRIPTION
    Forwards the action to the builder and prints KEY=value lines. Default action is update.

.EXAMPLE
    pwsh -NoProfile -File .\run.ps1 status

.EXAMPLE
    pwsh -NoProfile -File .\run.ps1 update

.EXAMPLE
    pwsh -NoProfile -File .\run.ps1 update -SkipBuild

.PARAMETER Force
    Allow update to interrupt busy Desktop and daemon sessions. Unknown activity still blocks update.

.EXAMPLE
    pwsh -NoProfile -File .\run.ps1 update -Force

.EXAMPLE
    .\run.ps1 request-update -Target <reviewed-full-commit-sha> -Reviewed

.EXAMPLE
    .\run.ps1 update-status -Id <request-id>

.EXAMPLE
    .\run.ps1 cancel-update -Id <request-id>

.PARAMETER Reviewed
    Confirm operator approval and completed checks for this exact integration/next commit. See docs/update-handoff.md.

.PARAMETER AutoResume
    Request one visible Desktop follow-up: continue on success or report failure from a verified installation.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('status', 'update', 'build', 'autostart', 'request-update', 'update-status', 'cancel-update')]
    [string]$Action = 'update',
    [switch]$SkipBuild,
    [switch]$DryRun,
    [switch]$NoRestart,
    [switch]$Force,
    [string]$Target,
    [switch]$Reviewed,
    [switch]$AutoResume,
    [string]$Id
)

$ErrorActionPreference = 'Stop'
if ($PSBoundParameters.ContainsKey('AutoResume') -and $Action -ne 'request-update') {
    throw '-AutoResume requires request-update -Target <full reviewed SHA> -Reviewed.'
}
if ($Action -in 'request-update', 'update-status', 'cancel-update') {
    if (-not $IsWindows -or $Force -or $DryRun -or $SkipBuild -or $NoRestart) {
        throw 'Update handoff requires Windows and accepts no ordinary update switches.'
    }
    $options = @()
    if ($Action -eq 'request-update') {
        if (-not $Reviewed -or $Target -notmatch '\A[a-f0-9]{40}\z' -or $Id) {
            throw 'Use request-update -Target <full reviewed SHA> -Reviewed with explicit operator approval.'
        }
        $options = @('--target', $Target, '--reviewed')
        if ($AutoResume) { $options += '--auto-resume' }
    } else {
        if ($Reviewed -or $Target -or ($Id -and $Id -cnotmatch '\A[a-f0-9]{32}\z') -or
            ($Action -eq 'cancel-update' -and -not $Id)) { throw 'Expected a handoff request ID.' }
        if ($Id) { $options = @('--id', $Id) }
    }
    $python = uv python find --offline --no-project --system '>=3.12' 2>$null
    if ($LASTEXITCODE -ne 0 -or $python -isnot [string] -or -not [IO.Path]::IsPathFullyQualified($python)) {
        throw 'Update handoff requires a standalone Python 3.12+ installation with pythonw.exe.'
    }
    & $python -ISB (Join-Path $PSScriptRoot 'tools/update_handoff.py') ($Action.ToLowerInvariant()) @options
    exit $LASTEXITCODE
}
if ($PSBoundParameters.ContainsKey('Target') -or $PSBoundParameters.ContainsKey('Reviewed') -or
    $PSBoundParameters.ContainsKey('Id')) { throw 'Choose an explicit update handoff action.' }
$builder = Join-Path $PSScriptRoot 'build.ps1'
if (-not (Test-Path -LiteralPath $builder)) {
    [Console]::Out.WriteLine('STATUS=failed')
    [Console]::Out.WriteLine('REASON=build.ps1 is missing')
    exit 1
}
[Console]::Out.WriteLine(('RUNNER={0}' -f $builder))
[Console]::Out.WriteLine(('ACTION={0}' -f $Action))
$forward = @{
    Action    = $Action
    SkipBuild = $SkipBuild
    DryRun    = $DryRun
    NoRestart = $NoRestart
    Force     = $Force
}
& $builder @forward
exit $LASTEXITCODE
