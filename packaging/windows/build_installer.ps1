<#
.SYNOPSIS
    Build the lightweight Windows installer (.exe) for 溯光 (Aletheia Nexus).

.DESCRIPTION
    Stages embedded Python 3.12.10, locked cp312/win_amd64 wheels for aletheia-nexus[ui,ocr],
    Poppler (pdftoppm), and Tesseract (eng + chi_sim) into an isolated build directory,
    then compiles packaging/windows/aletheia-nexus.iss with Inno Setup 6 (ISCC.exe).
    Does NOT bundle Chromium (~700 MB saved).

.PARAMETER OutDir
    Isolated build/output directory (defaults to <repo>\dist\windows).

.PARAMETER AssetCacheDir
    Directory to cache downloaded archives across builds (defaults to <OutDir>\cache).

.PARAMETER TesseractDir
    Path to an existing Tesseract-OCR installation (defaults to C:\Program Files\Tesseract-OCR).

.PARAMETER SkipDownload
    Reuse cached archives in -AssetCacheDir without accessing the network (still verifies SHA-256).
#>
param(
    [string]$OutDir = "",
    [string]$AssetCacheDir = "",
    [string]$TesseractDir = "C:\Program Files\Tesseract-OCR",
    [switch]$SkipDownload
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $RepoRoot "dist\windows"
}
$OutDir = [System.IO.Path]::GetFullPath($OutDir)
if ([string]::IsNullOrWhiteSpace($AssetCacheDir)) {
    $AssetCacheDir = Join-Path $OutDir "cache"
}
$AssetCacheDir = [System.IO.Path]::GetFullPath($AssetCacheDir)

$StagingDir = Join-Path $OutDir "staging"
$WheelDir = Join-Path $OutDir "wheelhouse"
$InstallerOutDir = Join-Path $OutDir "installer"

New-Item -ItemType Directory -Force -Path $OutDir, $AssetCacheDir, $WheelDir, $InstallerOutDir | Out-Null

# Pinned official upstream assets & SHA-256 digests
$PythonEmbedVersion = "3.12.10"
$PythonEmbedUrl = "https://www.python.org/ftp/python/$PythonEmbedVersion/python-$PythonEmbedVersion-embed-amd64.zip"
$PythonEmbedSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"

$PopplerTag = "v26.09.0-0"
$PopplerFile = "Release-26.09.0-0.zip"
$PopplerUrl = "https://github.com/oschwartz10612/poppler-windows/releases/download/$PopplerTag/$PopplerFile"
$PopplerSha256 = "7a6f256a0ddf7536182246a5733331bf4677cbcc34f4663774947ad34556c8d0"

$ChiSimUrl = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/chi_sim.traineddata"
$ChiSimSha256 = "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730"

function Resolve-PipInvoker {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($ver in @("-3.14", "-3.13", "-3.12", "-3.11")) {
            try {
                & py $ver -m pip --version 2>$null | Out-Null
                if ($LASTEXITCODE -eq 0) {
                    return @{ Exe = "py"; PrefixArgs = @($ver, "-m", "pip") }
                }
            } catch {}
        }
    }
    foreach ($candidate in @(
        (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
        "python"
    )) {
        try {
            & $candidate -m pip --version 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) {
                return @{ Exe = $candidate; PrefixArgs = @("-m", "pip") }
            }
        } catch {}
    }
    throw "A Python interpreter with pip is required to build the wheelhouse."
}

function Resolve-IsccPath {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    foreach ($path in $candidates) {
        if (Test-Path -LiteralPath $path) {
            return $path
        }
    }
    throw "Inno Setup 6 (ISCC.exe) not found. Install via: winget install --id JRSoftware.InnoSetup --scope user --silent"
}

function Assert-FileSha256 {
    param(
        [string]$Path,
        [string]$ExpectedSha256
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing expected file: $Path"
    }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $ExpectedSha256.ToLowerInvariant()) {
        throw "SHA-256 mismatch for ${Path}: expected $ExpectedSha256, got $actual"
    }
}

function Ensure-VerifiedAsset {
    param(
        [string]$Url,
        [string]$Destination,
        [string]$ExpectedSha256
    )
    if (Test-Path -LiteralPath $Destination) {
        try {
            Assert-FileSha256 -Path $Destination -ExpectedSha256 $ExpectedSha256
            Write-Host "Using cached verified asset: $Destination"
            return
        } catch {
            if ($SkipDownload) {
                throw
            }
            Write-Warning "Cached asset failed SHA-256 verification; re-downloading: $Destination"
            Remove-Item -LiteralPath $Destination -Force
        }
    } elseif ($SkipDownload) {
        throw "SkipDownload specified but cached asset is missing: $Destination"
    }

    Write-Host "Downloading $Url -> $Destination"
    $tmpPath = "$Destination.part"
    if (Test-Path -LiteralPath $tmpPath) {
        Remove-Item -LiteralPath $tmpPath -Force
    }
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
        $ProgressPreference = "SilentlyContinue"
        Invoke-WebRequest -Uri $Url -OutFile $tmpPath -UseBasicParsing -TimeoutSec 120
        Assert-FileSha256 -Path $tmpPath -ExpectedSha256 $ExpectedSha256
        Move-Item -LiteralPath $tmpPath -Destination $Destination -Force
    } finally {
        if (Test-Path -LiteralPath $tmpPath) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
    }
}

