# Creates .env from .env.example (if missing) and fills platform secrets that are still placeholders or missing
# (JWT_SECRET, INTERNAL_SERVICE_TOKEN, DB_PASSWORD, ADMIN_PASSWORD) with random values.
# It never prints secret values and never touches the Azure keys - fill those in yourself.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root '.env'
$example = Join-Path $root '.env.example'

if (-not (Test-Path $envFile)) { Copy-Item $example $envFile; Write-Host 'Created .env from .env.example' }

function New-Secret([int]$bytes) {
    $b = New-Object byte[] $bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    return ([System.BitConverter]::ToString($b) -replace '-', '').ToLower()
}

$lines = [System.Collections.Generic.List[string]](Get-Content $envFile)
$generated = @{
    'JWT_SECRET'             = (New-Secret 32)
    'INTERNAL_SERVICE_TOKEN' = (New-Secret 24)
    'DB_PASSWORD'            = (New-Secret 16)
    'ADMIN_PASSWORD'         = ('Adm1n-' + (New-Secret 6))
}
foreach ($key in $generated.Keys) {
    $idx = -1
    for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match "^$key=") { $idx = $i } }
    $current = if ($idx -ge 0) { $lines[$idx].Substring($key.Length + 1) } else { '' }
    if ($current -eq '' -or $current -match '<|change-this|replace-me') {
        $entry = "$key=$($generated[$key])"
        if ($idx -ge 0) { $lines[$idx] = $entry } else { $lines.Add($entry) }
        Write-Host "Generated $key"
    } else { Write-Host "Kept existing $key" }
}
foreach ($key in @('ADMIN_EMAIL=admin@aurora.bank', 'EMBEDDING_DIM=1536', 'PROMPT_RAG_VERSION=3.0', 'EXPLAIN_TEMPERATURE=0.3', 'ESCALATION_CONFIDENCE=0.5', 'PRICE_INPUT_PER_1M=0.15', 'PRICE_OUTPUT_PER_1M=0.60', 'PRICE_EMBEDDING_PER_1M=0.02')) {
    $name = $key.Split('=')[0]
    if (-not ($lines | Where-Object { $_ -match "^$name=" })) { $lines.Add($key); Write-Host "Added $name" }
}
Set-Content -Path $envFile -Value $lines -Encoding ascii
Write-Host ''
Write-Host 'Done. Now set AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY and AZURE_STORAGE_CONNECTION_STRING in .env.'
Write-Host 'Your admin password is in .env (ADMIN_PASSWORD).'
