# 병합 전 검사: 린트 + 단위 테스트. 실패하면 종료 코드 1.
$ErrorActionPreference = "Stop"
$py = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"

& $py -m ruff check .
if ($LASTEXITCODE -ne 0) { exit 1 }

& $py -m pytest -q
if ($LASTEXITCODE -ne 0) { exit 1 }

Write-Host "check ok"
