param(
    [switch]$NoBrowser,
    [string]$ModelServer = '',
    [string]$ModelPath = '',
    [string]$ModelRepo = 'Qwen/Qwen2.5-1.5B-Instruct-GGUF',
    [string]$ModelFile = 'qwen2.5-1.5b-instruct-q4_k_m.gguf'
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath $PSScriptRoot).Path.Trim()
$state = Join-Path $repo 'work\chat-demo'
New-Item -ItemType Directory -Force -Path $state, (Join-Path $state 'journals'), (Join-Path $state 'documents') | Out-Null
$runtime = Join-Path $repo 'work\agent-demo\runtime'
if (-not (Test-Path -LiteralPath (Join-Path $runtime 'core.env'))) { throw 'Runtime credentials not found. Start start-demo.ps1 first.' }
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path (Split-Path $repo) 'mvp-extract\06-repo-v2-2026-11-29\Spl_Mvp\.venv\Scripts\python.exe' }
$ssh = (Get-Command ssh.exe).Source
$vm = 'zabuser@192.168.111.131'

function Test-Port([int]$Port) {
    $client = New-Object Net.Sockets.TcpClient
    try { $task = $client.ConnectAsync('127.0.0.1', $Port); return ($task.Wait(1200) -and $client.Connected) }
    catch { return $false } finally { $client.Dispose() }
}
function Wait-Port([int]$Port, [int]$Seconds = 60) {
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

# Local Hugging Face chat model: Qwen/Qwen2.5-1.5B-Instruct (Apache-2.0).
if (-not (Test-Port 58084)) {
    $llama = if ($ModelServer) { $ModelServer } else { Join-Path $repo '..\qwen-smoke\llama-server.exe' }
    if (-not (Test-Path -LiteralPath $llama)) { throw "llama-server not found: $llama" }
    $log = Join-Path $state 'chat-model.log'
    $bat = Join-Path $state 'start-chat-model.cmd'
    if ($ModelPath) {
        $modelArgs = '-m "' + $ModelPath + '"'
    } else {
        $modelArgs = '-hf "' + $ModelRepo + '" --hf-file "' + $ModelFile + '"'
    }
    $line = '"' + $llama + '" ' + $modelArgs + ' --alias "Qwen/Qwen2.5-1.5B-Instruct" --host 127.0.0.1 --port 58084 --ctx-size 4096 --threads 8 -ngl 0 --no-webui > "' + $log + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 58084 180)) { throw 'HF chat model server did not start; check work\chat-demo\chat-model.log' }
}
if (-not (Test-Port 8091)) {
    $bat = Join-Path $state 'start-docs-ui.cmd'
    $line = 'set PYTHONPATH=' + $repo + '&& set SPL_RUNTIME=' + $runtime + '&& set SPL_PROFILE_ID=vm-profile&& set SPL_CHAT_MODEL_ENDPOINT=http://127.0.0.1:58084/v1&& set SPL_CHAT_MODEL=Qwen/Qwen2.5-1.5B-Instruct&& "' + $python + '" -m uvicorn services.chat_demo.docs_app:app --host 127.0.0.1 --port 8091 > "' + (Join-Path $state 'docs-ui.log') + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', ('cd /d "' + $repo.Trim() + '"'), $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 8091 60)) { throw 'Documents UI did not start' }
}
if (-not (Test-Port 8092)) {
    $bat = Join-Path $state 'start-shop-ui.cmd'
    $line = 'set PYTHONPATH=' + $repo + '&& set SPL_RUNTIME=' + $runtime + '&& set SPL_PROFILE_ID=vm-profile-shop&& set SPL_CHAT_MODEL_ENDPOINT=http://127.0.0.1:58084/v1&& set SPL_CHAT_MODEL=Qwen/Qwen2.5-1.5B-Instruct&& "' + $python + '" -m uvicorn services.chat_demo.shop_app:app --host 127.0.0.1 --port 8092 > "' + (Join-Path $state 'shop-ui.log') + '" 2>&1'
    Set-Content -LiteralPath $bat -Value @('@echo off', ('cd /d "' + $repo.Trim() + '"'), $line) -Encoding ascii
    Start-Detached ('cmd.exe /c "' + $bat + '"') | Out-Null
    if (-not (Wait-Port 8092 60)) { throw 'Shop UI did not start' }
}
Write-Host 'Docs assistant (HF Qwen2.5-1.5B) : http://localhost:8091' -ForegroundColor Green
Write-Host 'Shop assistant (HF Qwen2.5-1.5B) : http://localhost:8092' -ForegroundColor Green
Write-Host 'SPL Control Desk                    : https://localhost:58443/login' -ForegroundColor Green
if (-not $NoBrowser) { Start-Process 'http://localhost:8091'; Start-Process 'http://localhost:8092' }
