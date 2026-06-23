# Switch LLM provider end-to-end.
#
# Usage:
#   .\scripts\switch_llm.ps1 -Provider mock   -ProjectId 82728559 -ResponsesPath /app/tests/fixtures/mock_responses/two_iter_calculator.json
#   .\scripts\switch_llm.ps1 -Provider gemini -ProjectId 82728559
#   .\scripts\switch_llm.ps1 -Provider anthropic -ProjectId 82728559
#
# Handles the three gotchas we learnt the hard way:
#   1. Updates LLM_PROVIDER (and optionally MOCK_RESPONSES_PATH) in .env
#   2. Updates repositories.llm_provider in the DB (without this, the per-repo
#      value still wins for non-mock providers)
#   3. Re-creates the worker so env vars are re-read (restart is not enough)
#   4. Resets the mock cursor when switching TO mock

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("mock", "gemini", "anthropic")]
    [string]$Provider,

    [Parameter(Mandatory = $true)]
    [int]$ProjectId,

    [string]$ResponsesPath
)

$ErrorActionPreference = "Stop"

if ($Provider -eq "mock" -and -not $ResponsesPath) {
    Write-Host "ERROR: -ResponsesPath required when -Provider mock" -ForegroundColor Red
    exit 1
}

# 1. .env
(Get-Content .env) -replace "^LLM_PROVIDER=.*$", "LLM_PROVIDER=$Provider" | Set-Content .env
if ($Provider -eq "mock") {
    if ((Get-Content .env -Raw) -match "MOCK_RESPONSES_PATH=") {
        (Get-Content .env) -replace "^MOCK_RESPONSES_PATH=.*$", "MOCK_RESPONSES_PATH=$ResponsesPath" | Set-Content .env
    } else {
        Add-Content .env "MOCK_RESPONSES_PATH=$ResponsesPath"
    }
}
Write-Host "[switch] .env updated: LLM_PROVIDER=$Provider" -ForegroundColor Green

# 2. DB
docker compose exec postgres psql -U healer -d healer -c "UPDATE repositories SET llm_provider='$Provider' WHERE gitlab_project_id=$ProjectId;"

# 3. Worker
docker compose up -d --force-recreate worker
Write-Host "[switch] worker recreated" -ForegroundColor Green

# 4. Mock cursor
if ($Provider -eq "mock") {
    docker compose exec worker sh -c 'rm -f /workdir/mock_cursor.txt'
    Write-Host "[switch] mock_cursor.txt cleared" -ForegroundColor Green
}

Write-Host ""
Write-Host "[switch] done. Verify:" -ForegroundColor Cyan
Write-Host "  docker compose exec worker sh -c 'echo LLM_PROVIDER=`$LLM_PROVIDER'"
