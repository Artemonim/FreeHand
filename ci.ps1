#requires -Version 7.0

# * Exact tokens prevent PowerShell from binding the harness flag -Force to -ForceAll.
$switches = @(
    '-Fast', '-SkipLaunch', '-SkipBrowser', '-SkipCoverage', '-SkipSecurity', '-SkipBuild',
    '-NoCache', '-ForceAll', '-Clean'
)
$numbers = @('-TestWorkers', '-HeartbeatSec', '-StageTimeoutSec')
$forward = @{}
$showHelp = $false
for ($i = 0; $i -lt $args.Count; $i++) {
    $token = [string]$args[$i]
    if ($token -in @('-Help', '-h', '-?')) {
        $showHelp = $true
        continue
    }
    if ($token -notin ($switches + $numbers) -or $forward.ContainsKey($token.Substring(1))) {
        [Console]::Error.WriteLine('Unknown, positional or duplicate argument. See .\ci.ps1 -Help.')
        exit 2
    }
    $name = $token.Substring(1)
    if ($token -in $switches) {
        $forward[$name] = $true
        continue
    }
    $i++
    $value = 0
    if ($i -ge $args.Count -or [string]$args[$i] -cnotmatch '\A[0-9]+\z' -or
        -not [int]::TryParse([string]$args[$i], [ref]$value) -or
        ($value -eq 0 -and $token -ne '-StageTimeoutSec') -or
        ($token -eq '-TestWorkers' -and $value -gt 16)) {
        [Console]::Error.WriteLine(('Missing or invalid integer for {0}. See .\ci.ps1 -Help.' -f $token))
        exit 2
    }
    $forward[$name] = $value
}

$setup = @'
Setup:
  $env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
  uv sync --locked --extra dev --group ci --python 3.13
'@
if ($showHelp) {
    @"
Usage: .\ci.ps1 [options]    Run FreeHand local CI (Full by default).
$setup

  -Fast                 Skip coverage, browser, security and package build
  -SkipLaunch           Skip the isolated CLI smoke check
  -SkipBrowser          Skip the required Chrome tests
  -SkipCoverage         Skip coverage measurement
  -SkipSecurity         Skip npm and Python dependency audits
  -SkipBuild            Skip the Python wheel and source distribution
  -NoCache              Ignore hits and refresh successful checks
  -ForceAll             Clear stage stamps and imply -NoCache
  -Clean                Clear CI-owned cache data before running, preserving Enforcer history
  -TestWorkers N        Parallel test shards, 1..16 (default 3)
  -HeartbeatSec N       Progress interval in seconds, positive (default 60)
  -StageTimeoutSec N    Stage limit in seconds (default 1800, 0 disables)
  -Help, -h, -?         Show this help

Exit codes: 0 passed (including warnings), 1 failed, 2 invalid arguments.
Report: .ci_cache/report.json    Stage logs: .ci_cache/logs/
"@
    exit 0
}

$originalEnvironment = $env:UV_PROJECT_ENVIRONMENT
$ciEnvironment = if ($originalEnvironment) {
    # * uv resolves relative project environments from the workspace root, even when CI is invoked elsewhere.
    [IO.Path]::GetFullPath($originalEnvironment, $PSScriptRoot)
} else {
    Join-Path $PSScriptRoot '.ci_cache/venv313'
}
$python = if ($IsWindows) { 'Scripts/python.exe' } else { 'bin/python' }
$interpreter = [IO.Path]::Combine($ciEnvironment, $python)
if (-not (Test-Path -LiteralPath $interpreter -PathType Leaf)) {
    [Console]::Error.WriteLine(('Local CI interpreter is missing at {0}.' -f $interpreter))
    [Console]::Error.WriteLine('Set UV_PROJECT_ENVIRONMENT to a valid environment or run these commands from the root.')
    [Console]::Error.WriteLine($setup)
    exit 1
}
if (-not $originalEnvironment) {
    $env:UV_PROJECT_ENVIRONMENT = $ciEnvironment
}

try {
    & (Join-Path $PSScriptRoot 'tools/ci/build.ps1') @forward
} finally {
    # * Keep the caller's interactive shell independent of the CI environment.
    if (-not $originalEnvironment) { $env:UV_PROJECT_ENVIRONMENT = $originalEnvironment }
}
exit $LASTEXITCODE
