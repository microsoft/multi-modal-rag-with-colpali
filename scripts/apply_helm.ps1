#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation. Licensed under the MIT License.
# Deploys ColPali stack to AKS. Use -EnvFile, -Subscription and -KubeConfig for an isolated environment.

param(
    [switch]$LocalAccess,
    [Alias("h")][switch]$Help,
    [string]$EnvFile,
    [string]$Subscription,
    [string]$KubeConfig
)

if ($Help) {
    Write-Host "Usage: apply_helm.ps1 [-LocalAccess] [-EnvFile <path>] [-Subscription <name-or-id>] [-KubeConfig <path>]"
    Write-Host "  -LocalAccess  Enable ingress for all services (default: Agent UI only)"
    exit 0
}

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
if ($EnvFile) {
    $EnvFile = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($EnvFile)
} else {
    $EnvFile = "$ProjectRoot\.env"
}
$subscriptionArgs = @()
if ($Subscription) { $subscriptionArgs = @("--subscription", $Subscription) }
$credentialArgs = @()
$kubeArgs = @()
if ($KubeConfig) {
    $KubeConfig = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($KubeConfig)
    $credentialArgs = @("--file", $KubeConfig)
    $kubeArgs = @("--kubeconfig", $KubeConfig)
}
Set-Location $ProjectRoot

if (-not (Test-Path $EnvFile)) { throw ".env file not found. Run deploy_infra.ps1 first." }

$env = @{}
Get-Content $EnvFile | ForEach-Object { if ($_ -match '^([^=]+)=(.*)$') { $env[$matches[1]] = $matches[2] } }

# Validate required config
@('RESOURCE_GROUP','AKS_CLUSTER_NAME','ACR_LOGIN_SERVER','WORKLOAD_IDENTITY_CLIENT_ID','AKS_KUBELET_IDENTITY_CLIENT_ID',
  'DATA_STORAGE_ACCOUNT_NAME','SERVICE_BUS_NAMESPACE_NAME','SERVICE_BUS_QUEUE_NAME','KEY_VAULT_NAME',
  'QDRANT_API_KEY_SECRET_NAME','QDRANT_READ_ONLY_API_KEY_SECRET_NAME','APPLICATION_INSIGHTS_CONNECTION_STRING_SECRET_NAME') | ForEach-Object {
    if (-not $env[$_]) { throw "Missing required config: $_" }
}

if ($env['RESOURCE_GROUP'] -cnotmatch '^[A-Za-z0-9_.-]{1,90}$') {
      throw "RESOURCE_GROUP must use only letters, digits, underscores, dots and hyphens"
}
if ($env['AKS_CLUSTER_NAME'] -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$') {
      throw "AKS_CLUSTER_NAME must be a valid cluster name without shell metacharacters"
}

Write-Host "Deploying to $($env['AKS_CLUSTER_NAME'])..."
az aks get-credentials --resource-group $env['RESOURCE_GROUP'] --name $env['AKS_CLUSTER_NAME'] --overwrite-existing @subscriptionArgs @credentialArgs
if ($LASTEXITCODE -ne 0) { throw "Failed to get AKS credentials" }

Push-Location "modules/helm/colpali-stack"
try {
    helm dependency build
    if ($LASTEXITCODE -ne 0) { throw "Failed to restore Helm dependencies" }
} finally { Pop-Location }

