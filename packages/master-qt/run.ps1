param(
    [string]$Python = "python",
    [switch]$Layout
)

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$sources = @(
    Get-ChildItem (Join-Path $repo "packages"), (Join-Path $repo "libs") -Directory |
        ForEach-Object { Join-Path $_.FullName "src" } |
        Where-Object { Test-Path $_ -PathType Container }
)
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $sources -join [IO.Path]::PathSeparator
    if ($Layout) {
        & $Python -m master_qt --layout
    }
    else {
        & $Python -m master_qt
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Qt client exited with code $LASTEXITCODE."
    }
}
finally {
    $env:PYTHONPATH = $previousPath
}
