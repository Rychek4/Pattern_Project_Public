# Pattern installer for Windows.
#
#   Double-click install.cmd, or in a terminal:  .\install.cmd
#
# Creates a private Python environment in .\venv, installs the libraries,
# then asks a few questions. Safe to run again: it keeps your settings.

# Exit codes are checked by hand below. "Stop" would turn harmless warnings
# that tools print on their error stream into failures.
$ErrorActionPreference = "Continue"
Set-Location -LiteralPath $PSScriptRoot

function Test-SupportedPython {
    param([string] $Exe, [string[]] $PreArgs)
    try {
        $out = & $Exe @PreArgs -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $false }
        $parts = ([string]($out | Select-Object -First 1)).Trim().Split('.')
        if ($parts.Count -lt 2) { return $false }
        return ($parts[0] -eq '3' -and [int]$parts[1] -ge 11 -and [int]$parts[1] -le 13)
    } catch {
        return $false
    }
}

# --- Find a supported Python (3.11, 3.12 or 3.13) --------------------------
$candidates = @(
    @{ Exe = 'py';      PreArgs = @('-3.12') },
    @{ Exe = 'py';      PreArgs = @('-3.11') },
    @{ Exe = 'py';      PreArgs = @('-3.13') },
    @{ Exe = 'python';  PreArgs = @() },
    @{ Exe = 'python3'; PreArgs = @() }
)
$python = $null
foreach ($c in $candidates) {
    if (Get-Command $c.Exe -ErrorAction SilentlyContinue) {
        if (Test-SupportedPython -Exe $c.Exe -PreArgs $c.PreArgs) { $python = $c; break }
    }
}
if (-not $python) {
    Write-Host "Pattern needs Python 3.11, 3.12 or 3.13, and none was found."
    Write-Host ""
    Write-Host "Install Python 3.12 one of these ways, then run this installer again:"
    Write-Host "  - In a terminal:  winget install Python.Python.3.12"
    Write-Host "  - Or download it from https://www.python.org/downloads/windows/"
    Write-Host "    and tick 'Add python.exe to PATH' on the first screen."
    Write-Host ""
    Write-Host "(The 'python' that opens the Microsoft Store is a placeholder, not Python.)"
    exit 1
}
$found = & $python.Exe @($python.PreArgs) --version
Write-Host "Using $found"

# --- Virtual environment ----------------------------------------------------
$venvPython = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating the Python environment in .\venv ..."
    & $python.Exe @($python.PreArgs) -m venv venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        Write-Host "Could not create the Python environment in .\venv."
        exit 1
    }
}
& $venvPython -m pip install --quiet --upgrade pip

# --- Libraries --------------------------------------------------------------
Write-Host "Installing libraries. This downloads about 1 GB and takes several minutes."
& $venvPython -m pip install --quiet -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "Installing the libraries failed. The lines above say which one."
    Write-Host "Common causes: no internet connection, or a folder path that is very"
    Write-Host "long (move the Pattern folder to something short, such as C:\Pattern)."
    exit 1
}

# --- Questions --------------------------------------------------------------
if ($env:PATTERN_SKIP_SETUP -eq '1') {
    Write-Host "Libraries installed. Skipping the questions (PATTERN_SKIP_SETUP=1)."
    exit 0
}
& $venvPython -m installer setup @args
exit $LASTEXITCODE
