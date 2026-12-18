#requires -Version 7.0

$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.Parent.FullName
$settings = Join-Path $root 'PSScriptAnalyzerSettings.psd1'
$files = @((Join-Path $root 'ci.ps1'), $settings)
$files += (Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.ps1' -File -Recurse).FullName
$module = Get-Module -ListAvailable PSScriptAnalyzer | Sort-Object Version -Descending | Select-Object -First 1
if (-not $module) {
    throw 'PSScriptAnalyzer is required. Install it in PowerShell 7 before running CI.'
}
Import-Module -Name $module.Path
Write-Output ('PSScriptAnalyzer {0}' -f $module.Version)
$failed = $false
foreach ($file in $files) {
    $errors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$errors)
    if ($errors) {
        $errors | Format-List Message, Extent
        $failed = $true
        continue
    }
    $findings = @(Invoke-ScriptAnalyzer -Path $file -Settings $settings -Severity Warning, Error)
    if ($findings.Count) {
        $findings | Format-List ScriptName, Line, Column, Severity, RuleName, Message
        $failed = $true
    }
}
if ($failed) { exit 1 }
Write-Output ('Checked {0} CI PowerShell files.' -f $files.Count)
