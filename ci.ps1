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
        ($value -eq 0 -and $token -eq '-HeartbeatSec') -or
        ($token -eq '-TestWorkers' -and $value -gt 64)) {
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
Windows requires ciq.exe on PATH and a configured CIQD service.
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
  -TestWorkers N        Parallel test workers, 0..64. Omit for .ci.local.json or auto.
                        Explicit 0 forces auto and ignores the configured worker count.
  -HeartbeatSec N       Progress interval in seconds, positive (default 60)
  -StageTimeoutSec N    Stage limit in seconds (default 1800, 0 disables)
  -Help, -h, -?         Show this help

Exit codes: 0 passed (including warnings), 1 failed, 2 invalid arguments.
On Windows the ciq exit code is preserved, including queue errors 120-130.
Report: .ci_cache/report.json    Stage logs: .ci_cache/logs/
"@
    exit 0
}

function Read-CiLocalConfig([string]$Root) {
    $path = Join-Path $Root '.ci.local.json'
    try {
        $json = [IO.File]::ReadAllText($path)
        # * ConvertFrom-Json silently collapses duplicate keys, including escaped spellings.
        $document = [Text.Json.JsonDocument]::Parse($json)
        try {
            if ($document.RootElement.ValueKind -ne 'Object') { throw 'Expected a JSON object.' }
            $keys = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
            $numeric = @('test_workers', 'linux_test_workers', 'linux_cpus')
            $allowed = $numeric + @('schema_version', 'parallel_linux')
            $allowedSet = [Collections.Generic.HashSet[string]]::new([string[]]$allowed, [StringComparer]::Ordinal)
            foreach ($property in $document.RootElement.EnumerateObject()) {
                if (-not $allowedSet.Contains($property.Name)) { throw ('Unknown key: {0}' -f $property.Name) }
                if (-not $keys.Add($property.Name)) { throw ('Duplicate key: {0}' -f $property.Name) }
            }
        } finally {
            $document.Dispose()
        }
        $data = ConvertFrom-Json -InputObject $json -AsHashtable -NoEnumerate -ErrorAction Stop
        if ($data -isnot [Collections.IDictionary]) { throw 'Expected a JSON object.' }
        $v = $data['schema_version']
        if (($v -isnot [int] -and $v -isnot [long]) -or $v -ne 1) { throw 'schema_version must be integer 1.' }
        foreach ($key in $numeric) {
            if (-not $data.Contains($key)) { continue }
            $v = $data[$key]
            if (($v -isnot [int] -and $v -isnot [long]) -or $v -lt 1 -or $v -gt 64) {
                throw ('{0} must be an integer in 1..64.' -f $key)
            }
        }
        if ($data.Contains('parallel_linux') -and $data['parallel_linux'] -isnot [bool]) {
            throw 'parallel_linux must be a boolean.'
        }
        return $data
    } catch [IO.FileNotFoundException] {
        return [ordered]@{}
    } catch [IO.DirectoryNotFoundException] {
        return [ordered]@{}
    } catch {
        [Console]::Error.WriteLine(('Invalid .ci.local.json: {0}' -f $_.Exception.Message))
        exit 2
    }
}

$null = Read-CiLocalConfig -Root $PSScriptRoot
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
    $build = Join-Path $PSScriptRoot 'tools/ci/build.ps1'
    if ($IsWindows) {
        $ErrorActionPreference = 'Stop'
        $ciq = Get-Command ciq.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $ciq) {
            [Console]::Error.WriteLine('Windows CI requires ciq.exe. Install the CIQD client and add it to PATH.')
            exit 1
        }
        $profileName = if ($forward.ContainsKey('Fast')) { 'Fast' } else { 'Full' }
        # * Splat the separator as data so PowerShell preserves it for ciq.
        $queueArgs = @(
            'exec', '--project', 'freehand', '--root', $PSScriptRoot, '--label', $profileName, '--'
            'pwsh', '-NoProfile', '-NonInteractive', '-File', $build
            foreach ($flag in $switches + $numbers) {
                $key = $flag.Substring(1)
                if ($forward.ContainsKey($key)) {
                    $flag
                    if ($flag -in $numbers) { [string]$forward[$key] }
                }
            }
        )
        try {
            # * Queue and child failures are exit codes even in shells that promote native errors.
            $PSNativeCommandUseErrorActionPreference = $false
            & $ciq.Source @queueArgs
        } catch {
            [Console]::Error.WriteLine(('Cannot start ciq.exe. Check the CIQD install: {0}' -f $_.Exception.Message))
            exit 1
        }
    } else {
        & $build @forward
    }
} finally {
    # * Keep the caller's interactive shell independent of the CI environment.
    if (-not $originalEnvironment) { $env:UV_PROJECT_ENVIRONMENT = $originalEnvironment }
}
exit $LASTEXITCODE
