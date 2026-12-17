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
