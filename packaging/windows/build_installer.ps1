<#
.SYNOPSIS
    Build the lightweight Windows installer (.exe) for 溯光 (Aletheia Nexus).

.DESCRIPTION
    Stages embedded Python 3.12.10, uv.lock-pinned cp312/win_amd64 wheels for
    aletheia-nexus[ui,ocr] (verified with --require-hashes), Poppler (pdftoppm),
    and manifest-pinned Tesseract (eng + osd + chi_sim) into an isolated build
    directory, emits staging-manifest.json, then compiles
    packaging/windows/aletheia-nexus.iss with Inno Setup 6 (ISCC.exe).
    Does NOT bundle Chromium (~700 MB saved).

.PARAMETER OutDir
    Isolated build/output directory (defaults to <repo>\dist\windows).

.PARAMETER AssetCacheDir
    Directory to cache downloaded archives across builds (defaults to <OutDir>\cache).

.PARAMETER TesseractDir
    Path to an existing Tesseract-OCR installation (defaults to C:\Program Files\Tesseract-OCR).

.PARAMETER SkipDownload
    Reuse cached archives and wheelhouse in offline mode without accessing the network
    (still verifies all SHA-256 digests and uv.lock pins).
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
$BuildToolsDir = Join-Path $AssetCacheDir "build-tools"

New-Item -ItemType Directory -Force -Path $OutDir, $AssetCacheDir, $WheelDir, $InstallerOutDir, $BuildToolsDir | Out-Null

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

$SetuptoolsVersion = "84.2.1"
$SetuptoolsWheel = Join-Path $BuildToolsDir "setuptools-$SetuptoolsVersion-py3-none-any.whl"
$SetuptoolsSha256 = "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"

function Resolve-BuildPython {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($ver in @("-3.14", "-3.13", "-3.12", "-3.11")) {
            try {
                & py $ver -m pip --version 2>$null | Out-Null
                if ($LASTEXITCODE -eq 0) {
                    return @{
                        Exe = "py"
                        PythonPrefix = @($ver)
                        PipPrefix = @($ver, "-m", "pip")
                    }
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
                return @{
                    Exe = $candidate
                    PythonPrefix = @()
                    PipPrefix = @("-m", "pip")
                }
            }
        } catch {}
    }
    throw "A Python >=3.11 interpreter with pip is required to build the wheelhouse."
}

