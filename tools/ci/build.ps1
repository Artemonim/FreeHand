#requires -Version 7.0
[CmdletBinding()]
param(
    [switch]$Fast,
    [switch]$SkipLaunch,
    [switch]$SkipBrowser,
    [switch]$SkipCoverage,
    [switch]$SkipSecurity,
    [switch]$SkipBuild,
    [switch]$NoCache,
    [switch]$ForceAll,
    [switch]$Clean,
    [ValidateRange(0, 64)][int]$TestWorkers = 0,
    [ValidateRange(1, [int]::MaxValue)][int]$HeartbeatSec = 60,
    [ValidateRange(0, [int]::MaxValue)][int]$StageTimeoutSec = 1800,
    [Parameter(DontShow)][string]$Calibration
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.Parent.FullName
$cache = Join-Path $root '.ci_cache'
# * Provisional defaults pending worker and Linux overlap calibration.
$CalibratedDefaultWorkers = 8
$script:CalibratedLinuxWorkers = 4
$script:CalibratedLinuxCpus = 4
$script:CalibratedParallelLinux = $false
$WorkerReservePhysGiB = 4.0
$WorkerReserveCommitGiB = 8.0
$WorkerBudgetGiB = 1.5

$calibrating = $PSBoundParameters.ContainsKey('Calibration')
$artifactRoot = $cache
if ($calibrating) {
    # * The driver owns admission. Only a fixed, space-free token crosses the Start-Process boundary.
    $wait = 0L
    if (-not $IsWindows -or -not $Fast -or -not $SkipLaunch -or -not $NoCache -or
        $TestWorkers -lt 2 -or $PSBoundParameters.Count -ne 5 -or -not $env:UV_PROJECT_ENVIRONMENT -or
        $env:CI_QUEUE_WAIT_MS -cnotmatch '\A[0-9]+\z' -or -not [long]::TryParse($env:CI_QUEUE_WAIT_MS, [ref]$wait) -or
        -not ($Calibration -cmatch '\Av1-[0-9a-f]{16}-([0-9a-f]{16})-(sharded|xdist-ord[01])\z')) {
        [Console]::Error.WriteLine('Invalid calibration attempt, flags or admission environment.')
        exit 2
    }
    $attempt = [ordered]@{
        schema_version = 1
        run_id = $Matches[1]
        mode = $Matches[2]
        timeout_stage = $null
        failure_stage = $null
        failure_code = $null
        inventory_sha256 = $null
        history_sha256 = $null
    }
    $artifactRoot = Join-Path $cache ('cal/{0}' -f $attempt.run_id)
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

$script:localConfig = Read-CiLocalConfig -Root $root
$requested = [int]$TestWorkers
$desktopMarker = 'desktop/node_modules/.ci-install.sha256'
$enforcer = Join-Path $root '.enforcer'
$runDir = '.ci_cache/temp/{0}' -f [guid]::NewGuid().ToString('N')
$work = Join-Path $root $runDir
$profileName = if ($Fast) { 'Fast' } else { 'Full' }
$flags = [ordered]@{
    Fast = [bool]$Fast
    SkipLaunch = [bool]$SkipLaunch
    SkipBrowser = [bool]$SkipBrowser
    SkipCoverage = [bool]$SkipCoverage
    SkipSecurity = [bool]$SkipSecurity
    SkipBuild = [bool]$SkipBuild
    NoCache = $NoCache -or $ForceAll
    ForceAll = [bool]$ForceAll
    Clean = [bool]$Clean
    TestWorkers = $requested
    HeartbeatSec = $HeartbeatSec
    StageTimeoutSec = $StageTimeoutSec
}

$cpuCount = [Environment]::ProcessorCount
$ramCap = 8
$memoryNote = ' (ram_cap fallback: non-Windows)'
if ($IsWindows) {
    try {
        $os = Get-CimInstance Win32_OperatingSystem -Property FreePhysicalMemory,FreeVirtualMemory -ErrorAction Stop
        if ($null -eq $os.FreePhysicalMemory -or $null -eq $os.FreeVirtualMemory) { throw 'Missing memory data' }
        $availPhys = [double]$os.FreePhysicalMemory * 1KB
        $availCommit = [double]$os.FreeVirtualMemory * 1KB
        $physCap = [math]::Floor(($availPhys - $WorkerReservePhysGiB * 1GB) / ($WorkerBudgetGiB * 1GB))
        $commitCap = [math]::Floor(($availCommit - $WorkerReserveCommitGiB * 1GB) / ($WorkerBudgetGiB * 1GB))
        $ramCap = [int][math]::Max(1, [math]::Min($physCap, $commitCap))
        $memoryNote = ''
    } catch {
        $memoryNote = ' (ram_cap fallback: CIM unavailable)'
    }
}
$explicitBound = $PSBoundParameters.ContainsKey('TestWorkers')
if ($explicitBound -and $requested -ge 1) {
    $selectedWorkers = $requested
    $source = 'cli'
    $reason = 'Explicit CLI -TestWorkers'
} elseif (-not $explicitBound -and $localConfig.Contains('test_workers')) {
    $selectedWorkers = [int]$localConfig['test_workers']
    $source = 'config'
    $reason = 'test_workers from .ci.local.json'
} else {
    $selectedWorkers = [int][math]::Max(1, [math]::Min($CalibratedDefaultWorkers, [math]::Min($cpuCount, $ramCap)))
    $source = 'default'
    $reason = if ($explicitBound) {
        'Explicit -TestWorkers 0 (auto default; config ignored)'
    } else {
        'Temporary default bounded by cpu_count and ram_cap'
    }
}
if ($selectedWorkers -gt $ramCap) { $reason += ' (above ram_cap)' }
$workersInfo = [ordered]@{
    requested = $requested
    selected = $selectedWorkers
    source = $source
    reason = $reason + $memoryNote
    cpu_count = $cpuCount
    ram_cap = $ramCap
}

# * Paths are Git-relative. Tests read contracts, assets and workflows throughout the tree.
# * Every key also covers the runner, dependency definitions and common CI configuration.
$common = '^(ci\.ps1$|tools/ci/|\.ci/config\.json$|pyproject\.toml$|uv\.lock$|\.gitignore$)'
$inputs = [ordered]@{
    'self-check' = '^(\.ci/|\.vscode/settings\.json$|PSScriptAnalyzerSettings\.psd1$|tests/test_local_ci\.py$)'
    'fmt' = '(^|/)(\.?ruff\.toml|pyproject\.toml)$|^tests/test_local_ci\.py$'
    'lint' = '^(src|tests|\.github/scripts)/.*\.py$'
    'line-limits' = '\.(py|js|ps1)$|^\.ci/line_limits_baseline\.json$'
    'compile' = '\.(py|js)$'
    'runtime-stdlib' = '^(src/freehand/runtime/|\.github/scripts/check_runtime\.py$)'
    'desktop' = '^(desktop/|tests/desktop_.*\.js$|src/freehand/|\.github/)'
    'test' = '.*'
    'coverage' = '.*'
    'browser' = '.*'
    'security' = '^(\.github/scripts/npm_audit\.py|desktop/package(-lock)?\.json|desktop/\.npmrc|\.npmrc)$'
    'build' = '^(src/|tests/|README|LICENSE|THIRD_PARTY_NOTICES|MANIFEST\.in|setup\.)'
    'launch' = '^src/'
}
$notApplicable = [ordered]@{
    'archive' = 'Release workflows publish Desktop and PyPI artifacts.'
    'e2e' = 'Real browser scenarios run in browser. Live-model tests are forbidden locally.'
    'workspace-policy' = 'No monorepo metadata. Workflow, version and brand tests run in test.'
    'target-size' = 'No package size budget. Build records artifact sizes.'
}
$stages = @($inputs.Keys) + @($notApplicable.Keys)
$started = [datetime]::UtcNow
$clock = [Diagnostics.Stopwatch]::StartNew()
$report = [ordered]@{
    schema_version = 1
    started_at_utc = $started.ToString('o')
    finished_at_utc = $null
    duration_ms = 0
    status = 'ok'
    profile = $profileName
    ci = [ordered]@{ passed = $false; full_scope = $false; flags = $flags; head = $null; dirty = $null }
    stages = [Collections.Generic.List[object]]::new()
    issues = [Collections.Generic.List[object]]::new()
    metrics = [ordered]@{}
}
if ($calibrating) {
    $stages = @('test')
    $report.profile = 'Calibration'
    $report.calibration = $attempt
}

function Get-SkipReason([string]$Name, [string]$Failure) {
    if ($Failure) { return 'not run: pipeline stopped after {0} fail' -f $Failure }
    if ($notApplicable.Contains($Name)) { return $notApplicable[$Name] }
    if ($Name -eq 'test' -and -not $Fast -and -not $SkipCoverage) { return 'Measured in coverage stage' }
    $flag = 'Skip{0}{1}' -f [char]::ToUpperInvariant($Name[0]), $Name.Substring(1)
    if ($flags.Contains($flag) -and $flags[$flag]) { return 'Skipped by -{0}' -f $flag }
    if ($Fast -and $Name -in @('coverage', 'browser', 'security', 'build')) { return 'Skipped by -Fast' }
}

function Initialize-CiStorage {
    if ($calibrating) {
        $null = [IO.Directory]::CreateDirectory($artifactRoot)
        $history = Join-Path $artifactRoot 'test_durations.json'
        foreach ($entry in [IO.Directory]::EnumerateFileSystemEntries($artifactRoot)) {
            if ($entry -cne $history -or -not [IO.File]::Exists($entry)) { throw 'Calibration directory is not fresh.' }
        }
        # * Exclusive creation also rejects a concurrent claimant between enumeration and reservation.
        [IO.File]::Open((Join-Path $artifactRoot 'test.log'), 'CreateNew', 'Write').Dispose()
        $null = [IO.Directory]::CreateDirectory($work)
        return
    }
    $null = [IO.Directory]::CreateDirectory($enforcer)
    $null = [IO.Directory]::CreateDirectory($cache)
    if ($Clean -or $ForceAll) {
        [IO.File]::Delete((Join-Path $cache 'psa_cache.json'))
        foreach ($name in @($inputs.Keys) + 'test-fast') {
            foreach ($extension in 'trusted', 'sha256', 'meta.json') {
                [IO.File]::Delete((Join-Path $cache ('{0}.{1}' -f $name, $extension)))
            }
        }
    }
    if ($Clean) {
        [IO.File]::Delete((Join-Path $cache 'desktop_modules.sha256'))
        [IO.File]::Delete((Join-Path $cache 'desktop_tree.sha256'))
        foreach ($name in 'logs', 'temp', 'coverage', 'dist', 'pycache') {
            $path = [IO.Path]::GetFullPath((Join-Path $cache $name))
            if ([IO.Path]::GetDirectoryName($path) -cne $cache) { throw 'Invalid CI cleanup path' }
            if ([IO.Directory]::Exists($path)) { Remove-Item -LiteralPath $path -Recurse -Force }
        }
    }
    $null = [IO.Directory]::CreateDirectory((Join-Path $cache 'logs'))
    $null = [IO.Directory]::CreateDirectory($work)
}

function Get-TextDigest([string]$Text) {
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
        return [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
}

function Get-StageKey([string]$Name) {
    $identity = [ordered]@{
        schema = $report.schema_version
        stage = $Name
        profile = $profileName
        tools = [ordered]@{}
    }
    foreach ($key in ($inventory.tools.Keys | Sort-Object)) { $identity.tools[$key] = $inventory.tools[$key] }
    if ($Name -in @('test', 'coverage', 'browser')) {
        if ($Name -eq 'browser' -and $IsWindows) {
            $identity.workers = 1
        } else {
            $identity.workers = $selectedWorkers
        }
        if ($IsWindows) { $identity.shell = $inventory.windows_test_inputs }
    }
    if ($Name -eq 'browser') { $identity.chrome = $inventory.chrome }
    if ($Name -eq 'security') {
        # * npm_audit.py checks the local date. Its exceptions can expire before the UTC cache rolls over.
        $now = [datetime]::UtcNow
        $identity.day = $now.ToString('yyyy-MM-dd', [cultureinfo]::InvariantCulture)
        $identity.npmDay = $now.ToLocalTime().ToString('yyyy-MM-dd', [cultureinfo]::InvariantCulture)
    }
    $source = [Text.StringBuilder]::new(($identity | ConvertTo-Json -Depth 8 -Compress))
    foreach ($entry in $inventory.files) {
        # * The npm tree, including both hidden files, is stage output even without a node_modules ignore rule.
        if ($entry[0] -clike 'desktop/node_modules/*') { continue }
        if ($entry[0] -match $common -or $entry[0] -match $inputs[$Name]) {
            $null = $source.Append([char]0).Append($entry[0]).Append([char]0).Append($entry[1])
        }
    }
    return Get-TextDigest $source.ToString()
}

function Test-StageOutput([string]$Name, $Result) {
    switch ($Name) {
        'desktop' {
            $desktop = Join-Path $root 'desktop'
            $stamp = Join-Path $cache 'desktop_modules.sha256'
            $marker = Join-Path $root $desktopMarker
            $lock = Join-Path $desktop 'package-lock.json'
            $digest = (Get-FileHash -LiteralPath $lock -Algorithm SHA256).Hash.ToLowerInvariant()
            foreach ($file in $stamp, $marker) {
                if (-not [IO.File]::Exists($file) -or [IO.File]::ReadAllText($file).Trim() -cne $digest) {
                    return $false
                }
            }
            $tree = Join-Path $desktop 'node_modules/.package-lock.json'
            $treeStamp = Join-Path $cache 'desktop_tree.sha256'
            if (-not [IO.File]::Exists($tree) -or -not [IO.File]::Exists($treeStamp)) { return $false }
            $treeDigest = (Get-FileHash -LiteralPath $tree -Algorithm SHA256).Hash.ToLowerInvariant()
            if ([IO.File]::ReadAllText($treeStamp).Trim() -cne $treeDigest) { return $false }

            # * A manually removed package leaves both the hidden lock and its digest intact.
            $json = [IO.File]::ReadAllText($tree)
            if (-not (Test-Json -Json $json)) { return $false }
            $manifest = $json | ConvertFrom-Json -AsHashtable -NoEnumerate
            if ($manifest -isnot [Collections.IDictionary] -or
                $manifest['packages'] -isnot [Collections.IDictionary]) { return $false }
            foreach ($package in $manifest['packages'].Keys) {
                if (-not $package) { continue }
                if ([IO.Path]::IsPathRooted($package) -or $package -match '(^|[\\/])\.\.([\\/]|$)' -or
                    -not (Test-Path -LiteralPath (Join-Path $desktop $package))) { return $false }
            }
            return $true
        }
        'coverage' {
            $file = Join-Path $cache 'coverage/coverage.json'
            if (-not [IO.File]::Exists($file)) { return $false }
            $data = [IO.File]::ReadAllText($file) | ConvertFrom-Json -AsHashtable
            return $data.totals.percent_covered -eq $Result.metrics.coverage.lines_percent
        }
        'build' {
            $packages = $Result.metrics.artifact_bytes
            if (-not ($packages.Keys -like '*.whl') -or -not ($packages.Keys -like '*.tar.gz')) { return $false }
            foreach ($file in $packages.Keys) {
                $path = Join-Path $cache ('dist/{0}' -f $file)
                if (-not [IO.File]::Exists($path) -or [IO.FileInfo]::new($path).Length -ne $packages[$file]) {
                    return $false
                }
            }
        }
        'launch' { return $inventory.cli }
        'browser' { return $null -ne $inventory.chrome }
    }
    return $true
}

function Assert-StageResult([string]$Name, $Result, [int]$Code) {
    if ($Result -isnot [Collections.IDictionary] -or $Result.name -isnot [string] -or $Result.name -cne $Name -or
        $Result.status -isnot [string] -or $Result.status -cnotin @('ok', 'warn', 'fail') -or
        $Code -ne [int]($Result.status -ceq 'fail') -or $Result.note -isnot [string] -or
        [string]::IsNullOrWhiteSpace($Result.note) -or $Result.details -isnot [Collections.IDictionary] -or
        $Result.metrics -isnot [Collections.IDictionary] -or $Result.issues -isnot [array]) {
        throw 'Missing or invalid stage result, or inconsistent exit code'
    }
    foreach ($issue in $Result.issues) {
        if ($issue.language -isnot [string] -or $issue.tool -isnot [string] -or $issue.rule -isnot [string] -or
            $issue['count'] -isnot [long] -or $issue['count'] -lt 1 -or
            ($issue.Contains('message') -and $issue.message -isnot [string])) { throw 'Invalid stage issue' }
    }
    if ($Name -eq 'coverage' -and $Result.status -ne 'fail' -and -not $Result.metrics.Contains('coverage')) {
        throw 'Missing coverage metrics'
    }
    if ($Result.metrics.Contains('coverage')) {
        $metric = $Result.metrics.coverage
        if ($metric.status -cne $Result.status -or $metric.lines_percent -isnot [ValueType] -or
            $metric.lines_percent -is [bool] -or $metric.lines_percent -lt 0 -or $metric.lines_percent -gt 100 -or
            ($metric.Keys | Where-Object { $_ -cnotin @('status', 'lines_percent') })) {
            throw 'Invalid coverage metrics'
        }
    }
    if ($Result.metrics.Contains('test_counts')) {
        foreach ($field in 'total', 'passed', 'failed', 'skipped') {
            $n = $Result.metrics.test_counts[$field]
            if ($n -isnot [long] -or $n -lt 0) { throw 'Invalid test counts' }
        }
    }
}

function Read-CachedStage([string]$Name, [string]$Key, [string]$Prefix, [bool]$RequireFullScope) {
    if ($flags.NoCache) { return }
    try {
        if (-not [IO.File]::Exists(('{0}.trusted' -f $Prefix))) { return }
        if ([IO.File]::ReadAllText(('{0}.sha256' -f $Prefix)) -cne $Key) { return }
        $meta = [IO.File]::ReadAllText(('{0}.meta.json' -f $Prefix))
        $trusted = [IO.File]::ReadAllText(('{0}.trusted' -f $Prefix))
        if ((Get-TextDigest ('{0}{1}' -f $Key, $meta)) -cne $trusted) { return }
        $result = $meta | ConvertFrom-Json -AsHashtable -NoEnumerate
        Assert-StageResult $Name $result 0
        if ($RequireFullScope -and $result.details['cache_scope'] -cne 'full') { return }
        if ($result.status -ceq 'ok' -and (Test-StageOutput $Name $result)) {
            $result.status = 'cached'
            return $result
        }
    } catch {
        # * A damaged or incomplete cache entry forces the real check.
        Write-Information ('[cache] {0} metadata or artifacts invalid, rerunning' -f $Name) -InformationAction Continue
    }
}

function Write-StageCache([string]$Prefix, [string]$Key, $Result) {
    # * Committing trust last binds replayed metrics to this particular input key and complete result.
    $meta = ConvertTo-Json -InputObject $Result -Depth 20 -Compress
    [IO.File]::WriteAllText(('{0}.sha256' -f $Prefix), $Key)
    [IO.File]::WriteAllText(('{0}.meta.json' -f $Prefix), $meta)
    [IO.File]::WriteAllText(('{0}.trusted' -f $Prefix), (Get-TextDigest ('{0}{1}' -f $Key, $meta)))
}

function Protect-CiText([string]$Text) {
    # * Registry errors and local HTTP failures can include userinfo, bearer tokens or query strings.
    $Text = $Text -replace '(?i)(https?://)[^/\s@]+@', '$1[redacted]@'
    $Text = $Text -replace '(?i)([?&](?:access_token|token|key|signature)=)[^\s&]+', '$1[redacted]'
    $Text = $Text -replace '(?i)(authorization:\s*(?:basic|bearer)\s+)\S+', '$1[redacted]'
    foreach ($value in $sensitiveValues) { $Text = $Text.Replace($value, '[redacted]') }
    return $Text
}

function Get-Snippet([string]$Line) {
    $line = (Protect-CiText $Line) -replace '[\x00-\x1f]', ' '
    if ($line.Length -gt 180) { return '{0}...' -f $line.Substring(0, 177) }
    return $line
}

function Write-Heartbeat([string]$Name, $Process, $Timer, [string[]]$Paths) {
    $last = Get-Item -LiteralPath $Paths | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
    $age = [math]::Max(0, [math]::Floor(([datetime]::UtcNow - $last.LastWriteTimeUtc).TotalSeconds))
    $line = Get-Content -LiteralPath $last.FullName -Tail 1 -Encoding utf8
    $format = "[heartbeat] {0} alive t+{1:00}:{2:mm\:ss} last-out={3}s pid={4} line='{5}'"
    $hours = [math]::Floor($Timer.Elapsed.TotalHours)
    $message = $format -f $Name, $hours, $Timer.Elapsed, $age, $Process.Id, (Get-Snippet $line)
    Write-Information $message -InformationAction Continue
}

function Stop-CiProcess {
    [CmdletBinding(SupportsShouldProcess)]
    param([Diagnostics.Process]$Process)
    if ($Process.HasExited -or -not $PSCmdlet.ShouldProcess($Process.Id, 'Stop CI process tree')) { return }
    if ($IsWindows) {
        $taskkill = Join-Path $env:SystemRoot 'System32/taskkill.exe'
        $arguments = @('/PID', [string]$Process.Id, '/T', '/F')
        Start-Process -FilePath $taskkill -ArgumentList $arguments -WindowStyle Hidden -Wait
    }
    # * Kill(true) also covers POSIX descendants and Windows if taskkill could not finish the tree.
    if (-not $Process.HasExited) { $Process.Kill($true) }
    $Process.WaitForExit()
}

function Invoke-CiProcess([string]$Name, [string[]]$Options, [string]$OutputName, $Timer) {
    $stdout = Join-Path $work ('{0}.out' -f $OutputName)
    $stderr = Join-Path $work ('{0}.err' -f $OutputName)
    $target = '{0}/{1}.json' -f $runDir, $OutputName
    # * Only controlled tokens enter Start-Process. Relative arguments are space-free even in a spaced checkout.
    $params = @{
        FilePath = (Get-Command uv -CommandType Application | Select-Object -First 1).Source
        WorkingDirectory = $root
        ArgumentList = @('run', '--no-sync', 'python', '-u', 'tools/ci/build.py') + $Options + @('--result', $target)
        RedirectStandardOutput = $stdout
        RedirectStandardError = $stderr
        PassThru = $true
    }
    if ($IsWindows) { $params.WindowStyle = 'Hidden' } else { $params.NoNewWindow = $true }
    $process = Start-Process @params
    try {
        $next = ([math]::Floor($Timer.Elapsed.TotalSeconds / $HeartbeatSec) + 1) * $HeartbeatSec
        while (-not $process.WaitForExit(200)) {
            $elapsed = $Timer.Elapsed.TotalSeconds
            if ($StageTimeoutSec -gt 0 -and $elapsed -ge $StageTimeoutSec) {
                if ($calibrating) { $attempt.timeout_stage = $OutputName }
                Stop-CiProcess $process
                throw 'timeout after {0}s' -f $StageTimeoutSec
            }
            if ($elapsed -ge $next) {
                Write-Heartbeat $Name $process $Timer @($stdout, $stderr)
                $next += $HeartbeatSec
            }
        }
        # * The unbounded overload drains the redirected streams after the process exits.
        $process.WaitForExit()
        $code = $process.ExitCode
    } finally {
        if (-not $process.HasExited) { Stop-CiProcess $process }
        $process.Dispose()
    }
    $path = Join-Path $root $target
    if (-not [IO.File]::Exists($path)) {
        throw 'Missing {0} result (exit {1}). Check prerequisites and the stage log.' -f $OutputName, $code
    }
    $json = [IO.File]::ReadAllText($path)
    if (-not (Test-Json -Json $json)) { throw 'Invalid stage JSON' }
    $result = $json | ConvertFrom-Json -AsHashtable -NoEnumerate
    if ($OutputName -eq 'inventory') {
        if ($code -ne 0 -or $result.tools -isnot [Collections.IDictionary] -or $result.files -isnot [array]) {
            throw 'Invalid tool or source inventory'
        }
    } else {
        Assert-StageResult $Name $result $code
    }
    return $result
}

function Read-CiSharedText([string]$Path) {
    # * Terminated descendants can still hold inherited output handles during teardown.
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $retry = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            $file = [IO.FileStream]::new($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
            try {
                $reader = [IO.StreamReader]::new($file, [Text.Encoding]::UTF8)
                try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
            } finally {
                $file.Dispose()
            }
        } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
            return $null
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($retry.ElapsedMilliseconds -ge 1000) { throw }
            Start-Sleep -Milliseconds 25
        }
    }
}

function Write-StageLog([string]$Name, [string]$Log, [string]$Note, [switch]$AllowPartial) {
    $readErrors = [Collections.Generic.List[string]]::new()
    $text = [Text.StringBuilder]::new()
    $sources = if ($Name -eq 'self-check') { @('inventory', $Name) } else { @($Name) }
    foreach ($source in $sources) {
        foreach ($stream in 'out', 'err') {
            $path = Join-Path $work ('{0}.{1}' -f $source, $stream)
            try {
                $content = Read-CiSharedText $path
                if ($null -ne $content) { $null = $text.AppendLine($content.TrimEnd()) }
            } catch {
                $message = '{0}.{1}: {2}' -f $source, $stream, $_.Exception.Message
                $readErrors.Add($message)
                $null = $text.AppendLine(('[unable to read {0}]' -f $message))
            }
        }
    }
    $null = $text.AppendLine($Note)
    $content = Protect-CiText $text.ToString()
    $retry = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Log))
            [IO.File]::WriteAllText($Log, $content)
            break
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($retry.ElapsedMilliseconds -ge 1000) { throw }
            Start-Sleep -Milliseconds 25
        }
    }
    if ($readErrors.Count -gt 0 -and -not $AllowPartial) {
        throw ('Unable to read stage output: {0}' -f ($readErrors -join '; '))
    }
}

