param(
    [string]$Vm = 'zabuser@192.168.111.131',
    [string]$VmConfig = 'C:\VirtualMachines\MVP\MVP.vmx',
    [string]$Vmrun = 'C:\VmwareWorkstation\vmrun.exe',
    [switch]$Lan,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$repo = $PSScriptRoot
$state = Join-Path $repo 'work\demo'
New-Item -ItemType Directory -Force -Path $state | Out-Null
$log = Join-Path $state 'start-demo.log'
Start-Transcript -Path $log -Force | Out-Null

$ssh = (Get-Command ssh.exe).Source
$curl = (Get-Command curl.exe).Source
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=5')

function Test-Port([int]$Port) {
    $client = New-Object Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $Port)
        return ($task.Wait(1500) -and $client.Connected)
    } catch { return $false } finally { $client.Dispose() }
}

function Wait-Port([int]$Port, [int]$Seconds = 60) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Port $Port) { return $true }
        Start-Sleep -Seconds 2
    }
    return $false
}

function Test-VmSsh {
    $hostIp = $Vm.Split('@')[-1]
    $client = New-Object Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($hostIp, 22)
        return ($task.Wait(1500) -and $client.Connected)
    } catch { return $false } finally { $client.Dispose() }
}


function Invoke-Ssh([string]$Command) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'SilentlyContinue'
    & $ssh @sshOptions $Vm $Command 2>&1 | Out-Null
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return $code
}

function Start-Detached([string]$CommandLine) {
    $result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $CommandLine }
    if ($result.ReturnValue -ne 0) { throw "Не удалось запустить фоновый процесс ($($result.ReturnValue))" }
    return $result.ProcessId
}

Write-Host '=== SPL demo: запуск ===' -ForegroundColor Cyan


# 1. Виртуальная машина
if (-not (Test-VmSsh)) {
    Write-Host 'VM недоступна, запускаю VMware...' -ForegroundColor Yellow
    if (-not (Test-Path $VmConfig)) { throw "Не найден .vmx: $VmConfig" }
    $running = & $Vmrun -T ws list 2>&1
    if ($running -notcontains $VmConfig) {
        & $Vmrun -T ws start $VmConfig nogui | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'VMware не смог запустить VM' }
    }
    $deadline = (Get-Date).AddMinutes(8)
    while (-not (Test-VmSsh)) {
        if ((Get-Date) -gt $deadline) { throw 'SSH к VM не поднялся за 8 минут' }
        Start-Sleep -Seconds 3
    }
}
Write-Host 'VM: SSH OK' -ForegroundColor Green

