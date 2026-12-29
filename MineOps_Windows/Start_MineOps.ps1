param(
    [switch]$Check,
    [switch]$NoBrowser
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw "Install Python 3.12 for Windows with the Python launcher."
}
$launcherArgs = @("-3.12", "Start_MineOps.py")
if ($Check) { $launcherArgs += "--check" }
if ($NoBrowser) { $launcherArgs += "--no-browser" }
& py @launcherArgs
exit $LASTEXITCODE
