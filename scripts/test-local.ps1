# Full-stack CI test WITHOUT Azure credentials: runs docker-compose.yml + tests/docker-compose.test.yml
# (Azurite emulator instead of Azure Blob, deterministic mock instead of Azure OpenAI), seeds documents,
# runs the unit tests and the end-to-end smoke tests, then tears everything down.
# The graded deployment is plain `docker compose up` with real Azure services - this script is only for CI.
param([switch]$KeepRunning)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

$bytes = New-Object byte[] 32
[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$env:TEST_AZURITE_KEY = [Convert]::ToBase64String($bytes)   # throwaway emulator key, never stored
$compose = @('compose', '-p', 'aurora-test', '-f', 'docker-compose.yml', '-f', 'tests/docker-compose.test.yml')

if (-not (Test-Path .env)) { & "$PSScriptRoot/setup-env.ps1" }

docker @compose up -d --build --wait
docker @compose run --rm seed
docker @compose exec -T ai-assistant-service python -m pytest -q
docker @compose --profile test run --rm smoke
$code = $LASTEXITCODE
if (-not $KeepRunning) { docker @compose down -v }
exit $code
