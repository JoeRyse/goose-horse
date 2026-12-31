# Auto-update and Push New Track Cards to GitHub & Vercel
$ErrorActionPreference = "Stop"

$env:PATH = "C:\Users\joery\.node-bin;" + $env:PATH
$workspace = $PSScriptRoot

Write-Host "=========================================" -ForegroundColor Yellow
Write-Host "  EXACTA AI - AUTO UPDATE & GITHUB PUSH  " -ForegroundColor Yellow
Write-Host "=========================================" -ForegroundColor Yellow

# 1. Export static JSON cards
Write-Host "`n[1/3] Refreshing static track card data..." -ForegroundColor Cyan
& powershell -ExecutionPolicy Bypass -File "$workspace\export_static.ps1"

# 2. Build production bundle
Write-Host "`n[2/3] Building production web app..." -ForegroundColor Cyan
Set-Location "$workspace\frontend"
npm run build

# 3. Commit and push to GitHub
Write-Host "`n[3/3] Pushing updates to GitHub (JoeRyse/goose-horse)..." -ForegroundColor Cyan
Set-Location $workspace
git add .
git commit -m "update: Add new race cards ($(Get-Date -Format 'yyyy-MM-dd HH:mm'))"
# Pick up anything merged on GitHub first, otherwise the push is rejected
git pull --no-rebase --no-edit origin main
if ($LASTEXITCODE -ne 0) { throw "Could not merge the latest changes from GitHub. Nothing was pushed." }
git push origin main
if ($LASTEXITCODE -ne 0) { throw "GitHub rejected the push." }

Write-Host "`n✅ SUCCESS! New track cards pushed to GitHub." -ForegroundColor Green
Write-Host "🚀 Vercel will automatically update your live web app in ~30 seconds!" -ForegroundColor Green
