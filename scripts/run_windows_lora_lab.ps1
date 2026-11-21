param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$PostgresBin,
    [Parameter(Mandatory)][string]$OpenSSL,
    [Parameter(Mandatory)][string]$LlamaServer,
    [Parameter(Mandatory)][string]$BaseGguf,
    [Parameter(Mandatory)][string]$ModelDirectory,
    [string]$FastCorpus,
    [string]$QwenCorpus,
    [switch]$AgentPairs,
    [ValidateRange(0, 3600)][int]$WarmupSeconds = 300,
    [ValidateRange(0, 999)][int]$DetectorGpuLayers = 14,
    [ValidateRange(0, 999)][int]$AgentGpuLayers = 18
)

$ErrorActionPreference = 'Stop'
$Python = (Resolve-Path -LiteralPath $Python).Path
$PostgresBin = (Resolve-Path -LiteralPath $PostgresBin).Path
$OpenSSL = (Resolve-Path -LiteralPath $OpenSSL).Path
$LlamaServer = (Resolve-Path -LiteralPath $LlamaServer).Path
$BaseGguf = (Resolve-Path -LiteralPath $BaseGguf).Path
$ModelDirectory = (Resolve-Path -LiteralPath $ModelDirectory).Path
if ($FastCorpus) { $FastCorpus = (Resolve-Path -LiteralPath $FastCorpus).Path }
if ($QwenCorpus) { $QwenCorpus = (Resolve-Path -LiteralPath $QwenCorpus).Path }
$artifacts = Get-Content -Raw -LiteralPath (Join-Path $ModelDirectory 'model-manifest.json') | ConvertFrom-Json

function Confirm-Artifact([string]$ArtifactPath, [string]$ExpectedHash) {
    if ((Get-FileHash -LiteralPath $ArtifactPath -Algorithm SHA256).Hash -ne $ExpectedHash) {
        throw "SHA-256 mismatch for $ArtifactPath"
    }
}

$weights = Join-Path $ModelDirectory 'd1-weights.json'
$threshold = Join-Path $ModelDirectory 'd1-threshold.json'
$adapter = Join-Path $ModelDirectory 'adapter.gguf'
Confirm-Artifact $BaseGguf $artifacts.base_sha256
Confirm-Artifact $weights $artifacts.d1_weights_sha256
Confirm-Artifact $threshold $artifacts.d1_threshold_sha256
Confirm-Artifact $adapter $artifacts.adapter_sha256
if ($artifacts.llama_server_sha256) { Confirm-Artifact $LlamaServer $artifacts.llama_server_sha256 }

Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $previousPythonPath = $env:PYTHONPATH
    $env:PYTHONPATH = (Resolve-Path -LiteralPath 'sdk/python').Path
    $directory = New-Item -ItemType Directory -Force -Path 'work'
    $manifestPath = Join-Path $directory.FullName ("dispatch-" + [guid]::NewGuid().ToString('N') + '.json')
    $labArgs = @(
        '--postgres-bin', $PostgresBin, '--openssl', $OpenSSL, '--llama-server', $LlamaServer,
        '--gguf', $BaseGguf, '--agent-gguf', $BaseGguf, '--qwen-lora', $adapter,
        '--d1-weights', $weights, '--d1-threshold', $threshold, '--manifest', $manifestPath,
        '--gpu-layers', $DetectorGpuLayers, '--agent-gpu-layers', $AgentGpuLayers
    )
    if ($artifacts.routing) {
        $frozen = Get-Content -Raw -LiteralPath $threshold | ConvertFrom-Json
        if ($artifacts.routing.qwen_from -ne $frozen.threshold -or $artifacts.routing.qwen_through -ne 79 -or
            $artifacts.routing.review_at -ne 50 -or $artifacts.routing.block_at -ne 80) {
            throw 'The packaged routing profile is incompatible with the local lab'
        }
        $labArgs += '--route-from-d1'
    }
    if ($FastCorpus) { $labArgs += @('--pilot-fast-corpus', $FastCorpus) }
    if ($QwenCorpus) { $labArgs += @('--pilot-llm-corpus', $QwenCorpus) }
    if ($FastCorpus -or $QwenCorpus) { $labArgs += @('--pilot-warmup-seconds', $WarmupSeconds) }
    if ($AgentPairs) { $labArgs += '--agent-pairs' }
    & $Python -m scripts.dispatch_lab @labArgs --prepare-manifest
    if ($LASTEXITCODE -ne 0) { throw 'Failed to prepare the SPL lab manifest' }
    & $Python -m scripts.dispatch_lab @labArgs
    if ($LASTEXITCODE -ne 0) { throw 'SPL lab did not pass. See the run directory above.' }
} finally {
    $env:PYTHONPATH = $previousPythonPath
    Pop-Location
}