function Get-Inventory($Timer) {
    $info = Invoke-CiProcess 'self-check' @('--inventory') 'inventory' $Timer
    $module = Get-Module -ListAvailable PSScriptAnalyzer | Sort-Object Version -Descending | Select-Object -First 1
    if (-not $module) {
        if ($calibrating) { $attempt.failure_code = 'missing_psscriptanalyzer' }
        throw 'Install PSScriptAnalyzer in PowerShell 7 before running CI.'
    }
    $info.tools.pwsh = $PSVersionTable.PSVersion.ToString()
    $info.tools.PSScriptAnalyzer = $module.Version.ToString()
    $report.metrics.tools = $info.tools
    $report.ci.head = $info.head
    $report.ci.dirty = $info.dirty
    $report.ci['tested_content_fingerprint'] = $info.tested_content_fingerprint
    if ($info.synchronized -isnot [bool] -or -not $info.synchronized) {
        if ($calibrating) {
            $attempt.failure_code = if ($info.synchronized -is [bool]) { 'environment_out_of_sync' } else {
                'invalid_inventory'
            }
        }
        throw @'
CI environment is out of sync. Run from the repository root in PowerShell:
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
uv sync --locked --extra dev --group ci --python 3.13
'@
    }
    return $info
}

function Invoke-CiStage([string]$Name, [string]$Log, $Timer) {
    $cacheName = if ($Name -eq 'test' -and $Fast) { 'test-fast' } else { $Name }
    $prefix = Join-Path $cache $cacheName
    $trust = '{0}.trusted' -f $prefix
    try {
        if ($Name -eq 'self-check') {
            Initialize-CiStorage
            $env:FREEHAND_HOME = Join-Path $work 'home'
            $null = [IO.Directory]::CreateDirectory($env:FREEHAND_HOME)
            $script:inventory = Get-Inventory $Timer
        }
        $key = Get-StageKey $Name
        $options = @('--stage', $Name, '--test-workers', [string]$selectedWorkers)
        if ($calibrating) {
            $options += @('--calibration', $Calibration)
        } else {
            $cached = Read-CachedStage $Name $key $prefix ($Name -in @('test', 'coverage'))
            if ($cached) { return $cached }
            [IO.File]::Delete($trust)
        }
        $result = Invoke-CiProcess $Name $options $Name $Timer
        Write-StageLog $Name $Log $result.note
        if (-not $calibrating -and $result.status -ceq 'ok') { Write-StageCache $prefix $key $result }
        return $result
    } catch {
        $note = Protect-CiText $_.Exception.Message
        try {
            if (-not $calibrating) { [IO.File]::Delete($trust) }
        } catch {
            [Console]::Error.WriteLine(('Unable to invalidate stamp: {0}' -f $_.Exception.Message))
        }
        try {
            Write-StageLog $Name $Log $note -AllowPartial
        } catch {
            [Console]::Error.WriteLine(('Unable to save log: {0}' -f $_.Exception.Message))
        }
        return @{
            status = 'fail'
            note = $note
            details = @{}
            metrics = @{}
            issues = @(@{ language = 'ci'; tool = $Name; rule = 'stage_failed'; count = 1; message = $note })
        }
    }
}

