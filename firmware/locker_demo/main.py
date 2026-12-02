"""Adafruit HUZZAH32 Feather demo: onboard red LED on GPIO13, active high."""
import json
import sys
import select
from machine import Pin

VERSION = "smartstorage-locker-1"
INDICATOR_PIN = 13
indicator = Pin(INDICATOR_PIN, Pin.OUT, value=0)


def reply(message):
    message["indicator_pin"] = INDICATOR_PIN
    message["indicator_on"] = bool(indicator.value())
    sys.stdout.write(json.dumps(message) + "\n")


def run():
    poller = select.poll()
    poller.register(sys.stdin, select.POLLIN)
    recent = []
    buffer = ""
    overflow = False
    reply({"event": "ready", "firmware": VERSION})
    while True:
        if not poller.poll(100):
            continue
        char = sys.stdin.read(1)
        if not char:
            continue
        if char != "\n":
            if len(buffer) < 512 and not overflow:
                buffer += char
            else:
                buffer = ""
                overflow = True
            continue
        line, buffer = buffer.strip(), ""
        if overflow:
            overflow = False
            indicator.off()
            continue
        if not line:
            continue
        try:
            command = json.loads(line)
            if not isinstance(command, dict):
                raise ValueError("object required")
            request_id = command.get("id")
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
                raise ValueError("invalid id")
            if command.get("action") == "ping":
                reply({"id": request_id, "event": "pong", "firmware": VERSION})
                continue
            if command.get("action") != "decision" or type(command.get("allow")) is not bool:
                raise ValueError("invalid decision")
            cached = next((entry for entry in recent if entry[0] == request_id), None)
            if cached:
                if cached[1] != command["allow"]:
                    raise ValueError("id reused with different decision")
                reply(cached[2])
                continue
            result = {"id": request_id, "event": "result", "firmware": VERSION,
                      "result": "lock open" if command["allow"] else "lock unopen"}
            indicator.value(1 if command["allow"] else 0)
            recent.append((request_id, command["allow"], result))
            if len(recent) > 16:
                recent.pop(0)
            reply(result)
        except (ValueError, TypeError, KeyError):
            indicator.off()
            reply({"event": "error", "result": "lock unopen"})


try:
    run()
finally:
    indicator.off()
