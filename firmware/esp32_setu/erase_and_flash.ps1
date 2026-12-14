<#
.SYNOPSIS
    One-click install for the Setu / SeriCare ESP32 (CP2102/CH340/CH9102 USB-UART):
    installs the tools if they are missing, builds the firmware, waits for the board,
    erases the whole chip and flashes the new firmware.

    The firmware is built BEFORE anything is erased, so a failed download or build
    leaves the board as it was. Erasing also wipes the saved Wi-Fi, so the board then
    opens its own "Setu-ESP32-Setup" hotspot. Its device ID comes from the chip itself
    and does not change, so it stays assigned to the same farmer and shed.
.EXAMPLE
    .\erase_and_flash.ps1
    .\erase_and_flash.ps1 -Monitor
    .\erase_and_flash.ps1 -Port COM10 -Monitor
    .\erase_and_flash.ps1 -SkipErase   # just build + upload, no chip erase
    .\erase_and_flash.ps1 -BuildOnly   # tools + build, no board needed
#>
param(
    [string]$Port = "",
    [switch]$Monitor,
    [switch]$SkipErase,
    [switch]$BuildOnly
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-PlatformIO {
    $cmd = Get-Command pio -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $patterns = @(
        "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe",
        "$env:APPDATA\Python\Python3*\Scripts\pio.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python3*\Scripts\pio.exe",
        "$env:ProgramFiles\Python3*\Scripts\pio.exe"
    )
    foreach ($pattern in $patterns) {
        $found = Get-Item $pattern -ErrorAction SilentlyContinue | Select-Object -Last 1
        if ($found) { return $found.FullName }
    }
    return $null
}

function Resolve-Python {
    $patterns = @(
        "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe",
        "$env:ProgramFiles\Python3*\python.exe"
    )
    $candidates = @((Get-Command python -All -ErrorAction SilentlyContinue).Source)
    $candidates += @(Get-Item $patterns -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    foreach ($path in $candidates) {
        # The WindowsApps "python" only opens the Microsoft Store.
        if ($path -and $path -notmatch '\\WindowsApps\\') { return $path }
    }
    return $null
}

function Install-PlatformIO {
    Write-Host "[SETUP] PlatformIO is missing. Installing it now (needs internet, one time only)..." -ForegroundColor Cyan
    $python = Resolve-Python
    if (-not $python) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Write-Host "[ERROR] Python is missing and cannot be installed automatically on this PC." -ForegroundColor Red
            Write-Host "Install Python 3 from https://www.python.org/downloads/ and run this file again." -ForegroundColor Yellow
            exit 1
        }
        Write-Host "[SETUP] Installing Python..." -ForegroundColor Cyan
        & winget install --id Python.Python.3.12 --exact --source winget --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        $python = Resolve-Python
        if (-not $python) {
            Write-Host "[ERROR] Python installation failed. Install it from https://www.python.org/downloads/ and run this file again." -ForegroundColor Red
            exit 1
        }
    }
    & $python -m pip install --user --upgrade platformio | Out-Host
    $installed = Resolve-PlatformIO
    if (-not $installed) {
        Write-Host "[ERROR] PlatformIO installation failed. Check the internet connection and run this file again." -ForegroundColor Red
        exit 1
    }
    return $installed
}

function Find-Esp32ComPorts {
    Get-PnpDevice -PresentOnly -Class Ports -ErrorAction SilentlyContinue | Where-Object {
        $_.Status -eq 'OK' -and
        $_.FriendlyName -match 'CP210|Silicon Labs|CH340|CH341|CH910|UART|USB.*Serial' -and
        $_.FriendlyName -match '\(COM\d+\)'
    }
}

function Show-DriverHelp {
    $broken = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
        ($_.FriendlyName -match 'CP210|Silicon Labs|CH340|CH910|UART' -or $_.InstanceId -match 'VID_10C4&PID_EA60|VID_1A86') -and
        $_.Status -ne 'OK'
    }
    if (-not $broken) { return $false }

    Write-Host ""
    Write-Host "[WARNING] The ESP32 is plugged in, but its Windows USB driver is missing:" -ForegroundColor Red
    $broken | ForEach-Object { Write-Host "   - $($_.FriendlyName) [$($_.InstanceId)]" -ForegroundColor Yellow }
    Write-Host "  1. Download the driver for your board's USB chip:" -ForegroundColor White
    Write-Host "     CP2102: https://www.silabs.com/developers/usb-to-uart-bridge-vcp-drivers" -ForegroundColor White
    Write-Host "     CH340:  https://www.wch-ic.com/downloads/CH341SER_EXE.html" -ForegroundColor White
    Write-Host "  2. Install it, then unplug and replug the USB cable. This window continues by itself." -ForegroundColor White
    return $true
}

