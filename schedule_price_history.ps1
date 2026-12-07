param(
    [ValidatePattern('^(?:[01]\d|2[0-3]):[0-5]\d$')]
    [string]$Time = '02:15',
    [string]$TaskName = 'PriceMind AI Daily Price History'
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonPath = Join-Path $ProjectRoot 'venv\Scripts\python.exe'
$CommandPath = Join-Path $ProjectRoot 'run_daily_price_pipeline.py'

if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Project virtualenv Python was not found at $PythonPath"
}
if (-not (Test-Path -LiteralPath $CommandPath -PathType Leaf)) {
    throw "Daily price pipeline command was not found at $CommandPath"
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonPath `
    -Argument ('"{0}"' -f $CommandPath) `
    -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::ParseExact($Time, 'HH:mm', $null))
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description 'Collect DataBlue price history and generate eligible forecasts once daily.' `
    -Force | Out-Null

Write-Output "Registered '$TaskName' to run daily at $Time using $PythonPath."
