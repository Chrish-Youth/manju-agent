param([Parameter(ValueFromRemainingArguments = $true)][string[]]$AgentArgs)
$env:PYTHONUTF8 = '1'
$AgentPython = Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $AgentPython)) {
    $AgentPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
}
if (-not (Test-Path -LiteralPath $AgentPython)) {
    $AgentPython = (Get-Command python -ErrorAction Stop).Source
}
if (-not $AgentArgs) { $AgentArgs = @('doctor') }
Push-Location $PSScriptRoot
try { & $AgentPython -m manju_agent @AgentArgs; $AgentExitCode = $LASTEXITCODE }
finally { Pop-Location }
exit $AgentExitCode
