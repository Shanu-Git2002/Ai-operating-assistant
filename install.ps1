# ──────────────────────────────────────────────────────────────────────────────
# AI Operating Assistant — one-line installer for Windows
#
# Open PowerShell and run:
#
#   irm https://raw.githubusercontent.com/Shanu-Git2002/Ai-operating-assistant/main/install.ps1 | iex
#
# What it does:
#   1. Finds Python 3.11–3.13 (tells you where to get it if missing)
#   2. Clones the repository into %USERPROFILE%\Ai-operating-assistant (or updates it)
#   3. Creates an isolated .venv and runs the project's own setup.py inside it
#   4. Puts "AI Operating Assistant" in your Start Menu and on the Desktop
# ──────────────────────────────────────────────────────────────────────────────
$ErrorActionPreference = "Stop"

$RepoUrl    = "https://github.com/Shanu-Git2002/Ai-operating-assistant.git"
$InstallDir = Join-Path $env:USERPROFILE "Ai-operating-assistant"

function Say($msg)  { Write-Host "`n> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "OK  $msg" -ForegroundColor Green }
function Fail($msg) { Write-Host "`nX  $msg" -ForegroundColor Red; exit 1 }

# ── 1. Python 3.11–3.13 ───────────────────────────────────────────────────────
Say "Checking Python..."
$PyExe = $null; $PyArgs = @()
foreach ($candidate in @(
    ,@("py", "-3.13") ,@("py", "-3.12") ,@("py", "-3.11")
    ,@("python3.13") ,@("python3.12") ,@("python3.11") ,@("python"))) {
    $exe  = $candidate[0]
    $vArg = if ($candidate.Count -gt 1) { @($candidate[1]) } else { @() }
    if (Get-Command $exe -ErrorAction SilentlyContinue) {
        & $exe @vArg -c "import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { $PyExe = $exe; $PyArgs = $vArg; break }
    }
}
if (-not $PyExe) {
    Fail "Python 3.11+ not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this installer again."
}
$ver = & $PyExe @PyArgs --version
Ok "Using $ver"

# ── git ───────────────────────────────────────────────────────────────────────
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Say "Installing Git..."
        winget install --id Git.Git -e --silent --accept-package-agreements --accept-source-agreements
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                    [Environment]::GetEnvironmentVariable("Path", "User")
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Fail "Git not found. Install it from https://git-scm.com/download/win, then run this installer again."
    }
}

# ── 2. Get the code ───────────────────────────────────────────────────────────
if (Test-Path (Join-Path $InstallDir ".git")) {
    Say "Existing install found - updating $InstallDir..."
    git -C $InstallDir pull --ff-only
    if ($LASTEXITCODE -ne 0) { Write-Host "Could not fast-forward (local changes?). Continuing with the current copy." -ForegroundColor Yellow }
} else {
    Say "Cloning into $InstallDir..."
    git clone --depth 1 $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { Fail "git clone failed." }
}
Set-Location $InstallDir

# ── 3. Virtual environment + project setup ────────────────────────────────────
$VenvPy = Join-Path $InstallDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Say "Creating virtual environment..."
    & $PyExe @PyArgs -m venv .venv
}
Say "Installing dependencies (this is the long part - a few minutes)..."
& $VenvPy -m pip install --upgrade pip --quiet
& $VenvPy setup.py
if ($LASTEXITCODE -ne 0) { Fail "setup.py reported an error - scroll up for details." }

# ── 4. Launcher + shortcuts ───────────────────────────────────────────────────
Say "Creating shortcuts..."
$PyW = Join-Path $InstallDir ".venv\Scripts\pythonw.exe"   # no console window

$Launcher = Join-Path $InstallDir "AI Operating Assistant.bat"
"@echo off`ncd /d `"$InstallDir`"`nstart `"`" `"$PyW`" main.py" | Set-Content -Path $Launcher -Encoding ASCII

$Shell = New-Object -ComObject WScript.Shell
foreach ($where in @([Environment]::GetFolderPath("Desktop"),
                     (Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs"))) {
    $lnk = $Shell.CreateShortcut((Join-Path $where "AI Operating Assistant.lnk"))
    $lnk.TargetPath       = $PyW
    $lnk.Arguments        = "main.py"
    $lnk.WorkingDirectory = $InstallDir
    $lnk.Description      = "Voice-first AI that runs your computer"
    $lnk.Save()
}

Write-Host "`n======================================================" -ForegroundColor Green
Ok "Installed! Start it from the Start Menu or Desktop: 'AI Operating Assistant'"
Write-Host "`nFirst launch asks for your free Gemini API key (aistudio.google.com)."
Write-Host "Install folder: $InstallDir"