function Invoke-LockHelper {
    param(
        [hashtable]$BuildPy,
        [string[]]$HelperArgs
    )
    $LockScript = Join-Path $PSScriptRoot "lock_requirements.py"
    $fullArgs = @() + $BuildPy.PythonPrefix + @($LockScript) + $HelperArgs
    & $BuildPy.Exe @fullArgs
    if ($LASTEXITCODE -ne 0) {
        throw "lock_requirements.py failed (exit code $LASTEXITCODE): $($HelperArgs -join ' ')"
    }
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

function Assert-BuildBackend {
    # pip's --find-links sees every package in this directory. Never let a
    # different wheel or source archive compete with the verified backend.
    Assert-FileSha256 -Path $SetuptoolsWheel -ExpectedSha256 $SetuptoolsSha256
    $other = Get-ChildItem -LiteralPath $BuildToolsDir -File -Force |
        Where-Object { $_.FullName -ne $SetuptoolsWheel }
    if ($other) {
        throw "Use a dedicated build-tools cache containing only $SetuptoolsWheel"
    }
}

function Copy-PopplerData {
    param([string]$PopplerRootDir, [string]$RuntimeDir)
    # This Windows build resolves the data root relative to Library/bin.
    # Without it an Adobe-GB1 page can render white with exit code zero.
    $maps = Join-Path $RuntimeDir "share\poppler"
    New-Item -ItemType Directory -Force -Path $maps | Out-Null
    foreach ($dir in "cMap", "cidToUnicode", "nameToUnicode", "unicodeMap") {
        $src = Join-Path $PopplerRootDir "share\poppler\$dir"
        Copy-Item -LiteralPath $src -Destination $maps -Recurse -Force
    }
}

function Copy-ThirdPartyNotices {
    param([string]$PopplerRootDir, [string]$Stage)
    $noticeDir = Join-Path $Stage "third-party"
    $dataDir = Join-Path $noticeDir "poppler-data"
    New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
    foreach ($file in "COPYING", "COPYING.adobe", "COPYING.gpl2", "README") {
        Copy-Item -LiteralPath (Join-Path $PopplerRootDir "share\poppler\$file") -Destination $dataDir
    }
    # The official archive includes separate notices for the data package.
    # Retain the renderer's actual version and credits alongside the file list.
    $runtime = Join-Path $Stage "poppler"
    $renderer = Join-Path $runtime "Library\bin\pdftoppm.exe"
    $processInfo = New-Object System.Diagnostics.ProcessStartInfo
    $processInfo.FileName = $renderer
    $processInfo.Arguments = "-v"
    $processInfo.WorkingDirectory = Split-Path -Parent $renderer
    $processInfo.UseShellExecute = $false
    $processInfo.CreateNoWindow = $true
    $processInfo.RedirectStandardError = $true
    $proc = [System.Diagnostics.Process]::Start($processInfo)
    try {
        $credits = $proc.StandardError.ReadToEnd().Trim()
        $proc.WaitForExit()
        if ($proc.ExitCode -ne 0 -or $credits -notmatch "pdftoppm version") {
            throw "Could not read the packaged pdftoppm version and credits"
        }
    } finally {
        $proc.Dispose()
    }
    $credits | Set-Content -LiteralPath (Join-Path $noticeDir "pdftoppm.txt") -Encoding UTF8
    Get-ChildItem -LiteralPath $runtime -Recurse -File | Sort-Object FullName | ForEach-Object {
        $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $rel = $_.FullName.Substring($Stage.Length + 1).Replace("\", "/")
        "$hash  $rel"
    } | Set-Content -LiteralPath (Join-Path $noticeDir "poppler-files.sha256") -Encoding UTF8
    Copy-Item -LiteralPath $TesseractManifestPath -Destination $noticeDir
    $locked = Get-Content -LiteralPath $WheelhouseLockJson -Raw -Encoding UTF8 | ConvertFrom-Json
    # Do not export arbitrary mirror URLs or query parameters from future locks.
    $sources = @(
        "Embedded Python $PythonEmbedVersion  $PythonEmbedUrl  SHA256 $PythonEmbedSha256"
        "See python/LICENSE.txt."
        "Poppler $PopplerTag  $PopplerUrl  SHA256 $PopplerSha256"
        "See pdftoppm.txt for renderer credits and poppler-files.sha256 for all shipped binaries and mappings."
        "poppler-data/COPYING* are the archive's data notices only."
        "They do not cover all Poppler binaries or bundled DLLs."
        "Tesseract and chi_sim sources, hashes and redistribution notes are in tesseract_manifest.json."
        "See tesseract/doc/LICENSE and tesseract/doc/AUTHORS."
        "Build backend only: https://pypi.org/project/setuptools/$SetuptoolsVersion/  SHA256 $SetuptoolsSha256"
        "Runtime wheels (uv.lock SHA256 $($locked.uv_lock_sha256))"
        "See python/Lib/site-packages for the distributions' included notices."
    )
    foreach ($pkg in $locked.packages) {
        $sources += "$($pkg.wheel_filename)  https://pypi.org/project/$($pkg.name)/$($pkg.version)/  SHA256 $($pkg.wheel_sha256)"
    }
    $sources | Set-Content -LiteralPath (Join-Path $noticeDir "SOURCES.txt") -Encoding UTF8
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

$BuildPy = Resolve-BuildPython
$Iscc = Resolve-IsccPath
Write-Host "Using pip: $($BuildPy.Exe) $($BuildPy.PipPrefix -join ' ')"
Write-Host "Using ISCC: $Iscc"

$UvLockPath = Join-Path $RepoRoot "uv.lock"
if (-not (Test-Path -LiteralPath $UvLockPath)) {
    throw "Expected uv.lock at $UvLockPath"
}

$TesseractManifestPath = Join-Path $PSScriptRoot "tesseract_manifest.json"
if (-not (Test-Path -LiteralPath $TesseractManifestPath)) {
    throw "Expected Tesseract manifest at $TesseractManifestPath"
}
$TesseractManifest = Get-Content -LiteralPath $TesseractManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json

$TesseractExe = Join-Path $TesseractDir "tesseract.exe"
if (-not (Test-Path -LiteralPath $TesseractExe)) {
    throw "Tesseract not found at $TesseractDir. Pass -TesseractDir or install UB-Mannheim.TesseractOCR."
}
$TesseractVersionOutput = (& $TesseractExe --version | Select-Object -First 1)
if ($LASTEXITCODE -ne 0 -or -not $TesseractVersionOutput.StartsWith($TesseractManifest.version_banner_prefix)) {
    throw "Tesseract version mismatch at ${TesseractDir}: expected prefix '$($TesseractManifest.version_banner_prefix)', got '$TesseractVersionOutput'"
}
Write-Host "Verified host Tesseract banner: $TesseractVersionOutput"

$PythonZip = Join-Path $AssetCacheDir "python-$PythonEmbedVersion-embed-amd64.zip"
$PopplerZip = Join-Path $AssetCacheDir $PopplerFile
$ChiSimFile = Join-Path $AssetCacheDir "chi_sim.traineddata"

Ensure-VerifiedAsset -Url $PythonEmbedUrl -Destination $PythonZip -ExpectedSha256 $PythonEmbedSha256
Ensure-VerifiedAsset -Url $PopplerUrl -Destination $PopplerZip -ExpectedSha256 $PopplerSha256
Ensure-VerifiedAsset -Url $ChiSimUrl -Destination $ChiSimFile -ExpectedSha256 $ChiSimSha256

# Verify host Tesseract binaries, DLLs, configs, and chi_sim against tesseract_manifest.json before staging
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--verify-tesseract", $TesseractDir,
    "--tesseract-manifest", $TesseractManifestPath,
    "--chi-sim-file", $ChiSimFile
)

# Check the cached build backend before staging or running any backend code.
if (-not (Test-Path -LiteralPath $SetuptoolsWheel) -and -not $SkipDownload) {
    $dlBuildToolArgs = @() + $BuildPy.PipPrefix + @(
        "download", "--only-binary=:all:", "--no-deps",
        "--dest", $BuildToolsDir, "setuptools==$SetuptoolsVersion"
    )
    & $BuildPy.Exe @dlBuildToolArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to cache setuptools $SetuptoolsVersion in $BuildToolsDir"
    }
}
Assert-BuildBackend

# Clean staging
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

# 2. Generate uv.lock-pinned cp312/win_amd64 requirements (--require-hashes) and purge stale wheels
$LockedReqFile = Join-Path $OutDir "locked-requirements-cp312-win_amd64.txt"
$WheelhouseLockJson = Join-Path $OutDir "wheelhouse-lock.json"

Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--extras", "ui,ocr",
    "--requirements-out", $LockedReqFile,
    "--manifest-out", $WheelhouseLockJson,
    "--purge-stale", $WheelDir
)

