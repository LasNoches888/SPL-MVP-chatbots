param(
    [switch]$NoBrowser,
    [string]$MiniCpmModel = '',
    [string]$MiniCpmServer = ''
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath $PSScriptRoot).Path.Trim()
$state = Join-Path $repo 'work\agent-demo'
New-Item -ItemType Directory -Force -Path $state, (Join-Path $state 'runtime'), (Join-Path $state 'journals') | Out-Null
$python = Join-Path $repo '.venv\Scripts\python.exe'
$ssh = (Get-Command ssh.exe).Source
$sshOptions = @('-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=5')
$vm = 'zabuser@192.168.111.131'

function Test-Port([int]$Port) {
    $client = New-Object Net.Sockets.TcpClient
    try { $task = $client.ConnectAsync('127.0.0.1', $Port); return ($task.Wait(1200) -and $client.Connected) }
    catch { return $false } finally { $client.Dispose() }
}
function Wait-Port([int]$Port, [int]$Seconds = 45) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) { if (Test-Port $Port) { return $true }; Start-Sleep -Seconds 1 }
    return $false
}
function Start-Detached([string]$CommandLine) {
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $CommandLine }
    if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create failed: $($r.ReturnValue)" }
    return $r.ProcessId
}

if (-not (Test-Port 58443)) { throw 'SPL core tunnel is not running. Start start-demo.ps1 first.' }
if (-not (Test-Port 58083)) {
    $llama = if ($MiniCpmServer) { $MiniCpmServer } else { Join-Path $repo '..\qwen-smoke\llama-server.exe' }
    $model = if ($MiniCpmModel) { $MiniCpmModel } else { Join-Path $state 'models\minicpm\MiniCPM5-1B-Agent-v4-Q8_0.gguf' }
    $log = Join-Path $state 'minicpm-server.log'
    $bat = Join-Path $state 'start-minicpm-model.cmd'
    $line = '"' + $llama + '" -m "' + $model + '" --host 127.0.0.1 --port 58083 --alias minicpm5-agent --ctx-size 4096 --threads 8 -ngl 0 --no-webui > "' + $log + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 58083 90)) { throw 'MiniCPM model server did not start' }
}
if (-not (Test-Port 8091)) {
    $bat = Join-Path $state 'start-minicpm-ui.cmd'
    $line = 'set PYTHONPATH=' + $repo + '&& set SPL_RUNTIME=' + (Join-Path $state 'runtime') + '&& "' + $python + '" -m uvicorn services.agent_demo.minicpm_app:app --host 127.0.0.1 --port 8091 > "' + (Join-Path $state 'minicpm-ui.log') + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', ('cd /d "' + $repo.Trim() + '"'), $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 8091 60)) { throw 'MiniCPM UI did not start' }
}
if (-not (Test-Port 8092)) {
    $bat = Join-Path $state 'start-analyst-ui.cmd'
    $line = 'set PYTHONPATH=' + $repo + '&& set SPL_RUNTIME=' + (Join-Path $state 'runtime') + '&& set SPL_PROFILE_ID=vm-profile-analyst&& "' + $python + '" -m uvicorn services.agent_demo.analyst_app:app --host 127.0.0.1 --port 8092 > "' + (Join-Path $state 'analyst-ui.log') + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', ('cd /d "' + $repo.Trim() + '"'), $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 8092 60)) { throw 'analyst-buddy UI did not start' }
}
Write-Host 'MiniCPM5-1B-Agent : http://localhost:8091' -ForegroundColor Green
Write-Host 'analyst-buddy      : http://localhost:8092' -ForegroundColor Green
Write-Host 'SPL Control Desk   : https://localhost:58443/login' -ForegroundColor Green
if (-not $NoBrowser) { Start-Process 'http://localhost:8091'; Start-Process 'http://localhost:8092' }
