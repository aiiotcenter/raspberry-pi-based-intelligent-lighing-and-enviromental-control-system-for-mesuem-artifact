#!/usr/bin/env python3
"""
Smart Museum - Admin Panel (real sensor data)

Reads the ESP32 over USB and/or Wi-Fi, stores the readings in an SQLite database,
raises alarms based on thresholds and serves an admin panel in the browser.

Usage:
    python3 panel.py               # finds the ESP32 automatically
    python3 panel.py --port /dev/cu.usbserial-0001
    python3 panel.py --demo        # fake data, no ESP32 needed
Then open in a browser:  http://localhost:8000

No extra libraries needed (uses pyserial if installed, otherwise its own reader).
Runs on macOS, Linux and Raspberry Pi. Python 3.8 or newer.
"""

import argparse
import csv
import glob
import io
import json
import math
import os
import platform
import random
import smtplib
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BASE_DIR / "settings.json"
DATABASE = BASE_DIR / "readings.db"
PAGE_FILE = BASE_DIR / "panel.html"

# ---------------------------------------------------------------- default settings
DEFAULTS = {
    # environment thresholds (typical museum values)
    "temp_min": 18.0,
    "temp_max": 24.0,
    "humidity_min": 40.0,
    "humidity_max": 60.0,
    "lux_max": 200.0,            # warn if the estimated lux on the artwork goes above this
    "daily_dose_max": 1000.0,    # warn if the total lux*hours in one day goes above this
    "critical_margin_temp": 2.0,  # this far past the limit counts as "critical"
    "critical_margin_humidity": 5.0,
    "alarm_delay_s": 10,      # value must stay out of range this long before an alarm (avoids flapping)
    # lighting (sent to the ESP32)
    "dim_brightness": 10,
    "full_brightness": 100,
    "hold_s": 10,
    "light_limit_pct": 100,    # ESP32 dims the lamp if LDR % goes above this (100 = off)
    "pir_filter_ms": 300,        # PIR must stay HIGH this many ms to count as motion
    # estimated lux
    "lux_calibration": 1.0,      # compare with a real lux meter and adjust this factor
    # notifications
    "mac_notification": True,       # desktop notification on macOS
    "email_enabled": False,
    "email_smtp": "smtp.gmail.com",
    "email_port": 587,
    "email_user": "",
    "email_password": "",          # for Gmail, use an "app password"
    "email_recipient": "",
    # logging
    "log_interval_s": 5,
    "retention_days": 30,
}

SETTING_TYPES = {k: type(v) for k, v in DEFAULTS.items()}


def load_settings():
    settings = dict(DEFAULTS)
    if SETTINGS_FILE.exists():
        try:
            settings.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
        except (ValueError, OSError) as e:
            print(f"[WARNING] could not read settings.json ({e}), using defaults")
    return settings


def save_settings(settings):
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")


def ldr_to_lux(raw, calibration=1.0):
    """Estimated lux from the raw LDR value (0..4095), using the formula tested on 28 November."""
    if raw is None:
        return None
    v = raw * 3.3 / 4095.0
    if v < 0.01:
        return 0.0
    if v > 3.29:
        v = 3.29
    r = 10000.0 * (3.3 - v) / v          # LDR resistance (ohm)
    return round(500.0 / (r / 1000.0) * calibration, 1)