# Build local aletheia-nexus wheel cleanly (offline-capable via cached build-tools)
Get-ChildItem -LiteralPath $WheelDir -Filter "aletheia_nexus-*.whl" -ErrorAction SilentlyContinue | Remove-Item -Force
Assert-BuildBackend
$buildWheelArgs = @() + $BuildPy.PipPrefix + @(
    "--isolated", "--no-cache-dir", "wheel", "--no-deps", "--no-index",
    "--find-links", $BuildToolsDir, "--wheel-dir", $WheelDir, $RepoRoot
)
& $BuildPy.Exe @buildWheelArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to build aletheia-nexus wheel"
}
$AnWheel = Get-ChildItem -LiteralPath $WheelDir -Filter "aletheia_nexus-*.whl" | Select-Object -First 1
if (-not $AnWheel) {
    throw "Built wheel not found in $WheelDir"
}

if (-not $SkipDownload) {
    $dlArgs = @() + $BuildPy.PipPrefix + @(
        "download",
        "--dest", $WheelDir,
        "--no-deps",
        "--require-hashes",
        "--python-version", "3.12",
        "--platform", "win_amd64",
        "--implementation", "cp",
        "--abi", "cp312",
        "--only-binary=:all:",
        "-r", $LockedReqFile
    )
    & $BuildPy.Exe @dlArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to download locked cp312/win_amd64 wheel dependencies"
    }
    Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
        "--lock-file", $UvLockPath,
        "--extras", "ui,ocr",
        "--purge-stale", $WheelDir
    )
}

