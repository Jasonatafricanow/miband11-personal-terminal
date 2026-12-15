param(
    [Parameter(Mandatory = $true)]
    [string]$NasUrl,
    [string]$Token = "",
    [int]$Interval = 60,
    [string]$TaskName = "MiBand11-PC-Presence"
)

$ErrorActionPreference = "Stop"
$scriptPath = Join-Path $PSScriptRoot "pc_presence_heartbeat.py"
if (-not (Test-Path $scriptPath)) {
    throw "Cannot find $scriptPath"
}

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $pyw) {
    $py = (Get-Command python.exe -ErrorAction Stop | Select-Object -First 1).Source
    $pyw = Join-Path (Split-Path $py) "pythonw.exe"
    if (-not (Test-Path $pyw)) { $pyw = $py }
}

$argList = "`"$scriptPath`" --nas-url `"$NasUrl`" --interval $Interval"
if ($Token) {
    $argList += " --token `"$Token`""
}

$action = New-ScheduledTaskAction -Execute $pyw -Argument $argList
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 2) -ExecutionTimeLimit (New-TimeSpan -Days 365)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed and started scheduled task '$TaskName' using $pyw"