# ---------------------------------------------------------------- serial port
class SerialPort:
    """Uses pyserial if available, otherwise a simple termios-based reader."""

    def __init__(self, path, baud=115200):
        self.path = path
        self._ser = None
        self._fd = None
        try:
            import serial  # type: ignore
            self._ser = serial.Serial(path, baud, timeout=0.2)
        except ImportError:
            self._open_termios(baud)

    def _open_termios(self, baud):
        import termios
        fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attr = termios.tcgetattr(fd)
        attr[0] = 0                                                   # iflag
        attr[1] = 0                                                   # oflag
        attr[2] = termios.CS8 | termios.CREAD | termios.CLOCAL        # cflag
        attr[3] = 0                                                   # lflag
        baud_const = getattr(termios, f"B{baud}")
        attr[4] = attr[5] = baud_const
        attr[6][termios.VMIN] = 0
        attr[6][termios.VTIME] = 2
        termios.tcsetattr(fd, termios.TCSANOW, attr)
        import fcntl
        fl = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, fl & ~os.O_NONBLOCK)
        termios.tcflush(fd, termios.TCIOFLUSH)
        self._fd = fd

    def read(self):
        if self._ser is not None:
            return self._ser.read(256)
        import select
        r, _, _ = select.select([self._fd], [], [], 0.2)
        if not r:
            return b""
        data = os.read(self._fd, 256)
        if data == b"":
            raise OSError("port closed")
        return data

    def write(self, data):
        if self._ser is not None:
            self._ser.write(data)
        else:
            os.write(self._fd, data)

    def close(self):
        try:
            if self._ser is not None:
                self._ser.close()
            elif self._fd is not None:
                os.close(self._fd)
        except OSError:
            pass


def find_ports():
    patterns = ["/dev/cu.usbserial*", "/dev/cu.SLAB_USBtoUART*", "/dev/cu.wchusbserial*",
                "/dev/cu.usbmodem*", "/dev/ttyUSB*", "/dev/ttyACM*"]
    found = []
    for d in patterns:
        found.extend(sorted(glob.glob(d)))
    return found


class SerialLink(threading.Thread):
    """Reads JSON lines from the ESP32 over USB, sends commands, reconnects if the link drops."""

    def __init__(self, hub, port=None):
        super().__init__(daemon=True)
        self.hub = hub
        self.fixed_port = port
        self.port = None
        self._serial = None
        self._queue = deque()
        self._lock = threading.Lock()

    def send(self, command):
        with self._lock:
            self._queue.append(command)

    def run(self):
        while True:
            path = self.fixed_port or (find_ports() or [None])[0]
            if not path:
                self.hub.set_connection("none", None, "ESP32 not found. Is the USB cable plugged in?")
                time.sleep(2)
                continue
            try:
                self._serial = SerialPort(path)
            except FileNotFoundError:
                self.hub.set_connection("none", path, "ESP32 not found. Is the USB cable plugged in?")
                time.sleep(2)
                continue
            except Exception as e:  # noqa: BLE001
                self.hub.set_connection("none", path, f"Could not open port: {e}. The Arduino Serial Monitor may be open, please close it.")
                time.sleep(3)
                continue
            self.port = path
            self.hub.set_connection("connecting", path, "Port open, waiting for data")
            print(f"[SERIAL] {path} opened")
            self._settings_pending = True
            buf = b""
            first = time.time()
            try:
                while True:
                    data = self._serial.read()
                    if data:
                        buf += data
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            self._handle_line(line.decode("utf-8", "replace").strip("\r\x00 "))
                    # send the settings once the first data arrives (the ESP32 resets when the port opens)
                    if self._settings_pending and self.hub.last_data_time > first:
                        self._settings_pending = False
                        for k in self.hub.esp_setting_commands():
                            self.send(k)
                    with self._lock:
                        pending = list(self._queue)
                        self._queue.clear()
                    for k in pending:
                        self._serial.write((k + "\n").encode())
                        self.hub.console_add("> " + k)
                        time.sleep(0.05)
            except OSError as e:
                print(f"[SERIAL] connection lost: {e}")
                self.hub.set_connection("none", path, "Connection lost, retrying")
                self._serial.close()
                time.sleep(2)

    def _handle_line(self, line):
        if not line:
            return
        self.hub.console_add(line)
        d = None
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except ValueError:
                return
        elif "temperature=" in line:
            # simple test sketches: "temperature=21.2  humidity=49.3  ldr_raw=1789  light=43  motion=1  lamp=100"
            d = {}
            for part in line.split():
                if "=" in part:
                    k, v = part.split("=", 1)
                    try:
                        d[k] = None if v.lower() == "nan" else float(v)
                    except ValueError:
                        pass
        if not d or not ("temperature" in d or "ldr_raw" in d):
            return
        if self.hub.udp_active():
            return   # data is already arriving over Wi-Fi; USB lines only go to the console
        if "mode" not in d:
            # old firmware without lamp control from the panel: monitoring only
            d.setdefault("visitor", d.get("motion"))
            d.setdefault("pir", d.get("motion"))
            d["dht_error"] = int(d.get("temperature") is None)
            for k in ("ldr_raw", "light", "lamp", "visitor", "pir"):
                if d.get(k) is not None:
                    d[k] = int(d[k])
            d["mode"] = "legacy_code"
            d["target"] = d.get("lamp")
        self.hub.on_data(d, self.port)


