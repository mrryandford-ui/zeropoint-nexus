# start_recovery_backend.ps1
# Narrow recovery backend launcher - filesystem + webtools only
# Binds to 127.0.0.1:8765 only. Never prints secrets.

# Set working directory
Set-Location C:\ZeroPoint

# --- Refuse to start if TCP 8765 is already listening ---
$existingListener = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
if ($existingListener) {
    $addr = $existingListener.LocalAddress.ToString()
    $ownPid = $existingListener.OwningProcess
    Write-Error "BLOCKED: TCP 8765 is already listening on $addr (PID $ownPid). Aborting startup to avoid port conflict."
    exit 1
}

# --- Refuse if config enables unsafe tools (adb/android/camnet/dev/powershell) ---
$configPath = "C:\ZeroPoint\config\mcp_server_config.recovery.20261113-181624-153064.yaml"
if (-not (Test-Path $configPath)) {
    Write-Error "BLOCKED: Recovery config not found at $configPath. Aborting."
    exit 1
}
$configContent = Get-Content $configPath -Raw
$unsafePattern = '(?i)\b(adb|android|camnet|powershell_tool|shell_execute|dev_execute)\b'
if ($configContent -match $unsafePattern) {
    Write-Error "BLOCKED: Recovery config enables unsafe tools. Aborting startup."
    exit 1
}

# --- Load MCP_AUTH_TOKEN from config\.env into THIS PROCESS ENV ONLY ---
# Never printed, never on a command line, never written to disk.
# Read the .env file directly in PowerShell so the token is available
# to the server child process via inherited environment.
$envPath = "C:\ZeroPoint\config\.env"
$mcpAuthToken = $null
if (Test-Path $envPath) {
    $lines = Get-Content $envPath
    foreach ($l in $lines) {
        if ($l -match '^MCP_AUTH_TOKEN=(.*)$') {
            $mcpAuthToken = $Matches[1]
            break
        }
    }
}
if (-not $mcpAuthToken) {
    Write-Error "BLOCKED: MCP_AUTH_TOKEN not found in config\.env. Aborting."
    exit 1
}

# Set both MCP_AUTH_TOKEN and ZP_MCP_TOKEN in this process environment only
[Environment]::SetEnvironmentVariable('MCP_AUTH_TOKEN', $mcpAuthToken, 'Process')
[Environment]::SetEnvironmentVariable('ZP_MCP_TOKEN', $mcpAuthToken, 'Process')

# --- Compute config SHA256 ---
$configSha = (Get-FileHash $configPath -Algorithm SHA256).Hash

# --- Start the server ---
$dateStamp = Get-Date -Format 'yyyyMMdd'
$logFile = "C:\ZeroPoint\logs\recovery_backend_$dateStamp.log"
$statusFile = "C:\ZeroPoint\logs\recovery_backend.json"

# Redaction pattern for token-like strings in output
$redactPattern = '(?i)\b(MCP_AUTH_TOKEN|ZP_MCP_TOKEN|Authorization|Bearer|token)\s*[:=]\s*\S+'

$pyExe = "C:\ZeroPoint\.venv\Scripts\python.exe"
$args = @("-m", "zeropoint.server", "--config", $configPath, "--host", "127.0.0.1", "--port", "8765")
$argsString = ($args -join ' ')

# Use .NET Process class for direct output capture with redaction
$pyProcess = New-Object System.Diagnostics.Process
$pyProcess.StartInfo.FileName = $pyExe
$pyProcess.StartInfo.Arguments = $argsString
$pyProcess.StartInfo.UseShellExecute = $false
$pyProcess.StartInfo.RedirectStandardOutput = $true
$pyProcess.StartInfo.RedirectStandardError = $true
$pyProcess.StartInfo.CreateNoWindow = $true
$pyProcess.StartInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new()
$pyProcess.StartInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new()
$null = $pyProcess.Start()

$backendPid = $pyProcess.Id
$startTime = $pyProcess.StartTime.ToUniversalTime()

# Write status file so stop/status scripts can find the process
$status = @{
    PID         = $backendPid
    StartTime   = $startTime.ToString("o")
    ConfigSha256= $configSha
    BindAddress = "127.0.0.1:8765"
}
$status | ConvertTo-Json -Depth 5 | Set-Content $statusFile

# Keep a pending read on both streams so an idle stream cannot block the other.
$readers = @($pyProcess.StandardOutput, $pyProcess.StandardError)
$pending = @($readers | ForEach-Object { $_.ReadLineAsync() })
while ($pending.Count) {
    $index = [Threading.Tasks.Task]::WaitAny([Threading.Tasks.Task[]]$pending)
    $line = $pending[$index].GetAwaiter().GetResult()
    if ($null -eq $line) {
        $readers = @($readers | Where-Object { $_ -ne $readers[$index] })
        $pending = @($pending | Where-Object { $_ -ne $pending[$index] })
        continue
    }

    $redacted = $line.Replace($mcpAuthToken, 'REDACTED') -replace $redactPattern, '${1}=REDACTED'
    Add-Content -LiteralPath $logFile -Value $redacted
    $pending[$index] = $readers[$index].ReadLineAsync()
}

$pyProcess.WaitForExit()
exit $pyProcess.ExitCode