function Wait-Esp32ComPort {
    $asked = $false
    $driverShown = $false
    $waited = 0
    while ($true) {
        $ports = @(Find-Esp32ComPorts)
        if ($ports.Count -eq 1) {
            Write-Host "[OK] Found ESP32: $($ports[0].FriendlyName)" -ForegroundColor Green
            return [regex]::Match($ports[0].FriendlyName, 'COM\d+').Value
        }
        if ($ports.Count -gt 1) {
            # Erasing the wrong board cannot be undone, so never guess.
            Write-Host "[INFO] More than one USB serial device is connected:" -ForegroundColor Yellow
            $ports | ForEach-Object { Write-Host "   - $($_.FriendlyName)" -ForegroundColor Yellow }
            $choice = (Read-Host "Type the port of the ESP32 to erase and flash, for example COM5").Trim().ToUpper()
            if ($ports | Where-Object { $_.FriendlyName -match "\($([regex]::Escape($choice))\)" }) { return $choice }
            Write-Host "That port is not in the list." -ForegroundColor Red
            continue
        }
        if (-not $asked) {
            Write-Host ""
            Write-Host ">>> Plug the ESP32 into this PC with a USB DATA cable now. Waiting... (Ctrl+C to cancel)" -ForegroundColor Yellow
            $asked = $true
        }
        if (-not $driverShown) { $driverShown = Show-DriverHelp }
        Start-Sleep -Seconds 2
        $waited += 2
        if ($waited -eq 30 -and -not $driverShown) {
            Write-Host "Still no ESP32. Try another USB cable (many are charge-only) or another USB port." -ForegroundColor Yellow
        }
    }
}

function Invoke-WithBootHint([string[]]$PioArgs, [string]$What) {
    & $pioExe @PioArgs
    if ($LASTEXITCODE -eq 0) { return }
    Write-Host "[RETRY] $What failed. Hold the BOOT button on the ESP32 now and keep holding it..." -ForegroundColor Yellow
    Start-Sleep -Seconds 4
    & $pioExe @PioArgs
    if ($LASTEXITCODE -eq 0) { return }
    Write-Host "[ERROR] $What failed twice. Close other programs that use the port (Arduino IDE, serial monitor), then run this file again." -ForegroundColor Red
    exit 3
}

Write-Host "=== Setu ESP32: install, erase and flash ===" -ForegroundColor Magenta

$pioExe = Resolve-PlatformIO
if (-not $pioExe) { $pioExe = Install-PlatformIO }
Write-Host "[INFO] Using PlatformIO: $pioExe" -ForegroundColor Cyan

Push-Location $ProjectDir
try {
    Write-Host "[STEP 1/4] Building the firmware (the first time downloads the ESP32 tools, 5-10 minutes)..." -ForegroundColor Cyan
    & $pioExe run
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Build failed. Nothing on the ESP32 was changed." -ForegroundColor Red
        exit 4
    }
    if ($BuildOnly) {
        Write-Host "[OK] Build finished (-BuildOnly set, no board touched)." -ForegroundColor Green
        exit 0
    }

    Write-Host "[STEP 2/4] Looking for the ESP32..." -ForegroundColor Cyan
    $targetPort = $Port
    if (-not $targetPort) { $targetPort = Wait-Esp32ComPort }

    if ($SkipErase) {
        Write-Host "[STEP 3/4] Skipping erase (-SkipErase set)." -ForegroundColor DarkGray
    } else {
        Write-Host "[STEP 3/4] Erasing all old data on $targetPort. Do not unplug the board." -ForegroundColor Cyan
        Invoke-WithBootHint @("run", "-t", "erase", "--upload-port", $targetPort) "Erase"
        Write-Host "[OK] Old data erased." -ForegroundColor Green
    }

    Write-Host "[STEP 4/4] Installing the new firmware on $targetPort (about 2 minutes)..." -ForegroundColor Cyan
    Invoke-WithBootHint @("run", "-t", "upload", "--upload-port", $targetPort) "Upload"

    Write-Host ""
    Write-Host "[DONE] The new firmware is on the ESP32." -ForegroundColor Green
    if (-not $SkipErase) {
        Write-Host "  Next, give it your Wi-Fi again:" -ForegroundColor Green
        Write-Host "  1. On the phone, join the Wi-Fi named 'Setu-ESP32-Setup'." -ForegroundColor Green
        Write-Host "  2. The setup page opens by itself. If not, open http://192.168.4.1" -ForegroundColor Green
        Write-Host "  3. Enter your home Wi-Fi name and password, then tap Save." -ForegroundColor Green
    }

    if ($Monitor) {
        Write-Host ""
        Write-Host "[MONITOR] Live sensor messages follow. Type STATUS and press Enter to check every sensor. Ctrl+C to close." -ForegroundColor Cyan
        & $pioExe device monitor --port $targetPort --baud 115200
        exit 0
    }
}
finally {
    Pop-Location
}
