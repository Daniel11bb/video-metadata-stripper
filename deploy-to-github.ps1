# Publishes this project to GitHub and turns on GitHub Pages for the web app.
#
# Run it in a normal PowerShell window (it opens a browser to log you in):
#     powershell -ExecutionPolicy Bypass -File .\deploy-to-github.ps1
#
# Safe to re-run: it skips whatever is already done.

$ErrorActionPreference = "Stop"
$repo = "video-metadata-stripper"

$env:Path += ";C:\Program Files\Git\cmd;C:\Program Files\GitHub CLI"
Set-Location $PSScriptRoot

# 1. Log in (opens a browser; only needed once on this machine).
gh auth status 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "`n== Logging you into GitHub (a browser window will open) ==" -ForegroundColor Cyan
    gh auth login --web --git-protocol https --scopes repo,workflow
    if ($LASTEXITCODE -ne 0) { throw "GitHub login failed" }
}

$user = (gh api user --jq .login)
Write-Host "`nSigned in as $user" -ForegroundColor Green

# 2. Create the repo and push. Pages is free only on public repos.
$exists = $false
gh repo view "$user/$repo" 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) { $exists = $true }

if (-not $exists) {
    Write-Host "== Creating public repo $user/$repo and pushing ==" -ForegroundColor Cyan
    gh repo create $repo --public --source=. --remote=origin --push
    if ($LASTEXITCODE -ne 0) { throw "could not create the repo" }
} else {
    Write-Host "== Repo already exists, pushing latest ==" -ForegroundColor Cyan
    git remote get-url origin 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { git remote add origin "https://github.com/$user/$repo.git" }
    git push -u origin main
}

# 3. Point Pages at GitHub Actions, which runs .github/workflows/pages.yml.
Write-Host "== Enabling GitHub Pages ==" -ForegroundColor Cyan
gh api -X POST "repos/$user/$repo/pages" -f build_type=workflow 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    # Already enabled from a previous run: just make sure it builds from Actions.
    gh api -X PUT "repos/$user/$repo/pages" -f build_type=workflow 2>$null | Out-Null
}

Write-Host "`nDone." -ForegroundColor Green
Write-Host "Your site will be live in a minute or two at:" -ForegroundColor Green
Write-Host "    https://$user.github.io/$repo/`n" -ForegroundColor White
Write-Host "Watch the deploy:  gh run watch"
Write-Host "If the page 404s at first, the Pages build is still running - give it a minute."