# Read project version from pyproject.toml
$PyprojectContent = Get-Content -LiteralPath (Join-Path $RepoRoot "pyproject.toml") -Raw -Encoding UTF8
if ($PyprojectContent -notmatch '(?m)^version\s*=\s*"([^"]+)"') {
    throw "Could not parse project version from pyproject.toml"
}
$AppVersion = $Matches[1]
Write-Host "Building Aletheia Nexus Windows installer version $AppVersion"

$Pip = Resolve-PipInvoker
$Iscc = Resolve-IsccPath
Write-Host "Using pip: $($Pip.Exe) $($Pip.PrefixArgs -join ' ')"
Write-Host "Using ISCC: $Iscc"

if (-not (Test-Path -LiteralPath (Join-Path $TesseractDir "tesseract.exe"))) {
    throw "Tesseract not found at $TesseractDir. Pass -TesseractDir or install UB-Mannheim.TesseractOCR."
}

$PythonZip = Join-Path $AssetCacheDir "python-$PythonEmbedVersion-embed-amd64.zip"
$PopplerZip = Join-Path $AssetCacheDir $PopplerFile
$ChiSimFile = Join-Path $AssetCacheDir "chi_sim.traineddata"

Ensure-VerifiedAsset -Url $PythonEmbedUrl -Destination $PythonZip -ExpectedSha256 $PythonEmbedSha256
Ensure-VerifiedAsset -Url $PopplerUrl -Destination $PopplerZip -ExpectedSha256 $PopplerSha256
Ensure-VerifiedAsset -Url $ChiSimUrl -Destination $ChiSimFile -ExpectedSha256 $ChiSimSha256

# Clean staging & wheelhouse
if (Test-Path -LiteralPath $StagingDir) {
    Remove-Item -LiteralPath $StagingDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $StagingDir | Out-Null

# 1. Extract embedded Python 3.12
$PythonStage = Join-Path $StagingDir "python"
Expand-Archive -LiteralPath $PythonZip -DestinationPath $PythonStage -Force

$PthFile = Join-Path $PythonStage "python312._pth"
if (-not (Test-Path -LiteralPath $PthFile)) {
    throw "Expected python312._pth inside embedded Python archive"
}
$PthText = "python312.zip`r`n.`r`nLib\site-packages`r`nimport site`r`n"
[System.IO.File]::WriteAllText($PthFile, $PthText, [System.Text.UTF8Encoding]::new($false))

# 2. Build local aletheia-nexus wheel and resolve cp312 win_amd64 wheelhouse
Get-ChildItem -LiteralPath $WheelDir -Filter "aletheia_nexus-*.whl" -ErrorAction SilentlyContinue | Remove-Item -Force
$buildWheelArgs = @() + $Pip.PrefixArgs + @("wheel", "--no-deps", "--wheel-dir", $WheelDir, $RepoRoot)
& $Pip.Exe @buildWheelArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to build aletheia-nexus wheel"
}
$AnWheel = Get-ChildItem -LiteralPath $WheelDir -Filter "aletheia_nexus-*.whl" | Select-Object -First 1
if (-not $AnWheel) {
    throw "Built wheel not found in $WheelDir"
}

if (-not $SkipDownload) {
    $dlArgs = @() + $Pip.PrefixArgs + @(
        "download",
        "--dest", $WheelDir,
        "--python-version", "3.12",
        "--platform", "win_amd64",
        "--implementation", "cp",
        "--abi", "cp312",
        "--only-binary=:all:",
        "$($AnWheel.FullName)[ui,ocr]"
    )
    & $Pip.Exe @dlArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to download cp312/win_amd64 wheel dependencies"
    }
}

$SitePackages = Join-Path $PythonStage "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $SitePackages | Out-Null
$installArgs = @() + $Pip.PrefixArgs + @(
    "install",
    "--no-index",
    "--find-links", $WheelDir,
    "--target", $SitePackages,
    "--python-version", "3.12",
    "--platform", "win_amd64",
    "--implementation", "cp",
    "--abi", "cp312",
    "--only-binary=:all:",
    "--no-compile",
    "$($AnWheel.FullName)[ui,ocr]"
)
& $Pip.Exe @installArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install locked cp312 wheels into staging site-packages"
}

# Remove __pycache__ from staging to keep installer clean & deterministic
Get-ChildItem -LiteralPath $StagingDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

