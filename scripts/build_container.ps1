#!/usr/bin/env pwsh
# Copyright (c) Microsoft Corporation. Licensed under the MIT License.
# Builds a container image. Usage: .\build_container.ps1 -ServiceName <name> -ImageName <image> -Directory <dir> -EnvVarName <var>

param(
    [Parameter(Mandatory)][string]$ServiceName,
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9]+(?:[._/-][a-z0-9]+)*$')][string]$ImageName,
    [Parameter(Mandatory)][string]$Directory,
    [ValidatePattern('^[A-Za-z0-9_./\\-]+$')][string]$Dockerfile = "Dockerfile",
    [Parameter(Mandatory)][ValidatePattern('^[A-Z_][A-Z0-9_]*$')][string]$EnvVarName
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = "$ProjectRoot\.env"

if (-not (Test-Path $EnvFile)) { throw ".env file not found. Run deploy_infra.ps1 first." }

$envVars = @{}
Get-Content $EnvFile | ForEach-Object { if ($_ -match '^([^#][^=]*?)=(.*)$') { $envVars[$matches[1]] = $matches[2] } }

$acrName = $envVars['ACR_NAME']
if (-not $acrName) { throw "ACR_NAME not found in .env" }
if ($acrName -cnotmatch '^[A-Za-z0-9]{5,50}$') {
    throw "ACR_NAME must contain 5-50 alphanumeric characters"
}

$imageTag = git rev-parse --short HEAD
if ($LASTEXITCODE -ne 0) { throw "Failed to resolve the image commit tag" }
if ($imageTag -cnotmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$') {
    throw "Invalid container image tag"
}

Push-Location "$PSScriptRoot\..\$Directory"
try {
    az acr login --name $acrName
    if ($LASTEXITCODE -ne 0) { throw "Failed to login to ACR" }

    Write-Host "Building $ServiceName ($imageTag)..."
    az acr build --registry $acrName --image "$acrName.azurecr.io/${ImageName}:$imageTag" --file $Dockerfile .
    if ($LASTEXITCODE -ne 0) { throw "Failed to build $ServiceName" }

    # Update .env with new tag
    $envContent = Get-Content $EnvFile
    $found = $false
    $newContent = $envContent | ForEach-Object {
        if ($_ -match "^$EnvVarName=") { $found = $true; "$EnvVarName=$imageTag" } else { $_ }
    }
    if (-not $found) { $newContent += "$EnvVarName=$imageTag" }
    Set-Content $EnvFile $newContent

    Write-Host "$ServiceName built: $imageTag"
} finally { Pop-Location }
