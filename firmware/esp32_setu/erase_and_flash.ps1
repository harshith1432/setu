<#
.SYNOPSIS
    One-shot "new device" provisioning: full chip erase + fresh firmware flash
    for the Setu / SeriCare ESP32 (CP2102/CH340/CH9102 USB-UART).

    Intended for bringing up a brand-new ESP32 board: wipes any leftover NVS
    data (old Wi-Fi credentials, device key, shed/farmer assignment hints)
    from a previously-used chip so it boots clean and starts its own
    "Setu-ESP32-Setup" Wi-Fi hotspot for provisioning.
.EXAMPLE
    .\erase_and_flash.ps1
    .\erase_and_flash.ps1 -Monitor
    .\erase_and_flash.ps1 -Port COM10 -Monitor
    .\erase_and_flash.ps1 -SkipErase   # just build + upload, no chip erase
#>
param(
    [string]$Port = "",
    [switch]$Monitor,
    [switch]$SkipErase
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

function Find-Esp32ComPort {
    $presentPorts = Get-PnpDevice -PresentOnly -Class Ports -ErrorAction SilentlyContinue
    $usbUart = $presentPorts | Where-Object {
        $_.Status -eq 'OK' -and
        $_.FriendlyName -match 'CP210|Silicon Labs|CH340|CH341|CH910|UART|USB.*Serial'
    } | Select-Object -First 1

    if ($usbUart -and $usbUart.FriendlyName -match '\((COM\d+)\)') {
        Write-Host "[OK] Found ESP32 USB-UART: $($usbUart.FriendlyName)" -ForegroundColor Green
        return $Matches[1]
    }
    return $null
}

function Show-NoPortHelp {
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
        Write-Host "  3. Unplug & replug the ESP32 USB data cable, verify a Silicon Labs COMx port appears, then re-run this script." -ForegroundColor White
    } else {
        Write-Host ""
        Write-Host "[WARNING] No active USB-to-UART COM port found (CP2102 / CH340 / CH9102)." -ForegroundColor Yellow
        Write-Host "Note: Standard Bluetooth Serial COM ports are ignored." -ForegroundColor DarkGray
        Write-Host "Check: (1) ESP32 is plugged in with a DATA-capable USB cable (not charge-only), and" -ForegroundColor White
        Write-Host "       (2) Silicon Labs CP210x VCP driver is installed if using a CP2102 DevKit v1." -ForegroundColor White
    }
}

$pioExe = Resolve-PlatformIO
if (-not $pioExe) {
    Write-Host "[ERROR] PlatformIO CLI ('pio') was not found on this PC." -ForegroundColor Red
    Write-Host "Install it via: python -m pip install -U platformio" -ForegroundColor Yellow
    exit 1
}

Write-Host "[INFO] Using PlatformIO: $pioExe" -ForegroundColor Cyan
Write-Host "=== Setu ESP32 New-Device Provisioning (Erase + Flash) ===" -ForegroundColor Magenta

Push-Location $ProjectDir
try {
    $targetPort = $Port
    if (-not $targetPort) {
        Write-Host "[STEP 1/4] Detecting ESP32 USB-to-UART COM port..." -ForegroundColor Cyan
        $targetPort = Find-Esp32ComPort
    }
    if (-not $targetPort) {
        Show-NoPortHelp
        exit 2
    }

    if (-not $SkipErase) {
        Write-Host "[STEP 2/4] Erasing ENTIRE flash on $targetPort (wipes old Wi-Fi/device-key/NVS data)..." -ForegroundColor Cyan
        Write-Host "           This can take 10-30 seconds. Do not unplug the board." -ForegroundColor DarkGray
        & $pioExe run -t erase --upload-port $targetPort
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] Chip erase failed on $targetPort." -ForegroundColor Red
            Write-Host "Tip: If esptool times out at 'Connecting...', hold the ESP32 BOOT button while erase starts." -ForegroundColor Yellow
            exit $LASTEXITCODE
        }
        Write-Host "[OK] Flash erased." -ForegroundColor Green
    } else {
        Write-Host "[STEP 2/4] Skipping erase (-SkipErase set)." -ForegroundColor DarkGray
    }

    Write-Host "[STEP 3/4] Building Setu ESP32 firmware (esp32dev)..." -ForegroundColor Cyan
    & $pioExe run
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Build failed (exit code $LASTEXITCODE)." -ForegroundColor Red
        exit $LASTEXITCODE
    }

    Write-Host "[STEP 4/4] Flashing fresh firmware to $targetPort..." -ForegroundColor Cyan
    & $pioExe run -t upload --upload-port $targetPort
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Upload failed on $targetPort." -ForegroundColor Red
        Write-Host "Tip: If esptool times out at 'Connecting...', hold the ESP32 BOOT button while upload starts." -ForegroundColor Yellow
        exit $LASTEXITCODE
    }

    Write-Host ""
    Write-Host "[DONE] New ESP32 board is erased and flashed with fresh Setu firmware!" -ForegroundColor Green
    Write-Host "       It will boot with no saved Wi-Fi and start broadcasting the" -ForegroundColor Green
    Write-Host "       'Setu-ESP32-Setup' hotspot at http://192.168.4.1 for provisioning." -ForegroundColor Green

    if ($Monitor) {
        Write-Host ""
        Write-Host "[MONITOR] Opening 115200 baud serial monitor (Ctrl+C to exit)..." -ForegroundColor Cyan
        & $pioExe device monitor --port $targetPort --baud 115200
    }
}
finally {
    Pop-Location
}
