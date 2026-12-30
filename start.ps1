# Launch Paper Workbench (backend + built frontend or dev mode)
param(
    [switch]$Dev,
    [int]$Port = 8765
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendDir = Join-Path $Root "backend"
$FrontendDir = Join-Path $Root "frontend"

$env:PW_PORT = "$Port"
if ($Dev) {
    Write-Host "Starting backend on http://127.0.0.1:$Port and Vite dev server on http://127.0.0.1:5173 ..."
    Start-Process pwsh -ArgumentList "-NoExit", "-Command", "Set-Location '$BackendDir'; uv run uvicorn app.main:app --host 127.0.0.1 --port $Port --reload"
    Start-Process pwsh -ArgumentList "-NoExit", "-Command", "Set-Location '$FrontendDir'; npm run dev"
} else {
    Write-Host "Starting Paper Workbench on http://127.0.0.1:$Port ..."
    Set-Location $BackendDir
    uv run uvicorn app.main:app --host 127.0.0.1 --port $Port
}
