# First-time setup. Idempotent — safe to re-run.
#
# Usage:
#   .\scripts\setup.ps1
#
# What it does:
#   1. Copies .env.example -> .env if .env is missing
#   2. Generates and writes FERNET_KEY if empty
#   3. Generates a fresh webhook_secret you can paste into GitLab (only printed; not saved)
#   4. Brings up the stack and runs migrations
#   5. Prints next steps (gitlab setup + ngrok)

$ErrorActionPreference = "Stop"

if (-not (Test-Path ".env")) {
    Copy-Item .env.example .env
    Write-Host "[setup] created .env from .env.example" -ForegroundColor Green
}

$envContent = Get-Content .env -Raw
if ($envContent -notmatch "FERNET_KEY=\S") {
    Write-Host "[setup] FERNET_KEY is empty, generating one..." -ForegroundColor Yellow
    docker compose run --rm app python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" |
        Tee-Object -Variable fernetKey | Out-Null
    $fernetKey = $fernetKey.Trim()
    (Get-Content .env) -replace "^FERNET_KEY=.*$", "FERNET_KEY=$fernetKey" | Set-Content .env
    Write-Host "[setup] FERNET_KEY written into .env" -ForegroundColor Green
}

$webhookSecret = docker compose run --rm app python -c "import secrets; print(secrets.token_urlsafe(32))"
$webhookSecret = $webhookSecret.Trim()
Write-Host ""
Write-Host "[setup] suggested webhook_secret (use this in GitLab and POST /api/repos):" -ForegroundColor Cyan
Write-Host "    $webhookSecret" -ForegroundColor White
Write-Host ""

Write-Host "[setup] bringing up the stack..." -ForegroundColor Yellow
docker compose up -d
docker compose exec app alembic upgrade head

Write-Host ""
Write-Host "[setup] DONE. Next steps:" -ForegroundColor Green
Write-Host "  1. Open http://localhost:8000/ (should show the UI)."
Write-Host "  2. Set GEMINI_API_KEY in .env (free tier: https://aistudio.google.com/apikey),"
Write-Host "     then: docker compose up -d --force-recreate worker"
Write-Host "  3. Follow docs/gitlab_setup.md to connect your repo + ngrok + webhook."
