<#
Set up worklog-relay on native Windows. Safe to run again: it never overwrites settings.

  powershell -ExecutionPolicy Bypass -File install.ps1 [-Project NAME] [-NoPath]

  -Project NAME   also create projects\NAME.toml from the example
  -NoPath         don't add this folder to your user PATH
#>
param(
    [string]$Project = "",
    [switch]$NoPath
)
$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot

function Step($text) { Write-Host "  $text" }
function Fail($text) { Write-Host $text -ForegroundColor Red; exit 1 }

if ($Project -and $Project -notmatch '^[A-Za-z0-9_.-]+$') {
    Fail "Project names may contain only letters, digits, '.', '_' and '-'."
}

Write-Host "Checking requirements"
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail "Git is required: https://git-scm.com/download/win" }
# The Microsoft Store placeholder 'python' exists but can't run scripts; test it properly.
$version = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $version) {
    Fail "Python 3.9 or newer is required. Install it from https://www.python.org/downloads/ and tick 'Add python.exe to PATH'."
}
if ([version]$version -lt [version]"3.9") { Fail "Python 3.9 or newer is required; found $version." }
Step "Python $version, $(git --version)"

$packages = @("tzdata")
if ([version]$version -lt [version]"3.11") { $packages += "tomli" }
Step "Installing $($packages -join ', ')"
& python -m pip install --user --quiet @packages
if ($LASTEXITCODE -ne 0) { Fail "Could not install $($packages -join ', '). Run: python -m pip install $($packages -join ' ')" }
$agents = @("claude", "codex", "gemini", "copilot", "cursor-agent", "opencode") | Where-Object { Get-Command $_ -ErrorAction SilentlyContinue }
if ($agents) { Step "Coding agent CLIs found: $($agents -join ', ') (Work Done summaries; [summary] agent picks one)" }
else { Step "No coding agent CLI found: Work Done will list commit messages (optional)" }

Write-Host "Preparing $Root"
$local = Join-Path $Root ".local"
New-Item -ItemType Directory -Force -Path $local, (Join-Path $Root "projects") | Out-Null
# Credentials and state: readable only by you.
& icacls $local /inheritance:r /grant:r "${env:USERNAME}:(OI)(CI)F" | Out-Null
Step ".local\ (credentials and state, private to you)"

function Copy-Example($from, $to) {
    $target = Join-Path $Root $to
    if (Test-Path $target) { Step "$to exists, left unchanged" }
    else { Copy-Item (Join-Path $Root $from) $target; Step "created $to from $from" }
}
Copy-Example "defaults.example.toml" "defaults.toml"
if ($Project) { Copy-Example "project.example.toml" "projects\$Project.toml" }

if (-not $NoPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @($userPath -split ";" | Where-Object { $_ })
    if ($parts -notcontains $Root) {
        [Environment]::SetEnvironmentVariable("Path", (($parts + $Root) -join ";"), "User")
        Step "added $Root to your user PATH (open a new terminal to use it)"
    } else {
        Step "$Root is already on your PATH"
    }
}

Write-Host @"

Done. Next steps (details in README.md, "Configuration"):
  1. Edit defaults.toml: jira_site, timezone, reporter, issue types.
  2. Create projects\NAME.toml: install.ps1 -Project NAME, then set repo, project key and the rest.
  3. Create .local\jira.json with your Jira email and API token.
  4. Optional, Google Chat: save the OAuth client as .local\google.json and run: task-report authorize
  4b. Optional, plain-language summaries: install and sign in to a coding agent CLI (claude, codex, gemini, copilot, cursor-agent, opencode)
  5. Check the setup offline: python tests\workflow.py
"@
