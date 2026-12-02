"""PC camera -> local WebApp/database -> ESP32 -> terminal locker demo."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
import uuid

import serial
from serial.tools import list_ports
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = "smartstorage-locker-1"


def info(message):
    print(message, file=sys.stderr, flush=True)


def find_port(explicit=None):
    if explicit:
        return explicit
    devices = [p.device for p in list_ports.comports()
               if p.vid == 0x10C4 and p.pid == 0xEA60]
    if len(devices) != 1:
        raise RuntimeError("Connect exactly one CP210x ESP32 or pass --port COM5.")
    return devices[0]


class Board:
    def __init__(self, port):
        self.port = serial.Serial()
        self.port.port = port
        self.port.baudrate = 115200
        self.port.timeout = 0.2
        self.port.write_timeout = 2
        # Avoid intentionally resetting the board each time the scanner starts.
        self.port.dtr = False
        self.port.rts = False
        self.port.open()
        time.sleep(2)
        self.port.reset_input_buffer()
        # Discard any incomplete line left by a previous bridge process.
        self.port.write(b"\n")

    def close(self):
        self.port.close()

    def exchange(self, action, allow=None):
        request_id = uuid.uuid4().hex
        payload = {"id": request_id, "action": action}
        if allow is not None:
            payload["allow"] = allow
        self.port.write((json.dumps(payload) + "\n").encode("ascii"))
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            line = self.port.read_until(b"\n", 1024)
            try:
                reply = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(reply, dict) and reply.get("id") == request_id:
                expected = "pong" if action == "ping" else "result"
                if reply.get("event") != expected or reply.get("firmware") != FIRMWARE:
                    raise RuntimeError("Unexpected ESP32 firmware response.")
                if action == "decision":
                    result = "lock open" if allow else "lock unopen"
                    if reply.get("result") != result:
                        raise RuntimeError("ESP32 decision does not match backend authorization.")
                return reply
        raise RuntimeError("ESP32 response timed out; no simulated opening confirmed.")


def locker_key():
    load_dotenv(ROOT / ".env")
    key = os.getenv("LOCKER_API_KEY", "").strip()
    if not key:
        path = ROOT / "instance" / "locker.key"
        if path.exists():
            key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise RuntimeError("Start app.py once to create the local locker API key.")
    return key


def submit_scan(base_url, key, code):
    parsed = urlsplit(base_url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username or parsed.password or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment):
        raise RuntimeError("This USB demo requires a local http://127.0.0.1:PORT WebApp.")
    request = Request(base_url.rstrip("/") + "/api/locker/scan",
                      data=json.dumps({"code": code}).encode("utf-8"),
                      headers={"Content-Type": "application/json", "X-Locker-Key": key},
                      method="POST")
    # Do not forward the local key through redirects.
    from urllib.request import HTTPRedirectHandler, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    try:
        with build_opener(NoRedirect).open(request, timeout=5) as response:
            result = json.load(response)
        if not isinstance(result, dict) or not isinstance(result.get("loan_id"), int):
            raise RuntimeError("Backend returned an unexpected response; check loan status.")
        return True, f"Order {result.get('order_id')}, loan {result['loan_id']}: {result.get('status')}"
    except HTTPError as error:
        try:
            detail = json.loads(error.read()).get("error", "Scan rejected")
        except (ValueError, AttributeError):
            detail = "Backend request failed"
        if error.code == 409:
            return False, str(detail)
        raise RuntimeError(f"Backend HTTP {error.code}: {detail}") from error
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Cannot confirm backend response. Check WebApp/loan status before retrying.") from error


def process_code(board, base_url, key, code):
    accepted = False
    try:
        board.exchange("ping")  # Check hardware before changing database state.
        accepted, detail = submit_scan(base_url, key, code.strip())
        reply = board.exchange("decision", accepted)
        print(reply["result"], flush=True)
        info(detail)
        return accepted
    except (RuntimeError, serial.SerialException, ValueError) as error:
        # If communication still works, clear a previous successful indication.
        try:
            board.exchange("decision", False)
        except (RuntimeError, serial.SerialException, ValueError):
            pass
        print("lock unopen", flush=True)
        info(str(error))
        if accepted:
            info("Backend already accepted this scan. Refresh the loan page; do not retry blindly.")
        return False


def close_locker(board):
    """Reset the simulated lock/LED without a QR scan or database operation."""
    reply = board.exchange("decision", False)
    print(reply["result"], flush=True)
    info("Simulated locker closed; LED off. Loan records were not changed.")


class ScanGate:
    """Each code must leave view for a second before it can be scanned again."""
    def __init__(self):
        self.last_seen = {}

    def accept(self, code, now):
        previous = self.last_seen.get(code)
        self.last_seen[code] = now
        self.last_seen = {key: value for key, value in self.last_seen.items() if now - value < 60}
        return previous is None or now - previous >= 1.5


def open_camera(index):
    import cv2
    capture = cv2.VideoCapture(index, cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY)
    if not capture.isOpened():
        capture.release()
        raise RuntimeError("Cannot open camera. Close Teams/Zoom or try --camera 1.")
    return capture


def camera_loop(board, base_url, key, index, preview=True):
    import cv2
    capture = open_camera(index)
    detector = cv2.QRCodeDetector()
    gate = ScanGate()
    label = "Show QR; C = close; Q / Esc = quit"
    info("Camera ready. C closes the simulated lock; Q / Esc quits. Remove QR before rescanning.")
    failures = 0
    try:
        while True:
            ok, frame = capture.read()
            if not ok:
                failures += 1
                if failures >= 30:
                    raise RuntimeError("Camera stopped returning frames.")
                time.sleep(0.05)
                continue
            failures = 0
            code, points, _ = detector.detectAndDecode(frame)
            if code and gate.accept(code, time.monotonic()):
                allowed = process_code(board, base_url, key, code)
                label = "lock open" if allowed else "lock unopen"
                # Include the blocking backend/serial time in the suppression window.
                gate.last_seen[code] = time.monotonic()
            if preview:
                cv2.putText(frame, label, (15, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                            (0, 220, 0) if label == "lock open" else (0, 180, 255), 2)
                cv2.imshow("SmartStorage QR demo - Q to quit", frame)
                pressed = cv2.waitKey(1) & 0xFF
                if pressed in (ord("c"), ord("C")):
                    close_locker(board)
                    label = "lock unopen"
                if pressed in (ord("q"), 27):
                    break
                if cv2.getWindowProperty("SmartStorage QR demo - Q to quit", cv2.WND_PROP_VISIBLE) < 1:
                    break
    finally:
        capture.release()
        cv2.destroyAllWindows()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="Auto-detect CP210x by default")
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--no-preview", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--code", help="Submit one QR text without camera (updates loan on success)")
    mode.add_argument("--device-check", action="store_true", help="Test ESP32 only; no database changes")
    mode.add_argument("--camera-check", action="store_true", help="Read one frame; do not scan or save it")
    mode.add_argument("--close", action="store_true", help="Close simulated lock / LED; no camera or database access")
    args = parser.parse_args()
    board = None
    try:
        if args.camera_check:
            capture = open_camera(args.camera)
            try:
                for _ in range(30):
                    ok, frame = capture.read()
                    if ok:
                        info(f"Camera OK: {frame.shape[1]} x {frame.shape[0]}; frame not saved.")
                        return 0
                raise RuntimeError("Camera opened but no frame received.")
            finally:
                capture.release()
        port = find_port(args.port)
        board = Board(port)
        board.exchange("ping")
        info(f"ESP32 ready on {port}; simulated lock only.")
        if args.close:
            close_locker(board)
            return 0
        if args.device_check:
            for allow in (True, False):
                print(board.exchange("decision", allow)["result"], flush=True)
            info("Device check passed; database was not accessed.")
            return 0
        key = locker_key()
        if args.code is not None:
            return 0 if process_code(board, args.base_url, key, args.code) else 1
        camera_loop(board, args.base_url, key, args.camera, not args.no_preview)
        return 0
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, serial.SerialException, OSError) as error:
        info(f"Demo stopped: {error}")
        return 1
    finally:
        if board:
            board.close()


if __name__ == "__main__":
    raise SystemExit(main())