$values = @{
    acrServer = $env['ACR_LOGIN_SERVER']
    aksIdentityClientId = $env['WORKLOAD_IDENTITY_CLIENT_ID']
    aksKubeletIdentityClientId = $env['AKS_KUBELET_IDENTITY_CLIENT_ID']
    tenantId = $env['TENANT_ID']
    storageAccountName = $env['DATA_STORAGE_ACCOUNT_NAME']
    serviceBusNamespace = $env['SERVICE_BUS_NAMESPACE_NAME']
    serviceBusQueueName = $env['SERVICE_BUS_QUEUE_NAME']
    documentProcessor = @{
        imageTag = $(if ($env['DOCUMENT_PROCESSOR_IMAGE_TAG']) { $env['DOCUMENT_PROCESSOR_IMAGE_TAG'] } else { 'latest' })
    }
    colpaliInference = @{
        imageTag = $(if ($env['COLPALI_INFERENCE_IMAGE_TAG']) { $env['COLPALI_INFERENCE_IMAGE_TAG'] } else { 'latest' })
        vllm = @{
            imageTag = $(if ($env['COLPALI_INFERENCE_VLLM_IMAGE_TAG']) { $env['COLPALI_INFERENCE_VLLM_IMAGE_TAG'] } else { 'latest' })
        }
    }
    agentApi = @{
        enabled = $true
        imageTag = $(if ($env['AGENT_API_IMAGE_TAG']) { $env['AGENT_API_IMAGE_TAG'] } else { 'latest' })
    }
    aiFoundryOpenAiEndpoint = $env['AI_FOUNDRY_OPEN_AI_ENDPOINT']
    modelName = $env['MODEL_NAME']
    agentUi = @{
        enabled = $true
        imageTag = $(if ($env['AGENT_UI_IMAGE_TAG']) { $env['AGENT_UI_IMAGE_TAG'] } else { 'latest' })
    }
    keyVault = @{
        name = $env['KEY_VAULT_NAME']
        qdrantApiKeySecretName = $env['QDRANT_API_KEY_SECRET_NAME']
        qdrantReadOnlyApiKeySecretName = $env['QDRANT_READ_ONLY_API_KEY_SECRET_NAME']
        applicationInsightsConnectionStringSecretName = $env['APPLICATION_INSIGHTS_CONNECTION_STRING_SECRET_NAME']
    }
    'ingress-nginx-agent-ui' = @{ enabled = $true }
    'ingress-nginx-colpali' = @{ enabled = [bool]$LocalAccess }
    'ingress-nginx-qdrant' = @{ enabled = [bool]$LocalAccess }
}

$valuesFile = [IO.Path]::GetTempFileName()
try {
    $values | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $valuesFile -Encoding utf8
    helm upgrade --install colpali-stack "./modules/helm/colpali-stack" `
        --namespace colpali-stack --create-namespace `
        --values $valuesFile @kubeArgs --wait --timeout 30m
    if ($LASTEXITCODE -ne 0) { throw "Helm deployment failed" }
} finally {
    Remove-Item -LiteralPath $valuesFile
}

Write-Host "Deployment complete. Checking status..."
kubectl @kubeArgs get pods -n colpali-stack
if ($LASTEXITCODE -ne 0) { throw "Failed to get application pod status" }

# Get and display ingress IPs
$maxWait = 120; $elapsed = 0
$agentUiIp = ""
while ($elapsed -lt $maxWait -and -not $agentUiIp) {
    $agentUiIp = kubectl @kubeArgs get svc colpali-stack-ingress-nginx-agent-ui-controller -n colpali-stack -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Failed to get Agent UI ingress service" }
    if (-not $agentUiIp) { Start-Sleep 10; $elapsed += 10 }
}

if ($agentUiIp) {
    Write-Host "Agent UI: http://$agentUiIp"
    # Update .env
    $content = Get-Content $EnvFile | Where-Object { $_ -notmatch '^AGENT_UI_ENDPOINT=' }
    $content += "AGENT_UI_ENDPOINT=http://$agentUiIp"
    Set-Content $EnvFile $content
}

if ($LocalAccess) {
    $colpaliIp = kubectl @kubeArgs get svc colpali-stack-ingress-nginx-colpali-controller -n colpali-stack -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Failed to get ColPali ingress service" }
    $qdrantIp = kubectl @kubeArgs get svc colpali-stack-ingress-nginx-qdrant-controller -n colpali-stack -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Failed to get Qdrant ingress service" }
    if ($colpaliIp) { Write-Host "ColPali: http://$colpaliIp" }
    if ($qdrantIp) { Write-Host "Qdrant: http://$qdrantIp" }
}

Write-Host "Done!"
