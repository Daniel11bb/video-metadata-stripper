# Publishes this project to GitHub and turns on GitHub Pages for the web app.
#
# Run it in a normal PowerShell window (it opens a browser to log you in):
#     powershell -ExecutionPolicy Bypass -File .\deploy-to-github.ps1
#
# Safe to re-run: it skips whatever is already done.
#
# NOTE: no `$ErrorActionPreference = "Stop"` here on purpose. Windows PowerShell
# turns anything a native exe writes to stderr into a terminating error under
# that setting, and `gh auth status` writes "not logged in" to stderr — which is
# the normal, expected answer we are testing for, not a failure.

$repo = "video-metadata-stripper"
$env:Path += ";C:\Program Files\Git\cmd;C:\Program Files\GitHub CLI"
Set-Location $PSScriptRoot

function Fail($msg) {
    Write-Host "`n$msg`n" -ForegroundColor Red
    exit 1
}

# --- 1. Log in (opens a browser; only needed once on this machine) -----------
gh auth status *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "`n== Logging you into GitHub ==" -ForegroundColor Cyan
    Write-Host "A browser will open. Paste the code shown below into it.`n"
    gh auth login --web --git-protocol https --scopes repo,workflow
    if ($LASTEXITCODE -ne 0) { Fail "GitHub login did not finish. Run the script again." }
}

$user = (gh api user --jq .login)
if ($LASTEXITCODE -ne 0 -or -not $user) { Fail "Could not read your GitHub username." }
Write-Host "`nSigned in as $user" -ForegroundColor Green

# --- 2. Create the repo and push (Pages is free only on public repos) --------
gh repo view "$user/$repo" *> $null
$exists = ($LASTEXITCODE -eq 0)

if (-not $exists) {
    Write-Host "== Creating public repo $user/$repo and pushing ==" -ForegroundColor Cyan
    gh repo create $repo --public --source=. --remote=origin --push
    if ($LASTEXITCODE -ne 0) { Fail "Could not create the repo." }
} else {
    Write-Host "== Repo exists, pushing the latest code ==" -ForegroundColor Cyan
    git remote get-url origin *> $null
    if ($LASTEXITCODE -ne 0) { git remote add origin "https://github.com/$user/$repo.git" }
    git push -u origin main
    if ($LASTEXITCODE -ne 0) { Fail "Push failed." }
}

# --- 3. Point Pages at GitHub Actions, which runs .github/workflows/pages.yml -
Write-Host "== Turning on GitHub Pages ==" -ForegroundColor Cyan
gh api -X POST "repos/$user/$repo/pages" -f build_type=workflow *> $null
if ($LASTEXITCODE -ne 0) {
    # Already enabled by an earlier run: just make sure it builds from Actions.
    gh api -X PUT "repos/$user/$repo/pages" -f build_type=workflow *> $null
}

Write-Host "`nDone." -ForegroundColor Green
Write-Host "Your site will be live in a minute or two at:" -ForegroundColor Green
Write-Host "    https://$user.github.io/$repo/`n" -ForegroundColor White
Write-Host 'Watch the build finish:   gh run watch'
Write-Host 'A 404 at first just means the build is still running. Wait a minute, refresh.'
