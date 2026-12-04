<#
.SYNOPSIS
    Install NICO from this checkout on native Windows.

.DESCRIPTION
    Thin bootstrap around `nico install apply`. It does not clone the
    repository, download Ollama or register anything by itself: it checks uv,
    makes sure the environment exists, then hands off to the Python installer,
    which reports every prerequisite and only changes what it is asked to.

    No administrator rights are needed. The optional logon task is per-user
    (ONLOGON, LIMITED) and the shim lives under %LOCALAPPDATA%\NICO.

.PARAMETER Service
    Register the per-user logon task that runs `nico serve` at sign-in.

.PARAMETER Startup
    Write a Startup-folder entry instead of a scheduled task.

.PARAMETER Pull
    Run `ollama pull` for the configured model (multi-GB download).

.PARAMETER AddToPath
    Append %LOCALAPPDATA%\NICO\bin to the user PATH.

.PARAMETER Force
    Replace an existing config/shim instead of leaving them untouched.

.PARAMETER DryRun
    Print the steps without writing or running anything.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\nico-install.ps1 -DryRun

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\nico-install.ps1 -Service
#>

[CmdletBinding()]
param(
    [switch] $Service,
    [switch] $Startup,
    [switch] $Pull,
    [switch] $AddToPath,
    [switch] $Force,
    [switch] $DryRun
)

$ErrorActionPreference = 'Stop'

function Write-Info ($msg) { Write-Host "[info]  $msg" -ForegroundColor Cyan }
function Write-Ok   ($msg) { Write-Host "[ok]    $msg" -ForegroundColor Green }
function Write-Fail ($msg) { Write-Host "[fail]  $msg" -ForegroundColor Red; exit 1 }

if ($PSVersionTable.Platform -and $PSVersionTable.Platform -ne 'Win32NT') {
    Write-Fail "This script is for native Windows. On Linux/macOS use deploy/systemd or deploy/launchd."
}

if ($Service -and $Startup) {
    Write-Fail "Choose either -Service or -Startup, not both."
}

Write-Info "Checking uv..."
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    $uvFallback = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if (Test-Path -LiteralPath $uvFallback) {
        $uvPath = $uvFallback
    } else {
        Write-Fail @"
uv is not installed. Install it first:

    irm https://astral.sh/uv/install.ps1 | iex

then open a new PowerShell and re-run this script.
"@
    }
} else {
    $uvPath = $uvCmd.Source
}
Write-Ok "uv ($uvPath)"

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not (Test-Path -LiteralPath (Join-Path $repo 'pyproject.toml'))) {
    Write-Fail "No pyproject.toml at $repo - run this script from the repository checkout."
}
Write-Info "Repository: $repo"

if (-not (Test-Path -LiteralPath (Join-Path $repo '.venv'))) {
    Write-Info "Creating the environment (uv sync)..."
    Push-Location $repo
    try {
        & $uvPath sync
        if ($LASTEXITCODE -ne 0) { Write-Fail "uv sync failed with exit code $LASTEXITCODE." }
    } finally { Pop-Location }
    Write-Ok "Environment ready"
}

$installArgs = @('run', '--project', $repo, 'nico', 'install', 'apply')
if (-not $DryRun) { $installArgs += '--yes' } else { $installArgs += '--dry-run' }
if ($Force)     { $installArgs += '--force' }
if ($Pull)      { $installArgs += '--pull' }
if ($AddToPath) { $installArgs += '--path' }
if ($Service)   { $installArgs += '--service' }
if ($Startup)   { $installArgs += '--startup' }

Write-Info "Running: uv $($installArgs -join ' ')"
& $uvPath @installArgs
if ($LASTEXITCODE -ne 0) { Write-Fail "nico install apply exited $LASTEXITCODE." }

Write-Host ""
if ($DryRun) {
    Write-Host "  Dry run only - nothing was written. Re-run without -DryRun to apply."
} else {
    $shim = Join-Path (Join-Path $env:LOCALAPPDATA 'NICO') 'bin\nico.cmd'
    Write-Host "  Run it:  $shim status"
    if ($AddToPath) {
        Write-Host "  PATH was updated - open a NEW PowerShell before typing 'nico'." -ForegroundColor Yellow
    } else {
        Write-Host "  Tip: re-run with -AddToPath to put nico.cmd on your user PATH."
    }
}
Write-Host ""
