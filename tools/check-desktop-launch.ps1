[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Executable
)

$ErrorActionPreference = 'Stop'
if (-not ('P4LaunchCheckWindow' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class P4LaunchCheckWindow {
    private delegate bool VisitWindow(IntPtr window, IntPtr context);
    [DllImport("user32.dll")]
    private static extern bool EnumWindows(VisitWindow visit, IntPtr context);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder text, int limit);

    public static bool Exists(uint processId) {
        bool found = false;
        EnumWindows((window, context) => {
            uint ownerId;
            GetWindowThreadProcessId(window, out ownerId);
            if (ownerId != processId) return true;
            var title = new StringBuilder(256);
            GetWindowText(window, title, title.Capacity);
            found = title.ToString().Contains("ESP32-P4");
            return !found;
        }, IntPtr.Zero);
        return found;
    }
}
'@
}
$executablePath = (Resolve-Path -LiteralPath $Executable).Path
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$checkPath = Join-Path $workspace "qa/ui-packaging/launch-$([Guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $checkPath -Force | Out-Null
$app = Join-Path $checkPath 'P4WorkbenchLaunchCheck.exe'
Copy-Item -LiteralPath $executablePath -Destination $app
$checkProcess = $null
$opened = $false
try {
    $checkProcess = Start-Process -FilePath $app -WorkingDirectory $checkPath -WindowStyle Hidden -PassThru
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    while ([DateTime]::UtcNow -lt $deadline) {
        $checkProcess.Refresh()
        if ($checkProcess.HasExited) {
            throw "The standalone app exited during launch with code $($checkProcess.ExitCode)."
        }
        foreach ($process in (Get-Process -Name 'P4WorkbenchLaunchCheck' -ErrorAction SilentlyContinue)) {
            if ($process.Path -ne $app -or $process.Id -eq $checkProcess.Id) {
                continue
            }
            $modules = $process.Modules | Select-Object -ExpandProperty ModuleName
            if ($modules -contains 'qwindows.dll' -and $modules -contains 'Qt6SerialPort.dll' -and
                [P4LaunchCheckWindow]::Exists($process.Id)) {
                $opened = $true
                break
            }
        }
        if ($opened) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $opened) {
        throw 'The application window, Windows Qt platform or QtSerialPort was not detected.'
    }
    Write-Output 'Standalone app opened its window from a folder containing only the EXE. Windows Qt and QtSerialPort loaded.'
}
finally {
    foreach ($process in (Get-Process -Name 'P4WorkbenchLaunchCheck' -ErrorAction SilentlyContinue)) {
        if ($process.Path -eq $app -and $process.Id -ne $checkProcess.Id) {
            if (-not $process.CloseMainWindow() -or -not $process.WaitForExit(3000)) {
                Stop-Process -InputObject $process -ErrorAction SilentlyContinue
            }
        }
    }
    if ($checkProcess -and -not $checkProcess.WaitForExit(5000)) {
        Stop-Process -InputObject $checkProcess -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $app -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $checkPath -ErrorAction SilentlyContinue
}