UDP_DATA_PORT = 4210    # ESP32 -> panel
UDP_COMMAND_PORT = 4211   # panel -> ESP32


class UdpLink(threading.Thread):
    """Receives ESP32 data over Wi-Fi (UDP). The panel announces itself with a "PANEL"
    broadcast every 2 s, so neither side needs to know the other's IP address
    (IPs change on a phone hotspot)."""

    def __init__(self, hub):
        super().__init__(daemon=True)
        self.hub = hub
        self.esp_ip = None
        self._last_data = 0.0
        import socket
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(("0.0.0.0", UDP_DATA_PORT))
        self.sock.settimeout(1.0)

    def send(self, command):
        if self.esp_ip:
            try:
                self.sock.sendto(command.encode(), (self.esp_ip, UDP_COMMAND_PORT))
                self.hub.console_add("> [Wi-Fi] " + command)
            except OSError as e:
                print(f"[WIFI] could not send: {e}")

    def _hello(self):
        targets = [("255.255.255.255", UDP_COMMAND_PORT)]
        if self.esp_ip:
            targets.append((self.esp_ip, UDP_COMMAND_PORT))
        for h in targets:
            try:
                self.sock.sendto(b"PANEL", h)
            except OSError:
                pass   # no network right now (e.g. Wi-Fi off); try again later

    def run(self):
        last_hello = 0.0
        while True:
            now = time.time()
            if now - last_hello >= 2:
                last_hello = now
                self._hello()
            try:
                data, addr = self.sock.recvfrom(1024)
            except OSError:   # timeout
                continue
            line = data.decode("utf-8", "replace").strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            self.hub.console_add("[Wi-Fi] " + line)
            if not ("temperature" in d or "ldr_raw" in d):
                continue
            new = self.esp_ip != addr[0] or time.time() - self._last_data > 15
            self.esp_ip = addr[0]
            self._last_data = time.time()
            self.hub.udp_last = self._last_data
            if new:
                print(f"[WIFI] ESP32 found at {self.esp_ip}")
                self._hello()
                for k in self.hub.esp_setting_commands():
                    self.send(k)
            self.hub.on_data(d, f"Wi-Fi {self.esp_ip}")


class Bridge:
    """Sends commands over Wi-Fi when the ESP32 is reachable there, otherwise over USB."""

    def __init__(self, hub, serial_link, udp):
        self.hub, self.serial_link, self.udp = hub, serial_link, udp

    @property
    def port(self):
        if self.udp is not None and self.hub.udp_active():
            return f"Wi-Fi {self.udp.esp_ip}"
        return self.serial_link.port

    def send(self, command):
        if self.udp is not None and self.hub.udp_active():
            self.udp.send(command)
        else:
            self.serial_link.send(command)

    def start(self):
        self.serial_link.start()
        if self.udp is not None:
            self.udp.start()