function Invoke-CiPipeline {
    $failure = ''
    if ($calibrating) {
        Initialize-CiStorage
        $inventoryLog = Join-Path $artifactRoot 'inventory.log'
        try {
            $env:FREEHAND_HOME = Join-Path $work 'home'
            $null = [IO.Directory]::CreateDirectory($env:FREEHAND_HOME)
            $script:inventory = Get-Inventory ([Diagnostics.Stopwatch]::StartNew())
            # * Unlike the stage key, this identity is comparable across worker counts and reveals no paths.
            $identity = @($inventory.files, $inventory.windows_test_inputs, $inventory.tools)
            $attempt.inventory_sha256 = Get-TextDigest (ConvertTo-Json -InputObject $identity -Depth 8 -Compress)
            $history = Join-Path $artifactRoot 'test_durations.json'
            $attempt.history_sha256 = if ([IO.File]::Exists($history)) {
                (Get-FileHash -LiteralPath $history -Algorithm SHA256).Hash.ToLowerInvariant()
            } else { $null }
            Write-StageLog 'inventory' $inventoryLog 'Inventory synchronized'
        } catch {
            $failure = 'inventory'
            $attempt.failure_stage = $failure
            if (-not $attempt.failure_code) { $attempt.failure_code = 'inventory_failed' }
            $report.status = 'fail'
            $note = Protect-CiText $_.Exception.Message
            $report.issues.Add(@{ language = 'ci'; tool = $failure; rule = 'stage_failed'; count = 1; message = $note })
            try {
                Write-StageLog $failure $inventoryLog $note -AllowPartial
            } catch {
                [Console]::Error.WriteLine(('Unable to save log: {0}' -f (Protect-CiText $_.Exception.Message)))
            }
            [Console]::Error.WriteLine($note)
        }
    }
    foreach ($name in $stages) {
        $skip = Get-SkipReason $name $failure
        $stage = [ordered]@{ name = $name; status = 'skip'; duration_ms = 0; note = $skip }
        if ($skip) {
            Write-Output ('[skip] {0} - {1}' -f $name, $skip)
        } else {
            $timer = [Diagnostics.Stopwatch]::StartNew()
            $path = '.ci_cache/logs/{0}_last.log' -f $name
            if ($calibrating) { $path = '.ci_cache/cal/{0}/test.log' -f $attempt.run_id }
            $log = Join-Path $root $path
            $result = Invoke-CiStage $name $log $timer
            $stage.duration_ms = $timer.ElapsedMilliseconds
            $stage.status = $result.status
            $stage.note = Protect-CiText $result.note
            $stage.details = $result.details
            foreach ($key in $result.metrics.Keys) { $report.metrics[$key] = $result.metrics[$key] }
            foreach ($issue in $result.issues) {
                if ($issue.Contains('message')) { $issue.message = Protect-CiText $issue.message }
                $report.issues.Add($issue)
            }
            $format = '[{0}] {1} {2}ms - {3} ({4})'
            Write-Output ($format -f $stage.status, $name, $stage.duration_ms, (Get-Snippet $stage.note), $path)
            if ($stage.status -eq 'fail') {
                $report.status = 'fail'
                $failure = $name
                if ($calibrating) {
                    $attempt.failure_stage = $name
                    $attempt.failure_code = 'stage_failed'
                }
                if ([IO.File]::Exists($log)) {
                    $lines = Select-String -LiteralPath $log -Pattern '^(FAILED |ERROR |npm audit: |E +)' |
                        Select-Object -First 6 -ExpandProperty Line
                    if (-not $lines) { $lines = Get-Content -LiteralPath $log -Tail 10 }
                    $lines | ForEach-Object {
                        [Console]::Error.WriteLine((Get-Snippet $_))
                    }
                }
            } elseif ($stage.status -eq 'warn') {
                $report.status = 'warn'
            }
        }
        $report.stages.Add($stage)
    }
}

