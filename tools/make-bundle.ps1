<#
.SYNOPSIS
  Build the folder to copy to an SC-1: the updater of one commit, its Python packages for the SC-1's
  CPU, and the install script.

.DESCRIPTION
  Run it in a clone of this repository, on a PC with internet (the packages are downloaded here,
  because an SC-1 often has none). The bundle is built from a COMMIT, not from the working tree, so
  what you install is what is in git. Needs git and a Python with pip. See README.md.

  The bundle is aav-updater-<commit> on your Desktop:
    sc1-updater-<commit>.tar.gz   sc1_updater/ and install/ of that commit
    install.sh                    byte for byte from git (a CR in it would break it on the SC-1)
    wheels/                       the packages in requirements.txt, built for aarch64 and Python 3.13

.EXAMPLE
  .\tools\make-bundle.ps1
  .\tools\make-bundle.ps1 -Commit 3f2a1bc -Out D:\bundles
#>
param(
    [string]$Commit = "HEAD",
    [string]$Out = (Join-Path $env:USERPROFILE "Desktop"),
    [string]$Python = "python",
    [string]$PythonVersion = "313"   # the SC-1 image's Python, 3.13
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Push-Location $repo
try {
    $short = (git rev-parse --short $Commit).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $short) { throw "git does not know the commit '$Commit'" }
    if (git status --porcelain) {
        Write-Host "Note: you have uncommitted changes. The bundle holds commit $short, not them." -ForegroundColor Yellow
    }
    if (-not (Test-Path $Out)) { throw "the folder '$Out' does not exist" }

    $bundle = Join-Path $Out "aav-updater-$short"
    if (Test-Path $bundle) { Remove-Item -Recurse -Force $bundle }
    New-Item -ItemType Directory -Path (Join-Path $bundle "wheels") | Out-Null

    # 1. The code: from the commit, with no line-ending conversion.
    $tarball = Join-Path $bundle "sc1-updater-$short.tar.gz"
    git -c core.autocrlf=false archive --format=tar.gz -o $tarball $short sc1_updater install requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "git archive failed" }

    # 2. The install script, byte for byte.
    $psi = New-Object System.Diagnostics.ProcessStartInfo("git", "show ${short}:install/install.sh")
    $psi.RedirectStandardOutput = $true
    $psi.UseShellExecute = $false
    $psi.WorkingDirectory = $repo
    $process = [System.Diagnostics.Process]::Start($psi)
    $memory = New-Object System.IO.MemoryStream
    $process.StandardOutput.BaseStream.CopyTo($memory)
    $process.WaitForExit()
    if ($process.ExitCode -ne 0 -or $memory.Length -eq 0) { throw "commit $short has no install/install.sh" }
    if ($memory.ToArray() -contains 13) { throw "install/install.sh has CR line ends: it would not run on the SC-1" }
    [System.IO.File]::WriteAllBytes((Join-Path $bundle "install.sh"), $memory.ToArray())

    # 3. The packages, for the SC-1's CPU, at the versions requirements.txt pins.
    $pins = git show "${short}:requirements.txt" | ForEach-Object { $_.Trim() } |
        Where-Object { $_ -and -not $_.StartsWith("#") }
    if (-not $pins) { throw "requirements.txt at $short pins nothing" }
    $pipArgs = @("-m", "pip", "download", "--dest", (Join-Path $bundle "wheels"),
                 "--only-binary=:all:", "--no-deps", "--python-version", $PythonVersion)
    foreach ($platform in "manylinux2014_aarch64", "manylinux_2_17_aarch64",
                          "manylinux_2_28_aarch64", "manylinux_2_34_aarch64") {
        $pipArgs += @("--platform", $platform)
    }
    $pipArgs += $pins
    & $Python @pipArgs
    if ($LASTEXITCODE -ne 0) { throw "pip download failed (is '$Python' a Python with pip, and is this PC online?)" }

    # Every pinned package must be there, at the pinned version.
    $have = Get-ChildItem (Join-Path $bundle "wheels") -Filter *.whl | ForEach-Object { $_.Name.ToLower().Replace("_", "-") }
    foreach ($pin in $pins) {
        $name, $version = $pin -split "==", 2
        $stem = ($name.ToLower().Replace("_", "-")) + "-" + $version.ToLower()
        if (-not ($have | Where-Object { $_.StartsWith($stem + "-") })) { throw "no wheel for $pin in the bundle" }
    }

    Write-Host ""
    Write-Host "Bundle for commit ${short}:" -ForegroundColor Green
    Get-ChildItem $bundle -Recurse -File | ForEach-Object {
        "{0,10:N0}  {1}" -f $_.Length, $_.FullName.Substring($bundle.Length + 1)
    }
    Write-Host ""
    Write-Host "Next:"
    Write-Host "  1. Copy it to the SC-1 (it asks for the SC-1 login password):"
    Write-Host "       scp -r `"$bundle`" <user>@<SC-1 address>:~/"
    Write-Host "  2. On the SC-1:"
    Write-Host "       bash ~/aav-updater-$short/install.sh"
}
finally {
    Pop-Location
}