# 2. Нейросеть на хосте (Qwen)
$qwen = $false
try { & $curl -fsS --max-time 3 'http://127.0.0.1:58082/health' 2>&1 | Out-Null; $qwen = ($LASTEXITCODE -eq 0) } catch {}
if (-not $qwen) {
    # A stale reverse tunnel can keep 58082 bound on the VM; a new forward then fails
    # and start-host-qwen kills the freshly started model server. Drop only that tunnel.
    Get-CimInstance Win32_Process -Filter "name='ssh.exe'" |
        Where-Object { $_.CommandLine -match '-R\s+127\.0\.0\.1:58082' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
    Write-Host 'Qwen не отвечает, запускаю llama-server...' -ForegroundColor Yellow
    $hostScript = Join-Path $repo 'deploy\vm\start-host-qwen.ps1'
    $llama = Join-Path $repo '..\qwen-smoke\llama-server.exe'
    $model = Join-Path $repo '..\qwen-smoke\verified.gguf'
    $adapter = Join-Path $repo 'work\mvp-release\models\adapter.gguf'
    $stateDir = Join-Path $repo 'work\host-qwen-24'
    $hostCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$hostScript`" -LlamaServer `"$llama`" -Model `"$model`" -Adapter `"$adapter`" -StateDirectory `"$stateDir`""
    Start-Detached $hostCmd | Out-Null
    $deadline = (Get-Date).AddMinutes(5)
    while (-not (Test-Port 58082)) {
        if ((Get-Date) -gt $deadline) { throw 'Qwen не поднялся за 5 минут' }
        Start-Sleep -Seconds 3
    }
    Start-Sleep -Seconds 3
}
Write-Host 'Qwen: OK' -ForegroundColor Green

# 2b. VM -> host Qwen (reverse tunnel survives VM reboot only if recreated)
$qwenCode = Invoke-Ssh "curl -fsS --max-time 3 http://127.0.0.1:58082/health"
if ($qwenCode -ne 0) {
    Write-Host 'Восстанавливаю VM->Qwen туннель...' -ForegroundColor Yellow
    $qwenLog = Join-Path $state 'qwen-tunnel.log'
    $qwenBatch = Join-Path $state 'qwen-tunnel.cmd'
    $qwenLine = '"' + $ssh + '" ' + (($sshOptions + @('-nNT', '-o', 'ExitOnForwardFailure=yes', '-R', '127.0.0.1:58082:127.0.0.1:58082', $Vm)) -join ' ') + ' > "' + $qwenLog + '" 2>&1'
    Set-Content -LiteralPath $qwenBatch -Value @('@echo off', $qwenLine) -Encoding ascii
    Start-Detached ("cmd.exe /c `"" + $qwenBatch + "`"") | Out-Null
    $ok = $false
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Seconds 2
        $qwenCode = Invoke-Ssh "curl -fsS --max-time 3 http://127.0.0.1:58082/health"
        if ($qwenCode -eq 0) { $ok = $true; break }
    }
    if (-not $ok) { throw 'VM не видит Qwen на 58082. См. work\demo\qwen-ssh.stderr.log' }
}
Write-Host 'VM -> Qwen: OK' -ForegroundColor Green

# 3. Сервисы на VM
$remote = @'
set -eu
cd "$HOME/spl-integrated-mvp"
export SPL_LLAMA_IMAGE=$(grep -E '^SPL_LLAMA_IMAGE=' .env | cut -d= -f2-)
compose() { docker compose --env-file .env -f deploy/vm/compose.yaml "$@"; }
compose up -d --wait --wait-timeout 90 db receiver core
# Old mail/CRM demo services and data are intentionally removed from this stand.
docker rm -f spl-integrated-mvp-mailhog-1 spl-integrated-mvp-adminer-1 spl-integrated-mvp-assistant-1 >/dev/null 2>&1 || true
pkill -f 'console.py' >/dev/null 2>&1 || true
compose exec -T db psql -U spl -d spl -q -c 'drop schema if exists crm cascade;' >/dev/null 2>&1 || true
# Register the two-agent profile (idempotent; no new profile if already active).
compose run --rm --no-deps -v "$PWD/runtime/core:/bootstrap:rw" -v "$PWD/deploy/vm:/app/deploy/vm:ro" core python deploy/vm/register-agents-profile.py --runtime-dir /bootstrap
compose restart core >/dev/null 2>&1 || true
for i in $(seq 1 8); do
  r=$(curl -sS --max-time 5 --cacert runtime/core/tls.crt https://127.0.0.1:58443/health/ready || true)
  case "$r" in *'"policy":"OK"'*) echo READY; exit 0;; esac
  sleep 4
done
echo "NOT_READY $r"
exit 1
'@
$encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($remote -replace "`r", '') + "`n"))
& $ssh @sshOptions $Vm "printf %s $encoded | base64 -d | bash"
if ($LASTEXITCODE -ne 0) { throw 'Сервисы SPL не стали ready' }
Write-Host 'SPL core: READY' -ForegroundColor Green

# 4. Туннели на Windows
$ports = @(58443)
$open = $true
foreach ($port in $ports) { if (-not (Test-Port $port)) { $open = $false } }
if (-not $open) {
    $bind = '127.0.0.1'
    if ($Lan) { $bind = '0.0.0.0' }
    $fwd = @('-nNT', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3')
    if ($Lan) { $fwd += '-g' }
    foreach ($port in $ports) { $fwd += @('-L', "${bind}:${port}:127.0.0.1:${port}") }
    $tunnelCmd = '"' + $ssh + '" ' + (($sshOptions + $fwd + @($Vm)) -join ' ')
    $tunnelPid = Start-Detached $tunnelCmd
    Set-Content -LiteralPath (Join-Path $state 'tunnel.pid') -Value $tunnelPid
    foreach ($port in $ports) {
        if (-not (Wait-Port $port 30)) { throw "Туннель не поднял порт $port. См. work\demo\tunnel.stderr.log" }
    }
}
Write-Host 'Туннели: OK' -ForegroundColor Green

# 5. Данные для входа

$hostName = if ($Lan) { (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' -and $_.PrefixOrigin -ne 'WellKnown' } | Select-Object -First 1 -ExpandProperty IPAddress) } else { 'localhost' }

Write-Host ''
Write-Host '=== Открыть ===' -ForegroundColor Cyan
Write-Host "Control Desk : https://${hostName}:58443/login"


Write-Host "Agent UIs    : http://localhost:8091  и  http://localhost:8092"
Write-Host ''
Write-Host '=== Учётные данные ===' -ForegroundColor Cyan
Write-Host 'SPL operator : spl-operator / 4ldgCdsIozkPiks3aZvO2qhB1SRYidM_'
Write-Host 'SPL admin    : spl-admin    / gBbBEMqVwKlTnfOLnT-KdaYrBm4jAPUt'


Write-Host ''

if (-not $NoBrowser) { Start-Process "https://localhost:58443/login" }

$agentLauncher = Join-Path $repo 'start-agent-demo.ps1'
if (Test-Path -LiteralPath $agentLauncher) {
    & $agentLauncher -NoBrowser
}

Stop-Transcript | Out-Null