function Enable-RepoGitHooksPath {
    if (Test-Path Env:GIT_DIR) { return }
    if (-not [IO.File]::Exists((Join-Path $root '.githooks/pre-commit'))) { return }
    try {
        $PSNativeCommandUseErrorActionPreference = $false
        $current = & git -C $root config --local --get core.hooksPath 2>$null
        if ($LASTEXITCODE -notin 0, 1) { throw 'Cannot read local core.hooksPath.' }
        if ($current -and $current -cnotin '.git/hooks', '.git\hooks') { return }
        & git -C $root config --local core.hooksPath .githooks 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'Cannot set local core.hooksPath.' }
    } catch {
        [Console]::Error.WriteLine(('Git hook setup skipped. {0}' -f (Protect-CiText $_.Exception.Message)))
    }
}

function Write-CiReport {
    $report.metrics['test_workers'] = $workersInfo
    # * Queue wait belongs to this invocation, even when every stage replays a cached result.
    $report.metrics.Remove('queue_wait_ms')
    $waitMs = 0L
    if ($IsWindows -and $env:CI_QUEUE_WAIT_MS -cmatch '\A[0-9]+\z' -and
        [long]::TryParse($env:CI_QUEUE_WAIT_MS, [ref]$waitMs)) {
        $report.metrics['queue_wait_ms'] = $waitMs
    }
    $report.finished_at_utc = [datetime]::UtcNow.ToString('o')
    $report.duration_ms = $clock.ElapsedMilliseconds
    $report.ci.passed = -not $calibrating -and $report.status -ne 'fail'
    $report.ci['full_scope'] = (
        -not $Fast -and $report.ci.passed -and -not $SkipCoverage -and
        -not $SkipBrowser -and -not $SkipSecurity -and -not $SkipBuild
    )
    foreach ($field in 'schema_version', 'started_at_utc', 'finished_at_utc', 'duration_ms', 'status',
        'stages', 'issues', 'metrics', 'profile', 'ci') {
        if (-not $report.Contains($field)) { throw 'Missing report field: {0}' -f $field }
    }
    if ($report.status -cnotin @('ok', 'warn', 'fail') -or $report.stages.Count -ne $stages.Count) {
        throw 'Invalid report status or stage count'
    }
    for ($i = 0; $i -lt $stages.Count; $i++) {
        $entry = $report.stages[$i]
        if ($entry.name -cne $stages[$i] -or $entry.status -cnotin @('ok', 'warn', 'fail', 'cached', 'skip') -or
            $entry.duration_ms -lt 0 -or [string]::IsNullOrWhiteSpace($entry.note)) {
            throw 'Invalid report entry for {0}' -f $stages[$i]
        }
    }
    $json = ConvertTo-Json -InputObject $report -Depth 24
    if (-not (Test-Json -Json $json)) { throw 'Cannot serialize CI report' }
    $tempReport = Join-Path $artifactRoot ('.report.{0}.tmp' -f [guid]::NewGuid().ToString('N'))
    [IO.File]::WriteAllText($tempReport, $json)
    [IO.File]::Move($tempReport, (Join-Path $artifactRoot 'report.json'), (-not $calibrating))
    if ($calibrating) {
        Write-Output ('Calibration {0} {1} in {2}ms' -f $attempt.run_id, $report.status, $report.duration_ms)
        return
    }
    [IO.File]::WriteAllText((Join-Path $enforcer 'Enforcer_last_check.log'), $json)
    $coverage = if ($report.metrics.Contains('coverage')) {
        '{0:F2}%' -f $report.metrics.coverage.lines_percent
    } else { 'n/a' }
    $summary = ($report.stages | ForEach-Object { '{0}={1}' -f $_.name, $_.status }) -join ','
    $format = '{0} | {1} | {2} | duration_ms={3} | issues={4} | coverage={5} | stages={6}'
    $line = $format -f $report.finished_at_utc, $profileName, $report.status, $report.duration_ms,
        $report.issues.Count, $coverage, $summary
    [IO.File]::AppendAllText((Join-Path $enforcer 'Enforcer_stats.log'), $line + [Environment]::NewLine)
    Write-Output ('{0} {1} in {2}ms - .ci_cache/report.json' -f $profileName, $report.status, $report.duration_ms)
}

$previousHome = $env:FREEHAND_HOME
$sensitiveValues = @(
    Get-ChildItem Env: | Where-Object {
        $_.Name -match '(TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY)$' -and $_.Value.Length -ge 8
    } | ForEach-Object { $_.Value }
)
$exitCode = 1
try {
    Enable-RepoGitHooksPath
    Invoke-CiPipeline
    Write-CiReport
    if ($report.ci.passed -or ($calibrating -and $report.status -ceq 'ok')) { $exitCode = 0 }
} catch {
    [Console]::Error.WriteLine(('CI failed: {0}' -f (Protect-CiText $_.Exception.Message)))
} finally {
    $env:FREEHAND_HOME = $previousHome
    if ([IO.Directory]::Exists($work) -and [IO.Path]::GetDirectoryName($work) -ceq (Join-Path $cache 'temp')) {
        Remove-Item -LiteralPath $work -Recurse -Force
    }
}
exit $exitCode
