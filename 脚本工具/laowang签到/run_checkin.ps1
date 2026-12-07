param(
    [switch]$NoDelay,
    [int]$MaxDelaySeconds = 1800
)

$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ScriptDir

$LogFile = Join-Path $ScriptDir "checkin.log"
$PythonExe = Join-Path $ScriptDir ".venv\Scripts\python.exe"
$CheckinPy = Join-Path $ScriptDir "checkin.py"
$ConfigYaml = Join-Path $ScriptDir "config.yaml"

function Write-Log {
    param([string]$Message)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$ts] $Message"
    $line | Out-File -FilePath $LogFile -Append -Encoding utf8
}

if (-not $NoDelay -and $MaxDelaySeconds -gt 0) {
    $delay = Get-Random -Minimum 0 -Maximum $MaxDelaySeconds
    Write-Log "Waiting ${delay}s before running checkin..."
    Start-Sleep -Seconds $delay
}

Write-Log "Starting checkin.py..."
& $PythonExe $CheckinPy --config $ConfigYaml -v *>> $LogFile
$rc = $LASTEXITCODE
Write-Log "checkin.py exited with code $rc"
exit $rc
