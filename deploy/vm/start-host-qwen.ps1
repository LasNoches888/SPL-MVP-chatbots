param(
    [Parameter(Mandatory)][string]$LlamaServer,
    [Parameter(Mandatory)][string]$Model,
    [Parameter(Mandatory)][string]$Adapter,
    [Parameter(Mandatory)][string]$StateDirectory,
    [string]$Vm = 'zabuser@192.168.111.131',
    [string]$VulkanDevice = '1',
    [ValidateRange(0, 999)][int]$GpuLayers = 24
)

$ErrorActionPreference = 'Stop'
$LlamaServer = (Resolve-Path -LiteralPath $LlamaServer).Path
$Model = (Resolve-Path -LiteralPath $Model).Path
$Adapter = (Resolve-Path -LiteralPath $Adapter).Path
$state = (New-Item -ItemType Directory -Path $StateDirectory -Force).FullName
$ssh = (Get-Command ssh.exe).Source
$key = & $ssh -o BatchMode=yes -o StrictHostKeyChecking=yes $Vm 'cat "$HOME/spl-integrated-mvp/runtime/core/qwen.key"'
if ($LASTEXITCODE -ne 0 -or $key -cnotmatch '^[A-Za-z0-9_-]{43}$') {
    throw 'Unable to read the VM detector key over SSH'
}

$server = $null
$startedServer = $false
$tunnel = $null
$keyPath = Join-Path $state ('qwen-' + [guid]::NewGuid().ToString('N') + '.key')
try {
    try {
        $reply = Invoke-RestMethod 'http://127.0.0.1:58082/v1/models' -Headers @{Authorization = "Bearer $key"} -TimeoutSec 2
        $ready = $reply.data.Count -eq 1 -and $reply.data[0].id -eq 'spl-vm-qwen'
    } catch { $ready = $false }
    if (-not $ready) {
        New-Item -ItemType File -Path $keyPath | Out-Null
        $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        & icacls.exe $keyPath /inheritance:r /grant:r "${currentUser}:(F)" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Unable to restrict access to the detector key file' }
        Set-Content -LiteralPath $keyPath -Value $key -Encoding ascii
        $env:GGML_VK_VISIBLE_DEVICES = $VulkanDevice
        $server = Start-Process -FilePath $LlamaServer -ArgumentList @(
            '-m', ('"{0}"' -f $Model), '--lora', ('"{0}"' -f $Adapter),
            '--host', '127.0.0.1', '--port', '58082', '--alias', 'spl-vm-qwen',
            '--parallel', '1', '--ctx-size', '3072', '--gpu-layers', $GpuLayers,
            '--reasoning', 'off', '--jinja', '--no-webui', '--no-warmup',
            '--api-key-file', ('"{0}"' -f $keyPath)
        ) -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $state 'qwen.stderr.log') `
          -RedirectStandardOutput (Join-Path $state 'qwen.stdout.log')
        $startedServer = $true
        for ($i = 0; $i -lt 120; $i++) {
            if ($server.HasExited) { throw 'Host llama-server exited during startup' }
            try {
                $reply = Invoke-RestMethod 'http://127.0.0.1:58082/v1/models' -Headers @{Authorization = "Bearer $key"} -TimeoutSec 2
                if ($reply.data.Count -eq 1 -and $reply.data[0].id -eq 'spl-vm-qwen') { $ready = $true; break }
            } catch {}
            Start-Sleep -Seconds 1
        }
        if (-not $ready) { throw 'Host llama-server did not become ready' }

        # Первый инференс на холодном сервере занимает ~14 с (графы и страницы ещё не прогреты),
        # поэтому греем модель сразу после readiness, а не на первом решении оператора.
        try {
            $warm = @{
                model = 'spl-vm-qwen'
                max_tokens = 1
                messages = @(@{ role = 'user'; content = 'warmup' })
            } | ConvertTo-Json -Depth 4 -Compress
            foreach ($warmup in 1..2) {
                $null = Invoke-RestMethod 'http://127.0.0.1:58082/v1/chat/completions' -Method Post -TimeoutSec 180 `
                    -Headers @{ Authorization = "Bearer $key" } -ContentType 'application/json' -Body $warm
            }
        } catch {
            # Прогрев не критичен для готовности: без него первый вызов останется медленным.
            Write-Warning ('Model warm-up failed: ' + $_.Exception.Message)
        }
    }

    # If a reverse tunnel from an earlier run already forwards VM:58082 to this host,
    # reuse it. Starting a second tunnel would fail on the occupied VM port and the
    # catch block would kill the freshly started model server.
    $existing = $false
    try {
        & $ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=5 $Vm `
            'curl -fsS --max-time 3 http://127.0.0.1:58082/health' 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) { $existing = $true }
    } catch {}
    if ($existing) {
        $status = [ordered]@{server_pid = $server.Id; tunnel_pid = $null; port = 58082; reused_tunnel = $true}
        $status | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $state 'processes.json') -Encoding ascii
        $status | ConvertTo-Json -Compress
        return
    }
    $tunnel = Start-Process -FilePath $ssh -ArgumentList @(
        '-nNT', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
        '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3',
        '-R', '127.0.0.1:58082:127.0.0.1:58082', $Vm
    ) -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $state 'ssh.stderr.log')
    Start-Sleep -Seconds 2
    if ($tunnel.HasExited) { throw 'The reverse SSH tunnel could not start' }
    $status = [ordered]@{server_pid = $server.Id; tunnel_pid = $tunnel.Id; port = 58082}
    $status | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $state 'processes.json') -Encoding ascii
    $status | ConvertTo-Json -Compress
} catch {
    if ($tunnel -and -not $tunnel.HasExited) { Stop-Process -InputObject $tunnel }
    if ($startedServer -and $server -and -not $server.HasExited) { Stop-Process -InputObject $server }
    throw
} finally {
    if (Test-Path -LiteralPath $keyPath) { Remove-Item -LiteralPath $keyPath }
}
