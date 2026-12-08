# stop_recovery_backend.ps1
# Stops only the PID recorded in recovery_backend.json after verifying
# start time and command line match. Never touches other PIDs.

$statusFile = "C:\ZeroPoint\logs\recovery_backend.json"

if (-not (Test-Path $statusFile)) {
    Write-Output "STATUS_FILE_NOT_FOUND: No recovery_backend.json. Nothing to stop."
    exit 0
}

try {
    $status = Get-Content -LiteralPath $statusFile -Raw -ErrorAction Stop |
        ConvertFrom-Json -ErrorAction Stop
    $targetPid = 0
    if (-not [int]::TryParse([string]$status.PID, [ref]$targetPid) -or $targetPid -le 0) {
        throw 'Invalid recorded PID.'
    }
    if ($status.StartTime -is [datetime]) {
        $expectedStartTime = $status.StartTime.ToUniversalTime()
    } else {
        $expectedStartTime = [datetimeoffset]::Parse(
            [string]$status.StartTime, [Globalization.CultureInfo]::InvariantCulture).UtcDateTime
    }
} catch {
    Write-Error 'INVALID_STATUS: Recovery status is unreadable or invalid. No process was stopped.'
    exit 1
}

$target = $null
try {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid" -ErrorAction Stop
    if (-not $proc) {
        Write-Output "PROCESS_NOT_FOUND: PID $targetPid is not running. Already stopped."
        exit 0
    }

    $target = [Diagnostics.Process]::GetProcessById($targetPid)
    # Hold a handle to the verified process so PID reuse cannot redirect the stop.
    $null = $target.Handle
    $actualStartTime = $target.StartTime.ToUniversalTime()
    $cimStartTime = $proc.CreationDate.ToUniversalTime()
    if ([math]::Abs(($actualStartTime - $expectedStartTime).TotalSeconds) -gt 30 -or
        [math]::Abs(($actualStartTime - $cimStartTime).TotalMilliseconds) -gt 1) {
        Write-Error "START_TIME_MISMATCH: PID $targetPid failed the recovery start-time check."
        exit 1
    }

    if ($proc.CommandLine -notmatch '(?i)(?:^|\s)-m\s+zeropoint\.server(?:\s|$)|(?:^|[\s\\"])zeropoint_mcp_main\.py(?:[\s"]|$)') {
        Write-Error "NOT_ZEROPOINT: PID $targetPid did not identify a ZeroPoint server."
        exit 1
    }

    $target.Kill()
    if (-not $target.WaitForExit(5000)) {
        Write-Error "STOP_TIMEOUT: PID $targetPid did not exit within five seconds."
        exit 1
    }
    Write-Output "STOPPED: PID $targetPid exited."
} catch {
    Write-Error "STOP_UNVERIFIED: Could not verify or stop PID $targetPid."
    exit 1
} finally {
    if ($target) { $target.Dispose() }
}
