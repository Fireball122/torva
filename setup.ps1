# Sets up and starts Torva on Windows. Needs Docker Desktop, nothing else. Safe to run again.
#
#   powershell -ExecutionPolicy Bypass -File setup.ps1         ask the questions, download the models, start
#   powershell -ExecutionPolicy Bypass -File setup.ps1 -Yes    no questions: use .env as it is
param([switch]$Yes)
Set-Location $PSScriptRoot

function Step($text) { Write-Host "`n== $text" }
function Stop-Setup($text) { Write-Host "`nSetup stopped: $text" -ForegroundColor Red; exit 1 }

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-Setup "Docker is not installed. Get Docker Desktop from https://docs.docker.com/get-docker/ and run this again."
}
docker info --format '{{.ServerVersion}}' | Out-Null
if ($LASTEXITCODE -ne 0) { Stop-Setup "Docker does not answer. Start Docker Desktop, wait until it says it is running, and try again." }

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
New-Item -ItemType Directory -Force data | Out-Null

Step "1 of 4  Building Torva (a few minutes the first time)"
docker compose build torva
if ($LASTEXITCODE -ne 0) { Stop-Setup "the build failed; the reason is above." }

Step "2 of 4  Settings"
if (-not $Yes) {
    docker compose run --rm --no-deps -v "${PWD}:/setup" torva python -m server.setup_wizard --docker --dir /setup
    if ($LASTEXITCODE -ne 0) { Stop-Setup "nothing was saved. Run this again when you are ready." }
}
docker compose run --rm --no-deps torva python -m server.config_check
if ($LASTEXITCODE -ne 0) { Stop-Setup "fix the lines marked PROBLEM in .env, then run setup.ps1 -Yes" }

Step "3 of 4  Speech models"
docker compose run --rm --no-deps torva python -m server.fetch_models
if ($LASTEXITCODE -ne 0) { Stop-Setup "the models could not be downloaded. Run this again; finished files are kept." }

Step "4 of 4  Starting"
if (Select-String -Path .env -Pattern '^COMPOSE_PROFILES=.*llm' -Quiet) {
    Write-Host "The bundled language model is downloaded now, about 2 GB (plus the Ollama image on a first install). To watch: docker compose logs -f ollama"
}
docker compose up -d --wait
if ($LASTEXITCODE -ne 0) { Stop-Setup "Torva did not come up. The reason is in: docker compose logs torva" }

$port = (docker compose port torva 8765) -replace '.*:', ''
$route = Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object { $_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1
$address = (Get-NetIPAddress -InterfaceIndex $route.InterfaceIndex -AddressFamily IPv4 | Select-Object -First 1).IPAddress
Write-Host @"

Torva is running.

  Try it now      http://${address}:${port}
  On a display    open  http://${address}:${port}/app  in its browser to install the app
                  or over adb:  docker compose run --rm torva scripts/display.sh <address of the display> --install
  Change things   edit .env, then  docker compose up -d --force-recreate

If a display cannot reach it, allow port $port in the Windows firewall (as administrator):
  New-NetFirewallRule -DisplayName Torva -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow
"@
