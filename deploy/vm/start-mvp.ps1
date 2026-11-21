param(
    [string]$Vm = 'zabuser@192.168.111.131',
    [string]$VmConfig,
    [string]$Vmrun = 'C:/VmwareWorkstation/vmrun.exe',
    [switch]$TrustCertificate,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$state = (New-Item -ItemType Directory -Force -Path (Join-Path $repo 'work/host-qwen-24')).FullName
$ssh = (Get-Command ssh.exe).Source
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=5')

function Test-NativeCommand {
    param([string]$Executable, [string[]]$Arguments)
    # Windows PowerShell wraps native stderr in error records, even with 2>$null.
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    & $Executable @Arguments 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Test-VmSsh {
    Test-NativeCommand -Executable $ssh -Arguments ($sshOptions + @($Vm, 'true'))
}

if (-not (Test-VmSsh)) {
    if (-not $VmConfig) {
        throw 'Ubuntu VM is unreachable. Start it in VMware or pass -VmConfig with its .vmx path.'
    }
    $vmx = (Resolve-Path -LiteralPath $VmConfig).Path
    if ([IO.Path]::GetExtension($vmx) -ne '.vmx') { throw 'Expected a VMware .vmx file' }
    $vmrunExe = (Get-Command $Vmrun).Source
    $running = & $vmrunExe -T ws list
    if ($LASTEXITCODE -ne 0) { throw 'Unable to list running VMware guests' }
    if ($running -notcontains $vmx) {
        & $vmrunExe -T ws start $vmx nogui
        if ($LASTEXITCODE -ne 0) { throw 'VMware could not start the selected VM' }
    }
    $deadline = (Get-Date).AddMinutes(3)
    while (-not (Test-VmSsh)) {
        if ((Get-Date) -ge $deadline) { throw "SSH did not become ready on $Vm" }
        Start-Sleep -Seconds 3
    }
}

$remoteModelHealth = 'curl -fsS --max-time 4 http://127.0.0.1:58082/health'
if (-not (Test-NativeCommand -Executable $ssh -Arguments ($sshOptions + @($Vm, $remoteModelHealth)))) {
    & (Join-Path $PSScriptRoot 'start-host-qwen.ps1') -Vm $Vm -StateDirectory $state `
        -LlamaServer (Join-Path $repo '../qwen-smoke/llama-server.exe') `
        -Model (Join-Path $repo '../qwen-smoke/verified.gguf') `
        -Adapter (Join-Path $repo 'work/mvp-release/models/adapter.gguf') | Out-Null
}

$verify = @'
set -eu
cd "$HOME/spl-integrated-mvp"
python3 -c 'import json; d=json.load(open("runtime/core/config.json")); assert d["qwen_endpoint"]=="http://127.0.0.1:58082", "VM is not configured for host Qwen"'
compose() { docker compose --env-file .env -f deploy/vm/compose.yaml "$@"; }
compose up -d --wait --wait-timeout 60 db core receiver
curl --retry 8 --retry-all-errors --retry-delay 2 --max-time 4 --cacert runtime/core/tls.crt -fsS https://127.0.0.1:58443/health/ready
printf '\n'
result=$(compose run --rm --no-deps -v "$PWD/runtime/receiver:/receiver:ro" core python deploy/vm/smoke.py)
printf '%s\n' "$result"
printf '%s\n' "$result" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["qwen_action"]=="BLOCK" and d["new_notifications"]==1 and (d.get("qwen_status")=="OK" or d.get("d1_score",0)>=80), "model or receiver verification failed"'
'@
# Pass the script as data so Windows PowerShell cannot strip remote shell quotes.
$encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($verify -replace "`r", '') + "`n"))
& $ssh @sshOptions $Vm "printf %s $encoded | base64 -d | bash"
if ($LASTEXITCODE -ne 0) { throw 'The VM readiness or delivery check failed' }

$certificate = Join-Path $state 'control-desk.crt'
$pem = & $ssh @sshOptions $Vm 'cat spl-integrated-mvp/runtime/core/tls.crt'
if ($LASTEXITCODE -ne 0 -or $pem[0] -ne '-----BEGIN CERTIFICATE-----') {
    throw 'Unable to retrieve the Control Desk certificate'
}
Set-Content -LiteralPath $certificate -Value $pem -Encoding ascii
$url = 'https://localhost:58443/login'
function Test-DeskForward {
    Test-NativeCommand -Executable 'curl.exe' -Arguments @('-fsS', '--max-time', '3', '--cacert', $certificate, $url, '-o', 'NUL')
}
if (-not (Test-DeskForward)) {
    $desk = Start-Process -FilePath $ssh -ArgumentList ($sshOptions + @(
        '-nNT', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3',
        '-L', '127.0.0.1:58443:127.0.0.1:58443', $Vm
    )) -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $state 'desk-ssh.stderr.log')
    $ready = $false
    for ($i = 0; $i -lt 10; $i++) {
        if ($desk.HasExited) { throw 'Control Desk SSH tunnel failed. See desk-ssh.stderr.log.' }
        if (Test-DeskForward) { $ready = $true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $ready) { throw 'Control Desk did not respond through the tunnel' }
}

if ($TrustCertificate) {
    Import-Certificate -FilePath $certificate -CertStoreLocation Cert:\CurrentUser\Root | Out-Null
}
Write-Host "Control Desk: $url (user: spl-operator)"
Write-Host 'Panel credentials: ~/spl-integrated-mvp/runtime/core/accounts.json on the VM'
if (-not $NoBrowser) { Start-Process $url }