# 3. Extract Poppler (pdftoppm + DLLs)
$PopplerExtract = Join-Path $OutDir "_poppler_tmp"
if (Test-Path -LiteralPath $PopplerExtract) {
    Remove-Item -LiteralPath $PopplerExtract -Recurse -Force
}
Expand-Archive -LiteralPath $PopplerZip -DestinationPath $PopplerExtract -Force
$PopplerRoot = Get-ChildItem -LiteralPath $PopplerExtract -Directory | Select-Object -First 1
if (-not $PopplerRoot -or -not (Test-Path -LiteralPath (Join-Path $PopplerRoot.FullName "Library\bin\pdftoppm.exe"))) {
    throw "Unexpected Poppler archive layout in $PopplerZip"
}
$PopplerStage = Join-Path $StagingDir "poppler"
New-Item -ItemType Directory -Force -Path (Join-Path $PopplerStage "Library\bin") | Out-Null
Copy-Item -Path (Join-Path $PopplerRoot.FullName "Library\bin\*") -Destination (Join-Path $PopplerStage "Library\bin") -Recurse -Force
Remove-Item -LiteralPath $PopplerExtract -Recurse -Force

# 4. Stage Tesseract runtime (tesseract.exe + DLLs + eng/osd/chi_sim tessdata)
$TesseractStage = Join-Path $StagingDir "tesseract"
$TessdataStage = Join-Path $TesseractStage "tessdata"
New-Item -ItemType Directory -Force -Path $TessdataStage | Out-Null
Copy-Item -LiteralPath (Join-Path $TesseractDir "tesseract.exe") -Destination $TesseractStage -Force
Get-ChildItem -LiteralPath $TesseractDir -Filter "*.dll" | Copy-Item -Destination $TesseractStage -Force

$HostTessdata = Join-Path $TesseractDir "tessdata"
foreach ($item in @("eng.traineddata", "osd.traineddata", "configs", "tessconfigs")) {
    $srcItem = Join-Path $HostTessdata $item
    if (Test-Path -LiteralPath $srcItem) {
        Copy-Item -LiteralPath $srcItem -Destination $TessdataStage -Recurse -Force
    }
}
Copy-Item -LiteralPath $ChiSimFile -Destination (Join-Path $TessdataStage "chi_sim.traineddata") -Force

# 5. Stage launchers & license
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "launch_workbench.cmd") -Destination $StagingDir -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "aletheia-nexus.cmd") -Destination $StagingDir -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") -Destination $StagingDir -Force

# 6. Smoke-verify staged embedded Python before compiling installer
$envBackup = @{
    PYTHONPATH = $env:PYTHONPATH
    PYTHONHOME = $env:PYTHONHOME
    VIRTUAL_ENV = $env:VIRTUAL_ENV
    PYTHONUSERBASE = $env:PYTHONUSERBASE
    PATH = $env:PATH
}
try {
    $env:PYTHONPATH = $null
    $env:PYTHONHOME = $null
    $env:VIRTUAL_ENV = $null
    $env:PYTHONUSERBASE = $null
    $env:PATH = "$PythonStage;$PopplerStage\Library\bin;$TesseractStage;C:\Windows\System32"
    $verOut = & (Join-Path $PythonStage "python.exe") -m aletheia_nexus.cli --version
    if ($LASTEXITCODE -ne 0) {
        throw "Staged embedded Python CLI --version check failed"
    }
    Write-Host "Staged CLI check: $verOut"
    & (Join-Path $PythonStage "python.exe") -c "import nicegui, playwright, pypdf, pdfminer, httpx, PIL, numpy, aletheia_nexus; print('staged-imports-ok')"
    if ($LASTEXITCODE -ne 0) {
        throw "Staged embedded Python dependency import check failed"
    }
} finally {
    foreach ($k in $envBackup.Keys) {
        if ($null -eq $envBackup[$k]) {
            Remove-Item "Env:$k" -ErrorAction SilentlyContinue
        } else {
            Set-Item "Env:$k" $envBackup[$k]
        }
    }
}

# 7. Compile Inno Setup installer
$IssPath = Join-Path $PSScriptRoot "aletheia-nexus.iss"
& $Iscc "/DMyAppVersion=$AppVersion" "/DStagingDir=$StagingDir" "/DOutputDir=$InstallerOutDir" $IssPath
if ($LASTEXITCODE -ne 0) {
    throw "ISCC.exe compilation failed with exit code $LASTEXITCODE"
}

$BuiltExe = Join-Path $InstallerOutDir "AletheiaNexus-Setup-$AppVersion-win64.exe"
if (-not (Test-Path -LiteralPath $BuiltExe)) {
    throw "Expected installer executable not produced: $BuiltExe"
}
$BuiltSha256 = (Get-FileHash -LiteralPath $BuiltExe -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText(
    "$BuiltExe.sha256",
    "$BuiltSha256  $([System.IO.Path]::GetFileName($BuiltExe))`n",
    [System.Text.UTF8Encoding]::new($false)
)
Write-Host "Built installer: $BuiltExe ($((Get-Item $BuiltExe).Length) bytes, SHA-256: $BuiltSha256)"
