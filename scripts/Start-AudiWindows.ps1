# Windows PowerShell 5.1 and PowerShell 7
[CmdletBinding()]
param(
    [ValidateSet('Foreground', 'Background', 'Stop', 'EnableAutostart', 'DisableAutostart')]
    [string]$Mode = 'Foreground',
    [ValidateRange(1, 65535)] [int]$Port = 8080,
    [string]$DataDir,
    [ValidatePattern('^https://[a-zA-Z0-9][a-zA-Z0-9.-]*\.ts\.net/?$')]
    [string]$HttpsOrigin,
    [switch]$Simulate
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not $DataDir) {
    $DataDir = if ($Simulate) { Join-Path $root '.private-simulation' } else { Join-Path $root '.private' }
}
$DataDir = [IO.Path]::GetFullPath($DataDir)
if ($DataDir.Contains('"')) { throw 'Invalid data directory.' }

# Separate scheduled tasks by Windows user and data directory.
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("$($identity.User.Value)|$($DataDir.ToLowerInvariant())"))
} finally { $sha.Dispose() }
$taskName = 'AudiCampermode-' + [BitConverter]::ToString($digest, 0, 12).Replace('-', '')

if ($Mode -eq 'DisableAutostart') {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    return
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Run Install-AudiWindows.ps1 first.'
}
if ($Mode -eq 'Stop') {
    & $python -X utf8 -m audi_campermode --data-dir $DataDir windows-stop
    if ($LASTEXITCODE -ne 0) { throw 'Graceful shutdown was not confirmed.' }
    return
}

$cliArgs = @('-X', 'utf8', '-m', 'audi_campermode', '--data-dir', $DataDir,
             'serve', '--host', '127.0.0.1', '--port', "$Port")
if ($HttpsOrigin) { $cliArgs += @('--https-origin', $HttpsOrigin.TrimEnd('/')) }
if ($Simulate) { $cliArgs += '--simulate' }

if ($Mode -eq 'Foreground') {
    & $python @cliArgs
    if ($LASTEXITCODE -ne 0) { throw "Audi Campermode exited with code $LASTEXITCODE." }
    return
}

# Windows splits a command line at whitespace. Escape trailing backslashes within quotes.
$argumentLine = ($cliArgs | ForEach-Object { '"' + ($_ -replace '(\\+)$', '$1$1') + '"' }) -join ' '
if ($Mode -eq 'EnableAutostart') {
    $pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
    $settingsArgs = @{
        ExecutionTimeLimit = [TimeSpan]::Zero
        MultipleInstances = 'IgnoreNew'
        AllowStartIfOnBatteries = $true
        DontStopIfGoingOnBatteries = $true
    }
    $taskArgs = @{
        TaskName = $taskName
        Action = New-ScheduledTaskAction -Execute $pythonw -Argument $argumentLine -WorkingDirectory $root
        Trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
        Principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
        Settings = New-ScheduledTaskSettingsSet @settingsArgs
    }
    Register-ScheduledTask @taskArgs -Force | Out-Null
    Write-Output "Registered $taskName. It starts on the next Windows sign-in."
    return
}

$process = Start-Process -FilePath $python -ArgumentList $argumentLine -WorkingDirectory $root -WindowStyle Hidden -PassThru
$deadline = [DateTime]::UtcNow.AddSeconds(20)
do {
    if ($process.WaitForExit(250)) {
        throw "Audi Campermode exited with code $($process.ExitCode). Run Foreground to see the error."
    }
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2
    } catch { continue }
    if ($health -and -not $process.WaitForExit(500)) {
        Write-Output "Audi Campermode PID $($process.Id) is listening on http://localhost:$Port/."
        return
    }
} while ([DateTime]::UtcNow -lt $deadline)
throw 'Startup was not confirmed. Check the listener and use Stop for graceful shutdown.'
