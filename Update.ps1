[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repository = 'https://github.com/hiromps/codex-profile-manager.git'
$source = $PSScriptRoot

function Invoke-UpdateGit {
    & git.exe -C $source @args
    if ($LASTEXITCODE -ne 0) { throw 'Git update failed. Check the output above.' }
}

if (-not (Get-Command git.exe -ErrorAction SilentlyContinue)) {
    throw 'Install Git for Windows and open a new terminal.'
}
# Windows cannot replace a running launcher. Stop here, before the update is half done.
$launchers = (Join-Path $env:LOCALAPPDATA 'CodexProfileManager\bin'), (Join-Path $env:APPDATA 'npm')
if (Get-Process -Name 'codex-*' -ErrorAction SilentlyContinue | Where-Object { $_.Path -and (Split-Path $_.Path) -in $launchers }) {
    throw 'Close all profile terminals before updating.'
}
if (-not (Test-Path -LiteralPath (Join-Path $source '.git'))) {
    # ZIP installations move to a managed checkout. Keep the original folder intact.
    $checkout = Join-Path $env:LOCALAPPDATA 'CodexProfileManager\source'
    if (-not (Test-Path -LiteralPath $checkout)) {
        Invoke-UpdateGit clone --branch main --single-branch $repository $checkout
    }
    $source = $checkout
    if (-not (Test-Path -LiteralPath (Join-Path $source '.git'))) {
        throw "Expected a Git checkout at $source."
    }
}
if ((Invoke-UpdateGit branch --show-current) -ne 'main') {
    throw 'Switch to the main branch before updating.'
}
if (Invoke-UpdateGit status --porcelain --untracked-files=normal) {
    throw 'Local changes detected. Commit or stash your changes before updating.'
}
Invoke-UpdateGit fetch --no-tags $repository refs/heads/main
$revision = Invoke-UpdateGit rev-parse --verify FETCH_HEAD
& git.exe -C $source merge-base --is-ancestor HEAD $revision
if ($LASTEXITCODE -ne 0) {
    throw 'Local commits differ from upstream main. No files were replaced.'
}
Invoke-UpdateGit merge --ff-only $revision
& (Join-Path $source 'Install.ps1')

# Keep an existing background startup entry pointed at the new ZIP checkout.
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$startup = (Get-ItemProperty -LiteralPath $runKey -ErrorAction SilentlyContinue).CodexProfileManager
if ($source -ne $PSScriptRoot -and $startup -and $startup.Contains($PSScriptRoot)) {
    Set-ItemProperty -LiteralPath $runKey -Name CodexProfileManager -Value $startup.Replace($PSScriptRoot, $source)
}
Write-Output "Updated to main $revision. Restart Codex Profile Manager."
