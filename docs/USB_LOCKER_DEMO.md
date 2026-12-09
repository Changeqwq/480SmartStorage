# USB locker demonstration

This demo uses the PC camera, the existing local Flask WebApp/SQLite database,
and an ESP32-WROOM board connected by USB. Wi-Fi is not used. The PC decodes QR
codes and sends them to the existing authenticated `/api/locker/scan` endpoint.
ESP32 runs MicroPython and returns a simulated lock result. Board-specific LED
settings live in `firmware/locker_demo/board_config.py`; no real lock is driven. The ESP32 does not read the
camera or database directly.

## Current board: 30-pin ESP32 DevKit-style (2026-12-04)

The newly connected board is COM6, CP210x serial `0001`, ESP32-D0WD-V3 revision
3.1, 4 MiB flash, MAC `a4:f0:0f:61:03:b8`. It supports the same ESP32_GENERIC
runtime and USB protocol as the original Feather. Exact clone vendor is not
identifiable from its photo/USB descriptor. Its current LED profile uses GPIO2,
active high, the common user-LED wiring on this board style. The red power light
stays on independently; the expected user LED is usually blue. A pin-level
software check cannot prove the physical LED connection: confirm the visible
LED during `--device-check`. Change the profile if the clone's wiring differs.
For this specific connected board, the user visually confirmed GPIO2 blinking
on 2026-12-04, in addition to software pin-level readback.

Upload BOTH settings and program, then reset (adjust COM port as necessary):

```powershell
.\.venv\Scripts\python.exe -m mpremote connect COM6 fs cp firmware/locker_demo/board_config.py :board_config.py
.\.venv\Scripts\python.exe -m mpremote connect COM6 fs cp firmware/locker_demo/main.py :main.py
.\.venv\Scripts\python.exe -m mpremote connect COM6 reset
```

To return to the original Feather, upload `firmware/locker_demo/profiles/huzzah32.py`
as `:board_config.py` instead. `profiles/no_led.py` disables GPIO output entirely.
The earlier Feather-only LED diagram below applies to that board, not the current
30-pin USB-C board. The PC auto-detects the sole CP210x board, so WebApp/QR formats
and the C-key/`--close` operation are unchanged. Hardware tests use the current
profile; set `LOCKER_TEST_LED_PIN=13` when testing the original Feather.

Installation note for this new board: bulk stub-based flash reads repeatedly
stalled, and the slow ROM backup attempts were not completed. No complete
original-firmware backup exists for MAC `a4:f0:0f:61:03:b8`. The demo replaces its
previous program. The 2026-12-02 backup referenced later is for the old Feather
and must not be described as this board's original image. This board was erased
with esptool 5.1.0 and written with `--no-stub --baud 460800 write-flash -z
--flash-mode dio --flash-size 4MB 0x1000 <firmware.bin>`.

## Built-in LED indicator (Adafruit HUZZAH32 Feather)

The actual board photo identifies an Adafruit HUZZAH32 ESP32 Feather, not a
38-pin DevKitC. Its built-in red LED next to the micro-USB port is connected to
GPIO13 with an onboard resistor. No external wires, LED, or resistor are needed.
The separate CHG light is a charging indicator and is not the demo LED.
The earlier GPIO23 / 38-pin DevKitC diagram does not apply to this Feather.
The revised [board LED location diagram](../firmware/locker_demo/pinout.svg)
shows the onboard indicator, not a complete header pinout.
Official pinout: https://learn.adafruit.com/adafruit-huzzah32-esp32-feather/pinouts

`lock open` drives GPIO13 high and lights the LED. `lock unopen` drives it low
and turns the LED off. It stays in that state until the next decision or reset.
Firmware starts with the LED off; invalid serial commands and program exit
also turn it off. Ping does not change the indicator. Backend errors trigger a
best-effort off command. If the serial connection itself fails, the PC cannot
guarantee delivery of that command; reset/unplug the ESP32 to clear the LED.
Serial replies include `indicator_pin` and `indicator_on` for diagnostics.

## Start

1. Keep the ESP32 connected. Close Arduino Serial Monitor, mpremote, and other
   applications using its COM port.
2. Start the WebApp in one terminal: `.\.venv\Scripts\python.exe app.py`.
3. Double-click `Run-Locker-Demo.cmd` in a second window.
4. Show a QR from the loan page to the PC camera. Use Q, Esc, or close the preview
   window to exit. The bridge automatically finds the CP210x serial port, even if
   its COM number changes. If multiple boards are connected, specify `--port COM5`.

