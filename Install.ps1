[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$dataDir = Join-Path $env:LOCALAPPDATA 'CodexProfileManager'
$pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($pythonCommand) {
    $python = (& $pythonCommand.Source -c 'import sys; assert sys.version_info >= (3, 12); import tkinter; print(sys.executable)')
}
if (-not $python) {
    $py = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) {
        $python = (& $py.Source -3 -c 'import sys; assert sys.version_info >= (3, 12); import tkinter; print(sys.executable)')
    }
}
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
$updateCommand = '@powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$manager = (Get-Content -Encoding UTF8 -LiteralPath (Join-Path $env:LOCALAPPDATA ''CodexProfileManager\runtime.txt''))[1]; & (Join-Path (Split-Path -LiteralPath $manager) ''Update.ps1'')"'
[IO.File]::WriteAllText((Join-Path $launcherDir 'cpm-update.cmd'), $updateCommand + "`r`n", [Text.Encoding]::ASCII)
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

$programs = [Environment]::GetFolderPath('Programs')
if ($programs) {
    $shortcut = $shell.CreateShortcut((Join-Path $programs 'Codex Live Progress.lnk'))
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = '"' + (Join-Path $PSScriptRoot 'live_session.pyw') + '" --running'
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.Description = 'View the running Codex job without starting another session'
    $shortcut.Save()
}

Write-Output 'Codex Profile Manager is installed. Open it from the desktop or Start menu.'
