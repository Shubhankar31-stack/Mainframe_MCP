param(
    [switch]$ResetData
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$CopyDir  = Join-Path $RepoRoot "cobol\copybooks"
$SrcDir   = Join-Path $RepoRoot "cobol\src"
$WrapDir  = Join-Path $RepoRoot "cobol\src\wrappers"
$BinDir   = Join-Path $RepoRoot "build\bin"
$DataFile = Join-Path $RepoRoot "cobol\data\accounts.dat"

$CobcCmd = Get-Command cobc -ErrorAction SilentlyContinue
if (-not $CobcCmd -and $env:COBC_PATH -and (Test-Path $env:COBC_PATH)) {
    $CobcPath = $env:COBC_PATH
} elseif ($CobcCmd) {
    $CobcPath = $CobcCmd.Source
} else {
    Write-Host "ERROR: GnuCOBOL compiler 'cobc' was not found on PATH." -ForegroundColor Red
    Write-Host ""
    Write-Host "Windows installation options:" -ForegroundColor Yellow
    Write-Host "  1. MSYS2 UCRT64 (recommended):"
    Write-Host "     winget install MSYS2.MSYS2"
    Write-Host "     # In MSYS2 UCRT64 shell:"
    Write-Host "     pacman -S --noconfirm mingw-w64-ucrt-x86_64-gnucobol"
    Write-Host "     # Add C:\msys64\ucrt64\bin to your User PATH"
    Write-Host "  2. Prebuilt zip: extract GnuCOBOL to C:\GnuCOBOL and add C:\GnuCOBOL\bin to PATH."
    Write-Host ""
    Write-Host "To run temporarily without cobc, set MAINFRAME_MODE=mock." -ForegroundColor Cyan
    exit 1
}

Write-Host "Using cobc: $CobcPath"
& $CobcPath --version | Select-Object -First 2

# MSYS2 GnuCOBOL needs COB_CONFIG_DIR/COB_COPY_DIR when run outside MSYS2 bash.
$CobcPrefix = Split-Path -Parent (Split-Path -Parent $CobcPath)
$DefaultCfgDir = Join-Path $CobcPrefix "share\gnucobol\config"
$DefaultCpyDir = Join-Path $CobcPrefix "share\gnucobol\copy"
if (-not $env:COB_CONFIG_DIR -and (Test-Path $DefaultCfgDir)) {
    $env:COB_CONFIG_DIR = $DefaultCfgDir
}
if (-not $env:COB_COPY_DIR -and (Test-Path $DefaultCpyDir)) {
    $env:COB_COPY_DIR = $DefaultCpyDir
}

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$Programs = @("ACCTBAL", "FUNDXFER")
foreach ($Prog in $Programs) {
    $Driver = Join-Path $WrapDir "${Prog}_DRV.cbl"
    $Source = Join-Path $SrcDir "${Prog}.cbl"
    $OutExe = Join-Path $BinDir "${Prog}.exe"

    Write-Host "Compiling $Prog -> $OutExe ..."
    & $CobcPath -x -fixed -fsign=ASCII -I $CopyDir -o $OutExe $Driver $Source
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Compilation failed for $Prog (exit code $LASTEXITCODE)." -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

if ($ResetData) {
    $Seed = (
        "10234     Alice Johnson                 00002500000A00" +
        "10999     Bob Martinez                  00001000000A00" +
        "10500     Carol Chen                    00000500000F00"
    )
    [System.IO.File]::WriteAllBytes($DataFile, [System.Text.Encoding]::ASCII.GetBytes($Seed))
    Write-Host "Reset seed data: $DataFile ($($Seed.Length) bytes)"
}

Write-Host "Build complete. Binaries are in $BinDir" -ForegroundColor Green