The terminal prints exactly `lock open` after backend acceptance AND ESP32
acknowledgment. It prints `lock unopen` for a rejected scan or processing error.
Diagnostic details are printed separately on stderr. Camera frames are not saved
or transmitted. If camera 0 is unavailable, run
`.\.venv\Scripts\python.exe scripts\locker_demo.py --camera 1`.

Install PC dependencies on a fresh setup:
`.\.venv\Scripts\python.exe -m pip install -r requirements-demo.txt`.
The WebApp's normal requirements must already be installed.

## Lending workflow

### Close / reset the simulated locker

While scanning, focus the camera preview and press **C**. This sends the ESP32 a
false decision, prints `lock unopen`, and turns off the built-in LED. It does not
return an item or modify any database record. The close operation remains
available even if the WebApp is offline.

Without the scanner running, double-click `Close-Locker.cmd`, or run
`.\.venv\Scripts\python.exe scripts\locker_demo.py --close`.
This mode needs neither camera nor WebApp. Only one process can use the COM port;
use C if the scanner already owns it. Q quits the scanner; it does not close the
simulated lock automatically. No firmware reflash is needed for this PC-side
addition because firmware already supports false decisions.

### Scan order QR codes

Uses GitHub main `ee038b2`: order QR formats are `SS1-D-ORDER_ID-STUDENT_ID-TA_ID`,
`SS1-P-ORDER_ID-STUDENT_ID`, and `SS1-R-ORDER_ID-STUDENT_ID`. The bridge forwards
the entire decoded string without rewriting or parsing IDs. One scan updates
every loan line in the order. Legacy codes remain the backend's responsibility.

Use existing test accounts, add items to the cart, and request checkout first. A TA scans its D code to
mark the item ready, the student scans P to pick it up, then R to return it.
Refresh the loan page after each scan. Successful scans update the existing
database exactly as the previous PowerShell simulator did. Completed/repeated
scans are rejected by the backend. Remove a QR from view for at least 1.5 seconds
before attempting it again. Keep the scanner pointed at one code at a time.

This is an immediate simulated transaction: the backend commits the business
event before the ESP32 response. If the cable is disconnected after backend
acceptance, the terminal reports failure but the loan may already have advanced.
Check the loan page before retrying. A real lock needs a separate authorization,
physical action, and completion protocol. Current predictable QR codes are for
the supervised demo, not secure standalone pickup credentials.

## Checks

No database access (both result strings should appear):
`.\.venv\Scripts\python.exe scripts\locker_demo.py --device-check`

Camera-only check, no stored images or database access:
`.\.venv\Scripts\python.exe scripts\locker_demo.py --camera-check`

Manual one-shot scan, which DOES update the loan on success:
`.\.venv\Scripts\python.exe scripts\locker_demo.py --code SS1-P-ORDER_ID-STUDENT_ID`

## Firmware

Source: `firmware/locker_demo/main.py`. Uses the ESP32 USB-UART console at 115200
baud. Each newline-delimited JSON request has a unique `id` and either
`{"action":"ping"}` or `{"action":"decision","allow":true}`. Responses echo
the ID, identify firmware `smartstorage-locker-1`, and return `pong` or a `result`.
Decisions require a real JSON boolean. Repeated IDs are cached in RAM to avoid
re-executing a request. The computer owns all business authorization.

MicroPython ESP32_GENERIC installation reference:
https://micropython.org/download/ESP32_GENERIC/

With esptool and mpremote installed, after backing up the existing flash, install
the matching official generic firmware at 0x1000 (erase first for first install).
Copy the application with:
`python -m mpremote connect COM5 fs cp firmware/locker_demo/main.py :main.py`
and reset the board. Do not run the bridge and mpremote at the same time.

The initial installation on this computer used official
`ESP32_GENERIC-20250911-v1.26.1.bin` (SHA256
`6b5272b6edd15fc4d1627ec559a27a5d5a7b86e5ea7f8013941eb10c877edd4e`).
Install flashing tools with `python -m pip install -r requirements-firmware.txt`.
The original borrowed board's complete 4 MiB image is backed up outside the repo
at `../../Logs/esp32-tools/esp32-before-locker-demo-20261202.bin` (SHA256
`046c80f8c6449d0f2af72a924062e3c9b7fe6de8fa0dea8a390279e54ce284c6`).
To restore that original image after the demo, close the bridge and run from the
repository root (this replaces the demo):
`python -m esptool --port COM5 --baud 460800 write-flash 0x0 ../../Logs/esp32-tools/esp32-before-locker-demo-20261202.bin`.
