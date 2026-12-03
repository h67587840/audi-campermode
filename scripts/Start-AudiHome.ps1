[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$repoPath = Split-Path -Parent $PSScriptRoot
$composePath = Join-Path $repoPath 'compose.cloud.yml'
$settingsPath = Join-Path $repoPath '.env.home'

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Install Docker Desktop, start it, and open a new PowerShell window.'
}

$engineOs = docker info --format '{{.OSType}}'
if ($LASTEXITCODE -ne 0 -or $engineOs -ne 'linux') {
    throw 'Start Docker Desktop in Linux containers mode and wait for Engine running.'
}

$composeVersion = docker compose version --short
if ($LASTEXITCODE -ne 0 -or $composeVersion -notmatch '^v?(\d+\.\d+\.\d+)') {
    throw 'Docker Compose was not found. Update Docker Desktop.'
}
if ([version]$Matches[1] -lt [version]'2.23.1') {
    throw 'Docker Compose 2.23.1 or newer is required. Update Docker Desktop.'
}

foreach ($name in @('CAMPER_DOMAIN', 'CAMPER_PASSWORD_HASH')) {
    if (Test-Path "Env:$name") {
        throw "Remove $name from this PowerShell session before running the script. The deployment reads .env.home."
    }
}

if (-not (Test-Path -LiteralPath $settingsPath)) {
    $domain = (Read-Host 'Enter your public DNS name (for example, my-audi.duckdns.org)').Trim().ToLowerInvariant()
    if ($domain -notmatch '^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$') {
        throw 'Enter a DNS name without https://, a port, or a path.'
    }

    Write-Host 'Choose a unique panel password. Caddy will display its hash.'
    docker run --rm -it caddy:2-alpine caddy hash-password
    if ($LASTEXITCODE -ne 0) {
        throw 'Caddy could not generate the password hash.'
    }

    $passwordHash = (Read-Host 'Paste the bcrypt hash that Caddy printed').Trim()
    if ($passwordHash -cnotmatch '^\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}$') {
        throw 'Paste the complete bcrypt hash, beginning with $2. Do not enter the password here.'
    }

    @(
        "CAMPER_DOMAIN=$domain"
        "CAMPER_PASSWORD_HASH='$passwordHash'"
    ) | Out-File -LiteralPath $settingsPath -Encoding ascii -NoClobber
}

$composeArgs = @('compose', '--env-file', $settingsPath, '-f', $composePath)
docker @composeArgs config --quiet
if ($LASTEXITCODE -ne 0) {
    throw 'Compose configuration failed. Check the error above.'
}
docker @composeArgs up -d --wait
if ($LASTEXITCODE -ne 0) {
    throw 'Compose startup failed. Check the error above and see docs/iphone-home.md.'
}

$domainLine = Get-Content -LiteralPath $settingsPath | Where-Object { $_ -match '^CAMPER_DOMAIN=' }
Write-Host ""
Write-Host "Containers started. On your iPhone, turn off Wi-Fi and visit https://$($domainLine -replace '^CAMPER_DOMAIN=', '')/"
Write-Host 'Panel username: camper. Use the panel password you chose earlier.'
Write-Host 'External access also requires working DNS, router forwarding, and a valid HTTPS certificate.'
