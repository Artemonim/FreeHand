#requires -Version 7.0
param([Parameter(Mandatory)][int]$Owner)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# * Match the executable's entry point. A quoted prompt, test selector or log path is not an active test run.
function Test-CiWorkload($Process) {
    if ($Process.Name -match '^py\.?test(?:-\d+(?:\.\d+)*)?\.exe$') { return $true }
    $python = $Process.Name -match '^(?:py|pythonw?(?:\d+(?:\.\d+)*)?)\.exe$'
    $shell = $Process.Name -in 'powershell.exe', 'pwsh.exe'
    $uv = $Process.Name -eq 'uv.exe'
    if (-not $python -and -not $shell -and -not $uv) { return $false }
    if (-not $Process.CommandLine) { throw 'Cannot classify a possible test process.' }
    $tail = $Process.CommandLine -replace '^\s*(?:"[^"]+"|\S+)\s*', ''
    if ($uv) {
        if ($tail -notmatch '^run\s+(?:--(?:no-sync|offline|locked|frozen|no-project)\s+)*(.+)$') { return $false }
        $tail = $Matches[1] -replace '^python(?:\.exe)?\s+', ''
    }
    if ($python -or $uv) {
        $tail = $tail -replace '^(?:(?:-[BIdsSuEOqv]+|-[WX]\s*\S+|-\d(?:\.\d+)?)\s+)*', ''
        if ($tail -match '^-m\s+"?(?:pytest|pytest\.__main__|py\.test)"?(?:\s|$)') { return $true }
        $script = '(?:py\.?test(?:-script\.py|\.exe)?|pytest[\\/]__main__\.py|ci\.py|tools[\\/]ci[\\/]build\.py)'
        return $tail -match ('^(?:"(?:[^"]*[\\/])?{0}"|(?:\S*[\\/])?{0})(?:\s|$)' -f $script)
    }
    $options = '^(?:(?:-NoProfile|-NonInteractive|-NoLogo|-NoExit|-noni|-nop|-ExecutionPolicy\s+\S+' +
        '|-WindowStyle\s+\S+)\s+)*'
    $tail = $tail -replace $options, ''
    if ($tail -match '^-(?:Command|c)\s+(.+)$') {
        # * A quoted command is a program, unlike a quoted path after -File.
        $tail = $Matches[1] -replace '^"(.*)"$', '$1'
        $tail = $tail -replace '^\s*&\s*', '' -replace '\\"', '"'
    } else {
        $tail = $tail -replace '^-(?:File|f)\s+', ''
    }
    $script = '(?:ci\.ps1|tools[\\/]ci[\\/]build\.ps1)'
    return $tail -match ('^(?:"(?:[^"]*[\\/])?{0}"|''(?:[^'']*[\\/])?{0}''|(?:\S*[\\/])?{0})(?:\s|$)' -f $script)
}

try {
    $processes = @{}
    $clients = @{}
    # * No command lines or identities leave this process, even on a CIM or classification failure.
    $properties = 'ProcessId', 'ParentProcessId', 'Name', 'CreationDate', 'CommandLine'
    foreach ($entry in Get-CimInstance Win32_Process -Property $properties) {
        $processes[[int]$entry.ProcessId] = $entry
        if ($entry.Name -eq 'ciq.exe') { $clients[[int]$entry.ParentProcessId] = $entry.CreationDate }
    }
    if (-not $processes.ContainsKey($Owner)) { throw 'Missing calibration process.' }
    $count = 0
    foreach ($entry in $processes.Values) {
        # * Waiting ci.ps1 launchers own a ciq client. An admitted build below it is independently visible.
        $id = [int]$entry.ProcessId
        if ($entry.Name -in 'pwsh.exe', 'powershell.exe' -and $clients.ContainsKey($id) -and
            $clients[$id] -ge $entry.CreationDate) { continue }
        $cursor = $entry
        while ($id -ne $Owner) {
            $parent = $processes[[int]$cursor.ParentProcessId]
            if (-not $parent -or $parent.ProcessId -le 0 -or $parent.CreationDate -gt $cursor.CreationDate) { break }
            $id = [int]$parent.ProcessId
            $cursor = $parent
        }
        if ($id -ne $Owner -and (Test-CiWorkload $entry)) { $count++ }
    }
    Write-Output $count
} catch {
    exit 1
}
