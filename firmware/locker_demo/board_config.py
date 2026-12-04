"""Current 30-pin ESP32 DevKit-style board (USB serial 0001, COM6).

GPIO2 was verified by pin readback and user-observed on/off blinking on
2026-12-04. Other clone boards still require checking their own LED wiring.
"""
BOARD_NAME = "ESP32 DevKit-style 30-pin"
INDICATOR_PIN = 2
INDICATOR_ACTIVE_HIGH = True