class DemoEsp32(threading.Thread):
    """Generates fake data to try the panel without an ESP32 (the panel shows DEMO)."""

    def __init__(self, hub):
        super().__init__(daemon=True)
        self.hub = hub
        self.port = "DEMO"
        self.lamp = 10
        self.manual = -1
        self.last_motion = 0
        self.settings = {"DIM": 10, "FULL": 100, "HOLD": 10, "LIMIT": 100, "FILTER": 300}

    def send(self, command):
        self.hub.console_add("> " + command)
        k = command.upper().split()
        if k[0] == "AUTO":
            self.manual = -1
        elif k[0] == "LAMP":
            self.manual = max(0, min(100, int(k[1])))
        elif k[0] == "SET" and len(k) == 3 and k[1] in self.settings:
            self.settings[k[1]] = int(k[2])

    def run(self):
        self.hub.set_connection("connected", "DEMO", "Demo mode: fake data")
        t0 = time.time()
        while True:
            now = time.time()
            if random.random() < 0.04:
                self.last_motion = now
            vis = now - self.last_motion < self.settings["HOLD"]
            target = self.manual if self.manual >= 0 else (self.settings["FULL"] if vis else self.settings["DIM"])
            self.lamp += max(-25, min(25, target - self.lamp))
            mins = (now - t0) / 60
            temp = 21 + 1.5 * math.sin(mins / 3) + random.uniform(-0.1, 0.1)
            humidity = 52 + 10 * math.sin(mins / 2.2) + random.uniform(-0.4, 0.4)
            raw = int(900 + self.lamp * 14 + random.uniform(-30, 30))
            line = {"temperature": round(temp, 1), "humidity": round(humidity, 1), "dht_error": 0,
                     "ldr_raw": raw, "light": raw * 100 // 4095, "pir": int(now - self.last_motion < 1),
                     "visitor": int(vis), "lamp": int(self.lamp), "target": int(target),
                     "mode": "manual" if self.manual >= 0 else "auto",
                     "dim": self.settings["DIM"], "full": self.settings["FULL"],
                     "hold": self.settings["HOLD"], "limit": self.settings["LIMIT"],
                     "uptime": int(now - t0)}
            self.hub.console_add(json.dumps(line))
            self.hub.on_data(line)
            time.sleep(1)


