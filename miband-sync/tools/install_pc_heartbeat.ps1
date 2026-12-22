param(
    [Parameter(Mandatory = $true)]
    [string]$NasUrl,
    [string]$Token = "",
    [string]$TokenFile = "",
    [int]$Interval = 60,
    [string]$TaskName = "MiBand11-PC-Presence"
)

$ErrorActionPreference = "Stop"

# Reject quotes, backticks, whitespace, and control characters to prevent Task Scheduler argument injection
if ([string]::IsNullOrWhiteSpace($NasUrl) -or $NasUrl -match '["''`\x00-\x1F\x7F\s]') {
    throw "Invalid NasUrl: must be an http/https URL without quotes, spaces, or control characters."
}
$parsedUri = $null
if (-not [System.Uri]::TryCreate($NasUrl, [System.UriKind]::Absolute, [ref]$parsedUri) -or ($parsedUri.Scheme -notin @("http", "https"))) {
    throw "Invalid NasUrl: only http:// and https:// URLs are allowed."
}

if ([string]::IsNullOrWhiteSpace($TaskName) -or $TaskName -match '["''`\x00-\x1F\x7F]' -or $TaskName -notmatch '^[A-Za-z0-9 _.-]{1,128}$') {
    throw "Invalid TaskName: only alphanumeric, space, underscore, dot, and hyphen are allowed (max 128 chars)."
}

if ($Interval -lt 15 -or $Interval -gt 86400) {
    throw "Invalid Interval: must be between 15 and 86400 seconds."
}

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

$resolvedTokenFile = ""
if ($TokenFile) {
    if ($TokenFile -match '["''`\x00-\x1F\x7F]') {
        throw "Invalid TokenFile path: quotes and control characters are not allowed."
    }
    if (-not (Test-Path -LiteralPath $TokenFile)) {
        throw "TokenFile does not exist: $TokenFile"
    }
    $resolvedTokenFile = (Resolve-Path -LiteralPath $TokenFile).Path
} elseif ($Token) {
    if ($Token -match '[\x00-\x1F\x7F]') {
        throw "Invalid Token: control characters are not allowed."
    }
    $secretDir = Join-Path $env:LOCALAPPDATA "MiBand11"
    New-Item -ItemType Directory -Path $secretDir -Force | Out-Null
    $resolvedTokenFile = Join-Path $secretDir "presence_bearer_token.txt"
    [System.IO.File]::WriteAllText($resolvedTokenFile, $Token.Trim(), (New-Object System.Text.UTF8Encoding($false)))
    # Restrict permissions to current user only so no cleartext secret sits in Task Scheduler XML
    & icacls.exe $resolvedTokenFile /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
}

$argList = "`"$scriptPath`" --nas-url `"$NasUrl`" --interval $Interval"
if ($resolvedTokenFile) {
    $argList += " --bearer-token-file `"$resolvedTokenFile`""
}

$action = New-ScheduledTaskAction -Execute $pyw -Argument $argList
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 2) -ExecutionTimeLimit (New-TimeSpan -Days 365)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed and started scheduled task '$TaskName' using $pyw"
