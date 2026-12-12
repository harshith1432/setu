<#
.SYNOPSIS
    Build and flash the Setu / SeriCare ESP32 firmware over USB (CP2102/CH340/CH9102).
.EXAMPLE
    .\flash.ps1
    .\flash.ps1 -Monitor
    .\flash.ps1 -Port COM10 -Monitor
    .\flash.ps1 -BuildOnly
#>
param(
    [string]$Port = "",
    [switch]$Monitor,
    [switch]$BuildOnly
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-PlatformIO {
    $cmd = Get-Command pio -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $candidates = @(
        "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe",
        "$env:APPDATA\Python\Python313\Scripts\pio.exe",
        "$env:APPDATA\Python\Python312\Scripts\pio.exe",
        "$env:APPDATA\Python\Python311\Scripts\pio.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python313\Scripts\pio.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\Scripts\pio.exe"
    )
    foreach ($path in $candidates) {
        if (Test-Path $path) { return $path }
    }
    return $null
}

$pioExe = Resolve-PlatformIO
if (-not $pioExe) {
    Write-Host "[ERROR] PlatformIO CLI ('pio') was not found on this PC." -ForegroundColor Red
    Write-Host "Install it via: python -m pip install -U platformio" -ForegroundColor Yellow
    exit 1
}

Write-Host "[INFO] Using PlatformIO: $pioExe" -ForegroundColor Cyan

Push-Location $ProjectDir
try {
    Write-Host "[STEP 1/2] Building ESP32 firmware (esp32dev)..." -ForegroundColor Cyan
    & $pioExe run
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Build failed (exit code $LASTEXITCODE)." -ForegroundColor Red
        exit $LASTEXITCODE
    }

    if ($BuildOnly) {
        Write-Host "[OK] Build succeeded (-BuildOnly set, skipping upload)." -ForegroundColor Green
        exit 0
    }

    Write-Host "[STEP 2/2] Detecting ESP32 USB-to-UART COM port..." -ForegroundColor Cyan
    $targetPort = $Port

    if (-not $targetPort) {
        $presentPorts = Get-PnpDevice -PresentOnly -Class Ports -ErrorAction SilentlyContinue
        $usbUart = $presentPorts | Where-Object {
            $_.Status -eq 'OK' -and
            $_.FriendlyName -match 'CP210|Silicon Labs|CH340|CH341|CH910|UART|USB.*Serial'
        } | Select-Object -First 1

        if ($usbUart -and $usbUart.FriendlyName -match '\((COM\d+)\)') {
            $targetPort = $Matches[1]
            Write-Host "[OK] Found ESP32 USB-UART: $($usbUart.FriendlyName)" -ForegroundColor Green
        }
    }

    if (-not $targetPort) {
        $brokenCp210x = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
            ($_.FriendlyName -match 'CP210|Silicon Labs|CH340|CH910|UART' -or $_.InstanceId -match 'VID_10C4&PID_EA60') -and
            $_.Status -ne 'OK'
        }

        if ($brokenCp210x) {
            Write-Host ""
            Write-Host "[WARNING] ESP32 USB bridge detected, but its Windows driver is MISSING or in Error state:" -ForegroundColor Red
            $brokenCp210x | ForEach-Object {
                Write-Host "   - $($_.FriendlyName) [$($_.InstanceId)] Status=$($_.Status)" -ForegroundColor Yellow
            }
            Write-Host ""
            Write-Host "How to fix Silicon Labs CP2102 (VID_10C4 / PID_EA60) driver on Windows:" -ForegroundColor Cyan
            Write-Host "  1. Download 'CP210x Universal Windows Driver' from:" -ForegroundColor White
            Write-Host "     https://www.silabs.com/developers/usb-to-uart-bridge-vcp-drivers" -ForegroundColor White
            Write-Host "  2. Extract the ZIP -> right-click 'silabser.inf' -> Install (or Device Manager -> Update Driver)." -ForegroundColor White
            Write-Host "  3. Unplug & replug the ESP32 USB data cable, verify a Silicon Labs COMx port appears, then re-run .\flash.ps1" -ForegroundColor White
        } else {
            Write-Host ""
            Write-Host "[WARNING] No active USB-to-UART COM port found (CP2102 / CH340 / CH9102)." -ForegroundColor Yellow
            Write-Host "Note: Standard Bluetooth Serial COM ports are ignored." -ForegroundColor DarkGray
            Write-Host "Check: (1) ESP32 is plugged in with a DATA-capable USB cable (not charge-only), and" -ForegroundColor White
            Write-Host "       (2) Silicon Labs CP210x VCP driver is installed if using a CP2102 DevKit v1." -ForegroundColor White
        }
        exit 2
    }

    Write-Host "[FLASH] Uploading firmware to $targetPort..." -ForegroundColor Cyan
    & $pioExe run -t upload --upload-port $targetPort
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Upload failed on $targetPort." -ForegroundColor Red
        Write-Host "Tip: If esptool times out at 'Connecting...', hold the ESP32 BOOT button while upload starts." -ForegroundColor Yellow
        exit $LASTEXITCODE
    }

    Write-Host "[OK] Firmware flashed successfully to $targetPort!" -ForegroundColor Green

    if ($Monitor) {
        Write-Host "[MONITOR] Opening 115200 baud serial monitor (Ctrl+C to exit)..." -ForegroundColor Cyan
        & $pioExe device monitor --port $targetPort --baud 115200
    }
}
finally {
    Pop-Location
}
