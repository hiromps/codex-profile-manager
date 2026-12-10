[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$dataDir = Join-Path $env:LOCALAPPDATA 'CodexProfileManager'
$python = (& python -c 'import sys; assert sys.version_info >= (3, 12); import tkinter; print(sys.executable)')
if ($LASTEXITCODE -ne 0 -or -not $python) {
    throw 'Install Python 3.12 or newer with Tkinter and run this script again.'
}
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $compiler)) {
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
}
if (-not (Test-Path -LiteralPath $compiler)) {
    throw 'The Windows .NET Framework C# compiler could not be found.'
}

[void][IO.Directory]::CreateDirectory($dataDir)
$linkProbe = Join-Path $dataDir ('link-check-' + [guid]::NewGuid().ToString('N'))
try {
    & $python -X utf8 -c 'import sys; from pathlib import Path; link = Path(sys.argv[1]); link.symlink_to(sys.executable); link.unlink()' $linkProbe 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Symbolic links unavailable.' }
}
catch {
    throw 'Enable Windows Developer Mode for symbolic links, then run Install.ps1 again.'
}

$launcherPath = Join-Path $dataDir 'launcher.exe'
$staged = Join-Path $dataDir ('launcher-' + [guid]::NewGuid().ToString('N') + '.exe')
& $compiler /nologo /optimize+ /target:exe "/out:$staged" (Join-Path $PSScriptRoot 'Launcher.cs')
if ($LASTEXITCODE -ne 0) {
    throw 'The CLI launcher could not be built.'
}
try {
    [IO.File]::Copy($staged, $launcherPath, $true)
}
finally {
    [IO.File]::Delete($staged)
}
$managerPath = Join-Path $PSScriptRoot 'manager.py'
[IO.File]::WriteAllLines((Join-Path $dataDir 'runtime.txt'), @($python, $managerPath), [Text.UTF8Encoding]::new($false))
& $python -X utf8 $managerPath --install
if ($LASTEXITCODE -ne 0) {
    throw 'Profile setup could not be completed.'
}

$state = Get-Content -Raw -LiteralPath (Join-Path $dataDir 'profiles.json') | ConvertFrom-Json
$launcherDir = if ($state.layout -eq 2) { Join-Path $dataDir 'bin' } else { Join-Path $env:APPDATA 'npm' }
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';' | Where-Object { [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') -eq $launcherDir }) -eq $null) {
    $segments = @($userPath, $launcherDir) | Where-Object { $_ }
    [Environment]::SetEnvironmentVariable('Path', ($segments -join ';'), 'User')
}

$shell = New-Object -ComObject WScript.Shell
$pythonw = Join-Path ([IO.Path]::GetDirectoryName($python)) 'pythonw.exe'
$uiScript = Join-Path $PSScriptRoot 'app.pyw'
$locations = @([Environment]::GetFolderPath('DesktopDirectory'), [Environment]::GetFolderPath('Programs'))
foreach ($location in $locations) {
    if (-not $location) { continue }
    [void][IO.Directory]::CreateDirectory($location)
    $shortcut = $shell.CreateShortcut((Join-Path $location 'Codex Profile Manager.lnk'))
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = '"' + $uiScript + '"'
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.Description = 'Manage Codex accounts and resume shared local sessions'
    $shortcut.Save()
}

Write-Output 'Codex Profile Manager is installed. Open it from the desktop or Start menu.'
