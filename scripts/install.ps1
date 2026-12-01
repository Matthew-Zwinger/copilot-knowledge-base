#Requires -Version 7
<#
.SYNOPSIS
    Start the knowledge base containers and wire it into Copilot CLI for this user (Windows).
.DESCRIPTION
    - creates .env with a random DB password if missing (KB_HOST_ROOT = -HostRoot, default: parent of this repo)
      and a random KB_TOKEN (required by /hook and /mcp) if .env has none
    - docker compose up -d --build, waits for /health
    - sets user env var COPILOT_HOOK_ALLOW_LOCALHOST=1 (HTTP hooks to 127.0.0.1 are otherwise blocked)
    - writes ~\.copilot\hooks\knowledge-base.json (hook URLs carry the token)
    - registers the MCP server "knowledge-base" (with an Authorization header) in ~\.copilot\mcp-config.json
    - appends the knowledge base section to ~\.copilot\copilot-instructions.md (once)
    Re-running is safe. macOS/Linux: use scripts/install.sh.
#>
param([switch]$SkipBuild, [string]$HostRoot)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$copilotHome = if ($env:COPILOT_HOME) { $env:COPILOT_HOME } else { Join-Path $HOME '.copilot' }
if (-not $HostRoot) { $HostRoot = Split-Path $root -Parent }

Push-Location $root
try {
    if (-not (Test-Path .env)) {
        $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object { [char]$_ })
        (Get-Content .env.example) -replace '^KB_DB_PASSWORD=.*', "KB_DB_PASSWORD=$pw" `
            -replace '^KB_HOST_ROOT=.*', "KB_HOST_ROOT=$((Resolve-Path $HostRoot).Path)" | Set-Content .env -Encoding ascii
        Write-Host 'Created .env'
    }
    # Shared secret required by /hook and /mcp; added to older .env files on upgrade.
    $token = "$(Get-Content .env | Where-Object { $_ -match '^KB_TOKEN=' } | Select-Object -Last 1)" -replace '^KB_TOKEN=', ''
    $token = $token.Trim()
    if (-not $token) {
        $token = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLower()
        $lines = @(Get-Content .env | Where-Object { $_ -notmatch '^KB_TOKEN=' }) + "KB_TOKEN=$token"
        $lines | Set-Content .env -Encoding ascii
        Write-Host 'Generated KB_TOKEN in .env'
    }
    $port = ((Get-Content .env | Where-Object { $_ -match '^KB_API_PORT=' }) -replace '^KB_API_PORT=', '')
    if (-not $port) { $port = '8765' }

    if ($SkipBuild) { docker compose up -d } else { docker compose up -d --build }
    if ($LASTEXITCODE) { throw 'docker compose up failed' }

    $deadline = (Get-Date).AddSeconds(90)
    do {
        Start-Sleep 2
        try { $h = Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 3 } catch { $h = $null }
    } until ($h.status -eq 'ok' -or (Get-Date) -gt $deadline)
    if ($h.status -ne 'ok') { throw "knowledge base API not healthy on port $port" }
    Write-Host "API healthy: $($h | ConvertTo-Json -Compress)"
} finally { Pop-Location }

[Environment]::SetEnvironmentVariable('COPILOT_HOOK_ALLOW_LOCALHOST', '1', 'User')
$env:COPILOT_HOOK_ALLOW_LOCALHOST = '1'

$hooksDir = Join-Path $copilotHome 'hooks'
New-Item -ItemType Directory -Force $hooksDir | Out-Null
(Get-Content (Join-Path $root 'install\knowledge-base.hooks.json') -Raw) -replace '127\.0\.0\.1:8765', "127.0.0.1:$port" `
    -replace '/hook/KB_TOKEN/', "/hook/$token/" | Set-Content (Join-Path $hooksDir 'knowledge-base.json') -Encoding utf8

$mcpPath = Join-Path $copilotHome 'mcp-config.json'
$mcp = if (Test-Path $mcpPath) { Get-Content $mcpPath -Raw | ConvertFrom-Json -AsHashtable } else { @{} }
if (-not $mcp.ContainsKey('mcpServers')) { $mcp['mcpServers'] = @{} }
$mcp['mcpServers']['knowledge-base'] = @{
    type = 'http'; url = "http://127.0.0.1:$port/mcp"; tools = @('*'); headers = @{ Authorization = "Bearer $token" }
}
$mcp | ConvertTo-Json -Depth 10 | Set-Content $mcpPath -Encoding utf8

$instructions = Join-Path $copilotHome 'copilot-instructions.md'
$marker = '<!-- knowledge-base v1 -->'
if (-not (Test-Path $instructions) -or -not (Select-String -Path $instructions -SimpleMatch $marker -Quiet)) {
    Add-Content $instructions -Encoding utf8 -Value ("`n" + (Get-Content (Join-Path $root 'install\copilot-instructions.md') -Raw))
}

Write-Host 'Installed. Restart Copilot CLI (and VS Code, for COPILOT_HOOK_ALLOW_LOCALHOST) to pick up hooks and MCP.'