# Verify every wheel in $WheelDir matches uv.lock BEFORE pip install
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--extras", "ui,ocr",
    "--verify-wheelhouse", $WheelDir
)

$SitePackages = Join-Path $PythonStage "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $SitePackages | Out-Null

# Install locked third-party wheels offline with --require-hashes --no-deps
$installDepsArgs = @() + $BuildPy.PipPrefix + @(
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
    "--no-deps",
    "--require-hashes",
    "-r", $LockedReqFile
)
& $BuildPy.Exe @installDepsArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install locked cp312 wheels into staging site-packages"
}

# Install freshly built local aletheia-nexus wheel offline without transitive re-resolution
$installAppArgs = @() + $BuildPy.PipPrefix + @(
    "install",
    "--no-index",
    "--no-deps",
    "--no-compile",
    "--upgrade",
    "--target", $SitePackages,
    "--find-links", $WheelDir,
    "--only-binary=:all:",
    "aletheia-nexus==$AppVersion"
)
& $BuildPy.Exe @installAppArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install aletheia-nexus wheel into staging site-packages"
}

# The app uses python -m via the shipped .cmd files. pip's generated
# console launchers point at the build host and are not part of the runtime.
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--normalize-staged-launchers", $StagingDir
)

# Re-verify wheelhouse integrity AFTER pip install
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--extras", "ui,ocr",
    "--verify-wheelhouse", $WheelDir
)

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
Copy-PopplerData -PopplerRootDir $PopplerRoot.FullName -RuntimeDir $PopplerStage
Copy-ThirdPartyNotices -PopplerRootDir $PopplerRoot.FullName -Stage $StagingDir
Remove-Item -LiteralPath $PopplerExtract -Recurse -Force

# 4. Stage manifest-pinned Tesseract runtime (tesseract.exe + DLLs + eng/osd/chi_sim + configs + Apache-2.0 LICENSE/AUTHORS)
$TesseractStage = Join-Path $StagingDir "tesseract"
$TessdataStage = Join-Path $TesseractStage "tessdata"
New-Item -ItemType Directory -Force -Path $TessdataStage | Out-Null

foreach ($prop in $TesseractManifest.files.PSObject.Properties) {
    $relWin = $prop.Name.Replace("/", "\")
    $srcPath = Join-Path $TesseractDir $relWin
    $dstPath = Join-Path $TesseractStage $relWin
    $dstParent = Split-Path -Path $dstPath -Parent
    if (-not (Test-Path -LiteralPath $dstParent)) {
        New-Item -ItemType Directory -Force -Path $dstParent | Out-Null
    }
    Copy-Item -LiteralPath $srcPath -Destination $dstPath -Force
}
Copy-Item -LiteralPath $ChiSimFile -Destination (Join-Path $TessdataStage "chi_sim.traineddata") -Force

# Re-verify staged Tesseract files post-copy
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--verify-tesseract", $TesseractStage,
    "--tesseract-manifest", $TesseractManifestPath,
    "--chi-sim-file", (Join-Path $TessdataStage "chi_sim.traineddata")
)

# 5. Stage launchers & license
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "launch_workbench.cmd") -Destination $StagingDir -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "aletheia-nexus.cmd") -Destination $StagingDir -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") -Destination $StagingDir -Force

