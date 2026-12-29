# Launch Paper Workbench Electron Desktop Client
param(
    [switch]$Dev,
    [int]$Port = 8765
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$FrontendDir = Join-Path $Root "frontend"
$DesktopDir = Join-Path $Root "desktop"
$DistIndex = Join-Path $FrontendDir "dist\index.html"

if (-not $Dev -and -not (Test-Path $DistIndex)) {
    Write-Host "Building frontend bundle first..."
    Set-Location $FrontendDir
    npm run build
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Remove-Item Env:ELECTRON_RUN_AS_NODE -ErrorAction SilentlyContinue
$env:PW_PORT = "$Port"
if ($Dev) {
    $env:PW_DEV = "1"
    Start-Process pwsh -ArgumentList "-NoExit", "-Command", "Set-Location '$FrontendDir'; npm run dev"
}

Set-Location $DesktopDir
npm start
