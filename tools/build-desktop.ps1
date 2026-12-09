[CmdletBinding()]
param(
    [ValidatePattern('^ESP32-P4-Workbench(?:-[A-Za-z0-9-]+)?$')]
    [string]$Name = 'ESP32-P4-Workbench'
)

$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$stage = Join-Path $workspace 'qa/ui-packaging/standalone'
$env:PYTHONUTF8 = '1'
$env:PYINSTALLER_CONFIG_DIR = Join-Path $stage 'cache'
New-Item -ItemType Directory -Force -Path $stage | Out-Null

Push-Location $workspace
try {
    $packageArgs = @('--onefile', '--windowed', '--noupx', '--noconfirm', '--name', $name,
                     '--paths', 'desktop', '--workpath', (Join-Path $stage 'work'),
                     '--distpath', (Join-Path $stage 'dist'), '--specpath', $stage, 'desktop/app.py')
    & python -m PyInstaller @packageArgs
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller exited with code $LASTEXITCODE"
    }
    $built = Join-Path $stage "dist/$name.exe"
    $destination = Join-Path $workspace "$name.exe"
    $temporary = Join-Path $workspace "$name.exe.pending"
    Copy-Item -LiteralPath $built -Destination $temporary -Force
    Move-Item -LiteralPath $temporary -Destination $destination -Force
    Get-FileHash -LiteralPath $destination -Algorithm SHA256
}
finally {
    Pop-Location
}
