<#
.SYNOPSIS
    Build OpenERP.exe and the OpenERP-Setup-<version>.exe installer.
.DESCRIPTION
    Run from anywhere:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
    Output:  packaging\dist\OpenERP\OpenERP.exe   (the app folder)
             packaging\installer\OpenERP-Setup-<version>.exe   (share this with testers)
             packaging\installer\OpenERP-<version>-source.zip   (publish this beside it; AGPL source)
             packaging\installer\OpenERP-contract-<n>.txt   (publish this beside it; server contract label)
    The app folder also gets LICENSE and THIRD-PARTY-NOTICES.txt (generate_notices.py).
    The version comes from packages\master-front-end\src\master_front_end\__init__.py.
    Stops unless .venv has the Python in .python-version and the libraries in constraints.txt
    (check_build_pins.py), so every release bundles the software the tests checked.
    Commit everything before building: the source zip is made from the last commit.
#>
param(
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$packaging = $PSScriptRoot
$repo = Split-Path $packaging -Parent
$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Python environment not found: $python" }
$sources = @(
    Get-ChildItem (Join-Path $repo "packages"), (Join-Path $repo "libs") -Directory |
        ForEach-Object { Join-Path $_.FullName "src" } |
        Where-Object { Test-Path $_ -PathType Container }
)
$env:PYTHONPATH = (@($sources) + @($env:PYTHONPATH | Where-Object { $_ })) -join [IO.Path]::PathSeparator

function Invoke-Native {
    # PyInstaller logs progress on stderr; Windows PowerShell would treat that as a failure.
    param([string]$Program, [string[]]$Arguments)
    $ErrorActionPreference = "Continue"
    & $Program @Arguments 2>&1 | ForEach-Object { "$_" }
}

Invoke-Native $python @((Join-Path $packaging "check_build_pins.py")) | Write-Host
if ($LASTEXITCODE -ne 0) { throw "This PC does not match the pinned Python and libraries (see above)." }

$null = Invoke-Native $python @("-m", "PyInstaller", "--version")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller is missing. Install it with: $python -m pip install -c constraints.txt pyinstaller" }

$version = (& $python -c "import master_front_end; print(master_front_end.__version__)").Trim()
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') { throw "Could not read the Open ERP version ($version)." }
$contract = (& $python -c "from erp_api.compatibility import CONTRACT; print(CONTRACT)").Trim()
if ($LASTEXITCODE -ne 0 -or $contract -notmatch '^[1-9]\d{0,8}$') { throw "Could not read the server contract ($contract)." }
Write-Host "Building Open ERP $version (server contract $contract)"

$buildDir = Join-Path $packaging "build"
$distDir = Join-Path $packaging "dist"
foreach ($folder in $buildDir, $distDir) {
    if (Test-Path $folder) { Remove-Item -Recurse -Force $folder }
}
New-Item -ItemType Directory -Force $buildDir | Out-Null

# Windows "Details" tab version resource for OpenERP.exe.
$parts = $version.Split(".") + "0"
$tuple = ($parts[0..3] -join ", ")
$versionInfo = @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($tuple), prodvers=($tuple)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Open ERP'),
      StringStruct('FileDescription', 'Open ERP'),
      StringStruct('FileVersion', '$version'),
      StringStruct('InternalName', 'OpenERP'),
      StringStruct('LegalCopyright', 'Copyright (C) 2026 TD Manufacturing. GNU AGPL-3.0-or-later.'),
      StringStruct('OriginalFilename', 'OpenERP.exe'),
      StringStruct('ProductName', 'Open ERP'),
      StringStruct('ProductVersion', '$version')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@
[IO.File]::WriteAllText((Join-Path $buildDir "version_info.txt"), $versionInfo, (New-Object Text.UTF8Encoding $false))

Invoke-Native $python @("-m", "PyInstaller", (Join-Path $packaging "OpenERP.spec"), "--noconfirm", "--clean",
    "--distpath", $distDir, "--workpath", (Join-Path $buildDir "pyinstaller")) | Out-Host
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
$exe = Join-Path $distDir "OpenERP\OpenERP.exe"
if (-not (Test-Path $exe)) { throw "Build finished but $exe is missing." }
Write-Host "App folder: $(Split-Path $exe -Parent)"

# Open ERP is AGPL-3.0-or-later and bundles other people's software, so the licence and the notices for
# every bundled component ship in the install folder (next to OpenERP.exe, where Help > About points).
$appFolder = Split-Path $exe -Parent
Copy-Item (Join-Path $repo "LICENSE") (Join-Path $appFolder "LICENSE")
Invoke-Native $python @((Join-Path $packaging "generate_notices.py"), (Join-Path $appFolder "THIRD-PARTY-NOTICES.txt")) | Out-Host
if ($LASTEXITCODE -ne 0) { throw "Could not write THIRD-PARTY-NOTICES.txt; fix the problems listed above." }

if ($SkipInstaller) { return }

$iscc = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found. Install it with: winget install JRSoftware.InnoSetup" }

Invoke-Native $iscc @("/DAppVersion=$version", (Join-Path $packaging "OpenERP.iss")) | Out-Host
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }
Write-Host "Installer: $(Join-Path $packaging "installer\OpenERP-Setup-$version.exe")"

# Desktops read the contract from the name. The Linux updater also checks the tagged source against the pin.
$installerDir = Join-Path $packaging "installer"
# Let Git finish: Select-Object -First 1 can stop it with exit code -1 in Windows PowerShell.
$commit = & git --no-pager -C $repo rev-parse --verify 'HEAD^{commit}'
if ($LASTEXITCODE -ne 0 -or $commit -isnot [string] -or $commit -cnotmatch '^[0-9a-f]{40}$') {
    throw "Could not pin the released Windows source."
}
Get-ChildItem $installerDir -Filter "OpenERP-contract-*.txt" | Remove-Item
$label = Join-Path $installerDir "OpenERP-contract-$contract.txt"
# The 0.5.3 Linux helper accepts only two-line server pins, even if a Windows build is marked Latest by mistake.
[IO.File]::WriteAllText($label, "Open ERP $version uses server contract $contract.`nSource commit: $commit`nComponent: Windows`n", (New-Object Text.UTF8Encoding $false))
Write-Host "Contract label: $label (attach it to the release)"

# Open ERP is AGPL-3.0-or-later: the exact source of this installer is published beside it.
& (Join-Path $packaging "make_source_zip.ps1") -Version $version -Commit $commit
