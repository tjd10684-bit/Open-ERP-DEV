<#
.SYNOPSIS
    Make the source zip that goes with an Open ERP release.
.DESCRIPTION
    Open ERP is licensed AGPL-3.0-or-later, so the exact source of every released installer is offered
    from the same place as the installer. Run from anywhere:

        powershell -ExecutionPolicy Bypass -File packaging\make_source_zip.ps1 -Version 0.2.16

    The zip is made with `git archive` from one commit (default HEAD), so it holds exactly what is in that
    commit. build.ps1 runs this after the installer is built. HANDOFF.md is never included (it is marked
    export-ignore in .gitattributes, which is read from the working tree so older commits obey it too).

    -Commit  a commit, tag or branch to archive (default HEAD).
    -Slim    also leave out tests, docs and the one-time shop spreadsheet importers. Use it for releases
             made before those were moved out of the repository.
    -StandIn  paths inside the repository, separated by semicolons (for example
             'packages/quote-builder/README.md;libs/qms_common/ENTITY_KEYS.md'), whose content must not be
             published. Each is replaced in the zip by a short stand-in saying so. Used for old releases whose
             documentation still named real customers.
    -ExtraExclude  more git pathspecs to leave out, for example ':(exclude)some/folder'.
    -OutputDir  where the zip goes (default packaging\installer, which is git-ignored).

    With -Slim or -StandIn the zip also gets a SOURCE-NOTE.txt that lists what was left out or replaced, and
    the current LICENSE if the archived commit predates it.
#>
param(
    [Parameter(Mandatory)][string]$Version,
    [string]$Commit = "HEAD",
    [string]$OutputDir,
    [switch]$Slim,
    [string]$StandIn = "",
    [string[]]$ExtraExclude = @()
)

$ErrorActionPreference = "Stop"
$standInPaths = @($StandIn -split ";" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$repo = Split-Path $PSScriptRoot -Parent
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version must look like 0.2.16 (got '$Version')." }
if (-not $OutputDir) { $OutputDir = Join-Path $PSScriptRoot "installer" }
New-Item -ItemType Directory -Force $OutputDir | Out-Null

function Invoke-Git {
    # git writes progress to stderr; Windows PowerShell would treat that as a failure.
    param([string[]]$Arguments)
    $ErrorActionPreference = "Continue"
    $output = & git -C $repo @Arguments 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "git $($Arguments -join ' ') failed: $output" }
    return $output
}

$full = (Invoke-Git @("rev-parse", "--verify", "$Commit^{commit}") | Select-Object -First 1).Trim()
if ($Commit -eq "HEAD" -or $full -eq (Invoke-Git @("rev-parse", "HEAD"))) {
    $dirty = Invoke-Git @("status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude).vscode")
    if ($dirty) {
        Write-Warning ("There are uncommitted changes. The source zip is made from the last commit, not from them, " +
            "so commit first or it will not match the installer you built:`n" + ($dirty -join "`n"))
    }
}

$zip = Join-Path $OutputDir "OpenERP-$Version-source.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
$arguments = @("archive", "--format=zip", "--worktree-attributes", "--prefix=OpenERP-$Version-source/", "-o", $zip, $full)
$pathspecs = @()
if ($Slim) {
    $pathspecs += @(
        ":(exclude)docs", ":(exclude,glob)**/tests/**", ":(exclude)conftest.py",
        ":(exclude)packages/crystal-ball/src/crystal_ball/workbook_import.py",
        ":(exclude)packages/master-schedule/src/master_schedule/workbook_import.py",
        ":(exclude)packages/master-schedule/src/master_schedule/legacy_quotes.py",
        ":(exclude)packages/expense-tracker/src/expense_tracker/workbook_import.py",
        ":(exclude)packages/quote-builder/src/quote_builder/workbook_import.py"
    )
}
$pathspecs += $ExtraExclude
if ($pathspecs.Count -gt 0) { $arguments += @("--", ".") + $pathspecs }
$null = Invoke-Git $arguments

if ($Slim -or $standInPaths.Count -gt 0) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $prefix = "OpenERP-$Version-source/"

    function Set-ZipText {
        param($Archive, [string]$Name, [string]$Text)
        $existing = $Archive.GetEntry($Name)
        if ($existing) { $existing.Delete() }
        $entry = $Archive.CreateEntry($Name, [IO.Compression.CompressionLevel]::Optimal)
        $writer = New-Object IO.StreamWriter($entry.Open(), (New-Object Text.UTF8Encoding $false))
        $writer.Write($Text)
        $writer.Dispose()
    }

    $archive = [IO.Compression.ZipFile]::Open($zip, [IO.Compression.ZipArchiveMode]::Update)
    try {
        $replaced = @()
        foreach ($path in $standInPaths) {
            if ($archive.GetEntry($prefix + $path)) {
                Set-ZipText $archive ($prefix + $path) (
                    "# Stand-in for $path`n`n" +
                    "The file committed with this release named real customers, contacts and parts of the shop " +
                    "that built it, so it is not published. Everything else in this archive is exactly the commit " +
                    "named in SOURCE-NOTE.txt.`n")
                $replaced += $path
            }
        }
        $addedLicense = $false
        if (-not $archive.GetEntry($prefix + "LICENSE")) {
            Set-ZipText $archive ($prefix + "LICENSE") ([IO.File]::ReadAllText((Join-Path $repo "LICENSE")))
            $addedLicense = $true
        }
        $lines = @(
            "Open ERP $Version source archive",
            "================================",
            "",
            "This is the source code of the Open ERP $Version installer, made with git archive from commit",
            "$full.",
            "Open ERP is licensed AGPL-3.0-or-later; see LICENSE."
        )
        if ($addedLicense) {
            $lines += "LICENSE was added to this archive: the commit predates it. The licence applies to the whole archive."
        }
        $lines += @("", "Left out of this archive:")
        if ($Slim) {
            $lines += @("  - HANDOFF.md, the docs folder, every tests folder and conftest.py",
                        "  - the five one-time spreadsheet importers, which the installer never contained")
        }
        if ($replaced.Count -gt 0) {
            $lines += @("", "Replaced by short stand-ins (the originals named the shop's real customers and contacts):")
            $lines += ($replaced | ForEach-Object { "  - $_" })
        }
        $lines += @("", "Nothing else differs from the commit.", "")
        Set-ZipText $archive ($prefix + "SOURCE-NOTE.txt") ($lines -join "`n")
    } finally {
        $archive.Dispose()
    }
}

$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
Write-Host "Source zip: $zip"
Write-Host "Commit:     $full"
Write-Host "SHA256:     $hash"