# ---------------------------------------------------------------- database
class Database:
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()
        with self._connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS readings(
                ts INTEGER PRIMARY KEY, temperature REAL, humidity REAL, lux REAL,
                light INTEGER, ldr_raw INTEGER, visitor INTEGER, lamp INTEGER);
            CREATE TABLE IF NOT EXISTS alarms(
                id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, level TEXT,
                message TEXT, value REAL, started INTEGER, ended INTEGER, acknowledged INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS alarm_started ON alarms(started);
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def add_reading(self, z, d):
        with self.lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO readings VALUES (?,?,?,?,?,?,?,?)",
                       (z, d.get("temperature"), d.get("humidity"), d.get("lux"), d.get("light"),
                        d.get("ldr_raw"), d.get("visitor"), d.get("lamp")))

    def history(self, started, n_points=400):
        ended = int(time.time())
        bucket = max(1, (ended - started) // n_points)
        with self.lock, self._connect() as db:
            lines = db.execute(
                """SELECT (ts / ?) * ? AS k, ROUND(AVG(temperature),2), ROUND(AVG(humidity),2),
                          ROUND(AVG(lux),1), ROUND(AVG(lamp),1), MAX(visitor)
                   FROM readings WHERE ts >= ? GROUP BY k ORDER BY k""",
                (bucket, bucket, started)).fetchall()
        return [{"z": r[0], "temperature": r[1], "humidity": r[2], "lux": r[3], "lamp": r[4], "visitor": r[5]}
                for r in lines]

    def summary(self, started):
        with self.lock, self._connect() as db:
            r = db.execute("""SELECT MIN(temperature), MAX(temperature), AVG(temperature),
                                     MIN(humidity), MAX(humidity), AVG(humidity), MAX(lux), COUNT(*)
                              FROM readings WHERE ts >= ?""", (started,)).fetchone()
        names = ["temp_min", "temp_max", "temp_avg", "humidity_min", "humidity_max", "humidity_avg", "lux_max", "count"]
        return {a: (round(v, 1) if isinstance(v, float) else v) for a, v in zip(names, r)}

    def csv(self, started):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["time", "temperature_C", "humidity_pct", "estimated_lux", "light_pct", "ldr_raw", "visitor", "lamp_pct"])
        with self.lock, self._connect() as db:
            for r in db.execute("SELECT * FROM readings WHERE ts >= ? ORDER BY ts", (started,)):
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[0]))] + list(r[1:]))
        return out.getvalue()

    def alarm_open(self, key, level, message, value):
        with self.lock, self._connect() as db:
            cur = db.execute("INSERT INTO alarms(key,level,message,value,started) VALUES (?,?,?,?,?)",
                             (key, level, message, value, int(time.time())))
            return cur.lastrowid

    def alarm_update(self, alarm_id, level, message, value):
        with self.lock, self._connect() as db:
            db.execute("UPDATE alarms SET level=?, message=?, value=? WHERE id=?", (level, message, value, alarm_id))

    def alarm_close(self, alarm_id):
        with self.lock, self._connect() as db:
            db.execute("UPDATE alarms SET ended=? WHERE id=?", (int(time.time()), alarm_id))

    def close_open_alarms(self):
        with self.lock, self._connect() as db:
            db.execute("UPDATE alarms SET ended=? WHERE ended IS NULL", (int(time.time()),))

    def alarm_ack(self, alarm_id=None):
        with self.lock, self._connect() as db:
            if alarm_id is None:
                db.execute("UPDATE alarms SET acknowledged=1")
            else:
                db.execute("UPDATE alarms SET acknowledged=1 WHERE id=?", (alarm_id,))

    def alarms(self, limit=200):
        with self.lock, self._connect() as db:
            lines = db.execute("SELECT id,key,level,message,value,started,ended,acknowledged "
                                  "FROM alarms ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        names = ["id", "key", "level", "message", "value", "started", "ended", "acknowledged"]
        return [dict(zip(names, r)) for r in lines]

    def purge(self, day):
        limit = int(time.time()) - day * 86400
        with self.lock, self._connect() as db:
            db.execute("DELETE FROM readings WHERE ts < ?", (limit,))


# ---------------------------------------------------------------- notifications
def notify(settings, title, message):
    print(f"[ALARM] {title}: {message}")
    if settings.get("mac_notification") and platform.system() == "Darwin":
        safe = message.replace('"', "'")
        try:
            subprocess.Popen(["osascript", "-e",
                              f'display notification "{safe}" with title "Museum Panel" subtitle "{title}" sound name "Glass"'])
        except OSError:
            pass
    if settings.get("email_enabled") and settings.get("email_recipient") and settings.get("email_user"):
        threading.Thread(target=_send_email, args=(dict(settings), title, message), daemon=True).start()


def _send_email(settings, title, message):
    try:
        e = EmailMessage()
        e["Subject"] = f"Museum alarm: {title}"
        e["From"] = settings["email_user"]
        e["To"] = settings["email_recipient"]
        e.set_content(f"{message}\n\nTime: {time.strftime('%d.%m.%Y %H:%M:%S')}")
        with smtplib.SMTP(settings["email_smtp"], int(settings["email_port"]), timeout=15) as s:
            s.starttls()
            s.login(settings["email_user"], settings["email_password"])
            s.send_message(e)
        print("[EMAIL] sent")
    except Exception as error:  # noqa: BLE001
        print(f"[EMAIL] could not send: {error}")


# ---------------------------------------------------------------- hub (logic)
class Hub:
    def __init__(self):
        self.lock = threading.RLock()
        self.settings = load_settings()
        self.db = Database(DATABASE)
        self.db.close_open_alarms()       # alarms left open by a previous run
        self.esp = None
        self.udp_last = 0.0                    # last time data arrived over Wi-Fi
        self.status = {}
        self.connection = {"status": "none", "port": None, "message": "Starting"}
        self.last_data_time = 0.0
        self.last_log = 0.0
        self.live = deque(maxlen=600)        # last 10 minutes (one per second)
        self.console = deque(maxlen=80)
        self.active = {}                       # key -> {id, level, message, ...}
        self.pending = {}                    # key -> time first seen out of range
        self.dose_day = time.strftime("%Y-%m-%d")
        self.dose = 0.0                        # today's lux*hours
        self.last_dose_time = None
        self.visit_count = 0
        self._prev_visitor = 0

    # ---- ESP32 side
    def udp_active(self):
        return time.time() - self.udp_last < 5

    def set_connection(self, status, port, message):
        with self.lock:
            if self.udp_active() and not str(port).startswith("Wi-Fi"):
                return   # USB side has nothing, but Wi-Fi is working
            self.connection = {"status": status, "port": port, "message": message}

    def console_add(self, line):
        with self.lock:
            self.console.append(time.strftime("%H:%M:%S ") + line[:200])

    def esp_setting_commands(self):
        a = self.settings
        return [f"SET DIM {int(a['dim_brightness'])}", f"SET FULL {int(a['full_brightness'])}",
                f"SET HOLD {int(a['hold_s'])}", f"SET LIMIT {int(a['light_limit_pct'])}", f"SET FILTER {int(a['pir_filter_ms'])}"]

    def on_data(self, d, source=None):
        now = time.time()
        with self.lock:
            d = dict(d)
            d["lux"] = ldr_to_lux(d.get("ldr_raw"), float(self.settings["lux_calibration"]))
            d["ts"] = int(now)
            # daily light dose (lux * hours)
            day = time.strftime("%Y-%m-%d")
            if day != self.dose_day:
                self.dose_day, self.dose, self.visit_count = day, 0.0, 0
            if self.last_dose_time and d["lux"] is not None:
                self.dose += d["lux"] * min(now - self.last_dose_time, 5) / 3600
            self.last_dose_time = now
            if d.get("visitor") and not self._prev_visitor:
                self.visit_count += 1
            self._prev_visitor = d.get("visitor", 0)
            d["dose"] = round(self.dose, 2)
            d["visit_count"] = self.visit_count
            self.status = d
            self.last_data_time = now
            source = source or getattr(self.esp, "port", None)
            if self.connection["status"] != "connected" or self.connection["port"] != source:
                self.connection = {"status": "connected", "port": source, "message": "Receiving data"}
            self.live.append({"z": d["ts"], "temperature": d.get("temperature"), "humidity": d.get("humidity"),
                               "lux": d["lux"], "lamp": d.get("lamp"), "visitor": d.get("visitor")})
            self._evaluate_alarms(d)
            if now - self.last_log >= float(self.settings["log_interval_s"]):
                self.last_log = now
                self.db.add_reading(d["ts"], d)

    # ---- alarms
    def _conditions(self, d):
        """List of (key, out of range?, level, message, value)."""
        a = self.settings
        k = []
        t, h, lux = d.get("temperature"), d.get("humidity"), d.get("lux")
        dht_error = bool(d.get("dht_error")) or t is None
        k.append(("dht", dht_error, "critical", "Temperature/humidity sensor (DHT22) not responding. Check its wiring.", None))
        if t is not None and not dht_error:
            if t > a["temp_max"]:
                sev = "critical" if t > a["temp_max"] + a["critical_margin_temp"] else "warning"
                k.append(("temperature", True, sev, f"Temperature high: {t:.1f} °C (upper limit {a['temp_max']} °C)", t))
            elif t < a["temp_min"]:
                sev = "critical" if t < a["temp_min"] - a["critical_margin_temp"] else "warning"
                k.append(("temperature", True, sev, f"Temperature low: {t:.1f} °C (lower limit {a['temp_min']} °C)", t))
            else:
                k.append(("temperature", False, "", "", t))
        if h is not None and not dht_error:
            if h > a["humidity_max"]:
                sev = "critical" if h > a["humidity_max"] + a["critical_margin_humidity"] else "warning"
                k.append(("humidity", True, sev, f"Humidity high: {h:.1f}% (upper limit {a['humidity_max']:g}%)", h))
            elif h < a["humidity_min"]:
                sev = "critical" if h < a["humidity_min"] - a["critical_margin_humidity"] else "warning"
                k.append(("humidity", True, sev, f"Humidity low: {h:.1f}% (lower limit {a['humidity_min']:g}%)", h))
            else:
                k.append(("humidity", False, "", "", h))
        if lux is not None:
            k.append(("lux", lux > a["lux_max"], "warning",
                      f"Too much light on the artwork: ~{lux:.0f} lux (limit {a['lux_max']:g} lux)", lux))
        k.append(("dose", self.dose > a["daily_dose_max"], "warning",
                  f"Today's light dose limit exceeded: {self.dose:.0f} lux·hours (limit {a['daily_dose_max']:g})", self.dose))
        return k

    def _evaluate_alarms(self, d):
        now = time.time()
        delay = float(self.settings["alarm_delay_s"])
        for key, outside, level, message, value in self._conditions(d):
            self._handle_condition(key, outside, level, message, value, now, delay)

    def _handle_condition(self, key, outside, level, message, value, now, delay):
        if outside:
            first = self.pending.setdefault(key, now)
            if key in self.active:
                a = self.active[key]
                if a["level"] != level or abs((a.get("value") or 0) - (value or 0)) > 0.05:
                    escalated = a["level"] == "warning" and level == "critical"
                    a.update(level=level, message=message, value=value)
                    self.db.alarm_update(a["id"], level, message, value)
                    if escalated:
                        notify(self.settings, "CRITICAL", message)
            elif now - first >= delay:
                alarm_id = self.db.alarm_open(key, level, message, value)
                self.active[key] = {"id": alarm_id, "key": key, "level": level, "message": message,
                                       "value": value, "started": int(now)}
                notify(self.settings, "CRITICAL" if level == "critical" else "Warning", message)
        else:
            self.pending.pop(key, None)
            if key in self.active:
                a = self.active.pop(key)
                self.db.alarm_close(a["id"])
                print(f"[RESOLVED] {a['message']}")

    def watchdog(self):
        """Raises a connection alarm when no data arrives and purges old records."""
        last_purge = 0
        while True:
            time.sleep(2)
            now = time.time()
            with self.lock:
                stale = self.last_data_time == 0 or now - self.last_data_time > 10
                if stale and self.connection["status"] == "connected":
                    self.connection = {"status": "none", "port": self.connection["port"], "message": "No data for 10 seconds"}
                self._handle_condition("connection", stale, "critical",
                                 "No data from the ESP32. Check the USB cable and power.", None, now, 15)
            if now - last_purge > 3600:
                last_purge = now
                self.db.purge(int(self.settings["retention_days"]))

    # ---- panel requests
    def snapshot(self):
        with self.lock:
            age = time.time() - self.last_data_time if self.last_data_time else None
            masked = dict(self.settings)
            masked["email_password"] = "••••••" if self.settings.get("email_password") else ""
            return {"status": self.status, "data_age": age, "connection": self.connection,
                    "active_alarms": sorted(self.active.values(), key=lambda a: a["started"], reverse=True),
                    "live": list(self.live)[-300:], "settings": masked,
                    "unread": sum(1 for a in self.db.alarms(100) if not a["acknowledged"]),
                    "server_time": int(time.time())}

    def lamp(self, value=None):
        if self.esp is None:
            return False
        self.esp.send("AUTO" if value is None else f"LAMP {max(0, min(100, int(value)))}")
        return True

    def update_settings(self, new):
        esp_changed = False
        with self.lock:
            for k, v in new.items():
                if k not in DEFAULTS:
                    continue
                if k == "email_password" and v == "••••••":
                    continue
                typ = SETTING_TYPES[k]
                try:
                    if typ is bool:
                        v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                    elif typ is int:
                        v = int(float(v))
                    elif typ is float:
                        v = float(v)
                    else:
                        v = str(v)
                except (TypeError, ValueError):
                    raise ValueError(f"Invalid value for '{k}': {v}")
                if self.settings.get(k) != v and k in ("dim_brightness", "full_brightness", "hold_s", "light_limit_pct", "pir_filter_ms"):
                    esp_changed = True
                self.settings[k] = v
            if self.settings["temp_min"] >= self.settings["temp_max"] or self.settings["humidity_min"] >= self.settings["humidity_max"]:
                self.settings = load_settings()
                raise ValueError("The lower limit must be smaller than the upper limit.")
            save_settings(self.settings)
        if esp_changed and self.esp is not None:
            for k in self.esp_setting_commands():
                self.esp.send(k)
        return True


# ---------------------------------------------------------------- web server
hub = None


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, typ, code=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code=200):
        self._send(json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8", code)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        hours = float(q.get("hours", ["24"])[0])
        start = int(time.time() - hours * 3600)
        if u.path in ("/", "/index.html"):
            self._send(PAGE_FILE.read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/status":
            self._json(hub.snapshot())
        elif u.path == "/api/history":
            self._json({"points": hub.db.history(start), "summary": hub.db.summary(start)})
        elif u.path == "/api/alarms":
            self._json({"alarms": hub.db.alarms(int(q.get("limit", ["200"])[0]))})
        elif u.path == "/api/console":
            with hub.lock:
                self._json({"lines": list(hub.console)})
        elif u.path == "/api/export.csv":
            fname = f"museum_readings_{time.strftime('%Y%m%d_%H%M')}.csv"
            self._send("\ufeff" + hub.db.csv(start), "text/csv; charset=utf-8",
                         extra={"Content-Disposition": f'attachment; filename="{fname}"'})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"error": "invalid request"}, 400)
        try:
            if self.path == "/api/lamp":
                ok = hub.lamp(None if data.get("auto") else data.get("value"))
                return self._json({"ok": ok}, 200 if ok else 503)
            if self.path == "/api/settings":
                hub.update_settings(data)
                return self._json({"ok": True})
            if self.path == "/api/alarm_ack":
                hub.db.alarm_ack(data.get("id"))
                return self._json({"ok": True})
        except (ValueError, TypeError) as e:
            return self._json({"error": str(e)}, 400)
        self._json({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


def local_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def main():
    global hub
    p = argparse.ArgumentParser(description="Smart Museum admin panel")
    p.add_argument("--port", help="ESP32 serial port (e.g. /dev/cu.usbserial-0001). Found automatically if omitted.")
    p.add_argument("--web", type=int, default=8000, help="panel web port (default 8000)")
    p.add_argument("--usb-only", action="store_true", help="do not listen for the ESP32 over Wi-Fi")
    p.add_argument("--demo", action="store_true", help="run with fake data, without an ESP32")
    p.add_argument("--list-ports", action="store_true", help="list the serial ports found and exit")
    opts = p.parse_args()

    if opts.list_ports:
        print("\n".join(find_ports()) or "No ports found.")
        return

    global DATABASE
    if opts.demo:
        DATABASE = BASE_DIR / "readings_demo.db"   # keep fake data out of the real records
    hub = Hub()
    if opts.demo:
        hub.esp = DemoEsp32(hub)
    else:
        udp = None
        if not opts.usb_only:
            try:
                udp = UdpLink(hub)
            except OSError as e:
                print(f"[WIFI] UDP port {UDP_DATA_PORT} could not be opened ({e}); continuing with USB only")
        hub.esp = Bridge(hub, SerialLink(hub, opts.port), udp)
    hub.esp.start()
    threading.Thread(target=hub.watchdog, daemon=True).start()

    print("=" * 56)
    print(" Smart Museum Admin Panel" + ("  (DEMO - fake data)" if opts.demo else ""))
    print(f" On this computer:  http://localhost:{opts.web}")
    ip = local_ip()
    if ip:
        print(f" From a phone on the same Wi-Fi:  http://{ip}:{opts.web}")
    print(" To stop: Ctrl + C")
    print("=" * 56)
    try:
        ThreadingHTTPServer(("0.0.0.0", opts.web), Handler).serve_forever()
    except OSError as e:
        print(f"Could not start the web server ({e}). Try another port:  python3 panel.py --web 8080")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
