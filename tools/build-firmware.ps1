[CmdletBinding()]
param(
    [string]$IdfPath = $env:IDF_PATH,
    [string]$Port,
    [switch]$Bare,
    [switch]$Merge
)

$ErrorActionPreference = 'Stop'
$project = Join-Path $PSScriptRoot '../firmware'
if (-not $IdfPath) {
    $IdfPath = 'C:/APP/ESP/.espressif/v6.1/esp-idf'
}
if (-not $env:IDF_TOOLS_PATH -and (Test-Path 'C:/Espressif/tools')) {
    $env:IDF_TOOLS_PATH = 'C:/Espressif'
}
if (-not $env:IDF_PYTHON_ENV_PATH -and (Test-Path 'C:/Espressif/tools/python/v6.1/venv/Scripts/python.exe')) {
    $env:IDF_PYTHON_ENV_PATH = 'C:\Espressif\tools\python\v6.1\venv'
}
if ($env:IDF_TOOLS_PATH -eq 'C:/Espressif' -and
    -not (Test-Path 'C:/Espressif/espidf.constraints.v6.1.txt')) {
    $env:IDF_PYTHON_CHECK_CONSTRAINTS = 'no'
}

$export = Join-Path $IdfPath 'export.ps1'
if (-not (Test-Path -LiteralPath $export)) {
    throw "ESP-IDF 6.1 export script was not found at $export"
}
$env:PYTHONUTF8 = '1'
. $export
$idf = Join-Path $IdfPath 'tools/idf.py'

Push-Location $project
try {
    $idfArgs = @('--no-ccache', '-B', 'build', '-D', 'SDKCONFIG=build/sdkconfig')
    if ($Bare) {
        $idfArgs = @('--no-ccache', '-B', 'build/bare', '-D', 'SDKCONFIG=build/bare/sdkconfig',
                     '-D', 'SDKCONFIG_DEFAULTS=sdkconfig.defaults;sdkconfig.bare')
    }
    $actions = @('build')
    if ($Port) {
        $idfArgs += @('-p', $Port, '-b', '460800')
        $actions += 'flash'
    }
    if ($Merge) {
        $actions += 'merge-bin'
    }
    & python $idf @idfArgs @actions
    if ($LASTEXITCODE -ne 0) {
        throw "idf.py exited with code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}
