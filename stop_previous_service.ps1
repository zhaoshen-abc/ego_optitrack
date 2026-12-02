param([Parameter(Mandatory = $true)][string]$Root)

$ErrorActionPreference = 'Stop'
try {
    $expectedData = [IO.Path]::GetFullPath((Join-Path $Root 'data')).TrimEnd('\')
    $ports = @(8899, 8900, 8901, 8902)
    $listeners = @(Get-NetTCPConnection |
        Where-Object { $_.State -eq 'Listen' -and $_.LocalPort -in $ports })
    $targets = @{}
    foreach ($listener in $listeners) {
        $port = $listener.LocalPort
        $ownerId = $listener.OwningProcess
        if ($targets.ContainsKey($ownerId)) { continue }
        # Identify the project by its data root, not by the shared Python binary.
        $bootstrap = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/bootstrap" -TimeoutSec 5
        if (-not $bootstrap.data_dir) { throw "Port $port has no project identity; refusing to stop PID $ownerId." }
        $actualData = [IO.Path]::GetFullPath([string]$bootstrap.data_dir).TrimEnd('\')
        if ($actualData -ine $expectedData) {
            throw "Port $port belongs to $actualData, not $expectedData; refusing to stop PID $ownerId."
        }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId"
        if (-not $process -or $process.CommandLine -notmatch '\bapp\.server\b') {
            throw "PID $ownerId is not an app.server process; refusing to stop it."
        }
        $targets[$ownerId] = $process.CreationDate
    }
    foreach ($ownerId in $targets.Keys) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId"
        if (-not $process) { continue }
        if ($process.CreationDate -ne $targets[$ownerId]) {
            throw "PID $ownerId changed during restart; refusing to stop it."
        }
        Write-Output "Stopping previous Ego service PID $ownerId"
        Stop-Process -Id $ownerId -Force -ErrorAction Stop
        Wait-Process -Id $ownerId -Timeout 15 -ErrorAction SilentlyContinue
        if (Get-Process -Id $ownerId -ErrorAction SilentlyContinue) {
            throw "PID $ownerId did not exit."
        }
    }
    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        $remaining = @(Get-NetTCPConnection |
            Where-Object { $_.State -eq 'Listen' -and $_.LocalPort -in $ports })
        if ($remaining.Count -eq 0) {
            Write-Output 'Previous service stopped; HTTP ports released.'
            exit 0
        }
        Start-Sleep -Seconds 1
    }
    throw 'HTTP ports are still occupied; new service will not be started.'
} catch {
    Write-Output "Restart failed: $_"
    exit 1
}