# 6. Smoke-verify staged embedded Python before emitting manifest & compiling installer
$envBackup = @{
    PYTHONPATH = $env:PYTHONPATH
    PYTHONHOME = $env:PYTHONHOME
    VIRTUAL_ENV = $env:VIRTUAL_ENV
    PYTHONUSERBASE = $env:PYTHONUSERBASE
    PYTHONDONTWRITEBYTECODE = $env:PYTHONDONTWRITEBYTECODE
    PATH = $env:PATH
}
try {
    $env:PYTHONPATH = $null
    $env:PYTHONHOME = $null
    $env:VIRTUAL_ENV = $null
    $env:PYTHONUSERBASE = $null
    $env:PYTHONDONTWRITEBYTECODE = "1"
    $env:PATH = "$PythonStage;$PopplerStage\Library\bin;$TesseractStage;C:\Windows\System32"
    $verOut = & (Join-Path $PythonStage "python.exe") -B -m aletheia_nexus.cli --version
    if ($LASTEXITCODE -ne 0) {
        throw "Staged embedded Python CLI --version check failed"
    }
    Write-Host "Staged CLI check: $verOut"
    & (Join-Path $PythonStage "python.exe") -B -c "import nicegui, playwright, pypdf, pdfminer, httpx, PIL, numpy, aletheia_nexus; print('staged-imports-ok')"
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

Get-ChildItem -LiteralPath $StagingDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

# The index contains relative names only. It authorizes no deletion.
$OwnerIndexName = "an-owned-files.txt"
$OwnedFiles = @(Get-ChildItem -LiteralPath $StagingDir -Recurse -File -Force | ForEach-Object {
    $_.FullName.Substring($StagingDir.Length + 1)
}) + @($OwnerIndexName)
[System.IO.File]::WriteAllLines(
    (Join-Path $StagingDir $OwnerIndexName),
    [string[]]($OwnedFiles | Sort-Object -Unique),
    [System.Text.UTF8Encoding]::new($true)
)

# 7. Emit normalized staging-manifest.json in $OutDir
$StagingManifestPath = Join-Path $OutDir "staging-manifest.json"
Invoke-LockHelper -BuildPy $BuildPy -HelperArgs @(
    "--lock-file", $UvLockPath,
    "--extras", "ui,ocr",
    "--emit-staging-manifest", $StagingManifestPath,
    "--app-version", $AppVersion,
    "--staging-dir", $StagingDir,
    "--wheel-dir", $WheelDir,
    "--python-zip", $PythonZip,
    "--poppler-zip", $PopplerZip,
    "--chi-sim-file", $ChiSimFile,
    "--tesseract-manifest", $TesseractManifestPath,
    "--build-tools-dir", $BuildToolsDir
)

# 8. Compile Inno Setup installer
# Overwrite replaces the previous uninstall log. Register the packaged
# directories again so an upgrade followed by uninstall leaves no empty
# runtime tree blocking a fresh install. Never use a recursive delete.
$OwnedDirs = Join-Path $OutDir "installed-directories.iss"
$DirectoryEntries = @(Get-ChildItem -LiteralPath $StagingDir -Recurse -Directory -Force |
    Sort-Object FullName | ForEach-Object {
        $Rel = $_.FullName.Substring($StagingDir.Length + 1)
        if ($Rel -match '[{}"\r\n]' -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected staged directory: $Rel"
        }
        'Name: "{app}\' + $Rel + '"; Flags: uninsalwaysuninstall'
    })
[IO.File]::WriteAllLines($OwnedDirs, [string[]]$DirectoryEntries, [Text.UTF8Encoding]::new($true))
$IssPath = Join-Path $PSScriptRoot "aletheia-nexus.iss"
& $Iscc "/DMyAppVersion=$AppVersion" "/DStagingDir=$StagingDir" "/DOutputDir=$InstallerOutDir" "/DOwnedDirs=$OwnedDirs" $IssPath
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
