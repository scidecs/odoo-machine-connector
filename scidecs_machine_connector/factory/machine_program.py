# -*- coding: utf-8 -*-
"""Scidecs Machine Connector, factory program.

Runs on a PC that can reach the machines. It reads them and sends the readings to Odoo. It never writes to a machine,
opens no port, and keeps readings on disk while Odoo can't be reached.

    python machine_program.py              run
    python machine_program.py setup        enter the Odoo address and access key again
    python machine_program.py check        read every connection once and print the values
    python machine_program.py password 4   save the password of connection 4 on this PC (OPC UA, MQTT)
"""
import argparse
import getpass
import ipaddress
import json
import logging
import logging.handlers
import pathlib
import platform
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

import drivers

VERSION = "2.0.0"
HERE = pathlib.Path(__file__).resolve().parent
BATCH = 2000            # readings in one message
REPEAT = 60             # an unchanged value is sent again after this many seconds
QUIET = 10              # a sign of life when there is nothing to send
KEEP = 1_000_000        # readings kept on disk while Odoo is away; the oldest go first
log = logging.getLogger("machine")


class OdooError(Exception):
    """Odoo can't be reached or refused the message."""


class Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise OdooError("Odoo answers from another address: %s. Run setup and enter that one." % newurl.split("?")[0])


def check_url(url):
    """The key must not travel unprotected over the internet."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme != "http" or not parts.hostname:
        raise OdooError("The Odoo address must start with https://")
    host = parts.hostname
    try:
        local = ipaddress.ip_address(host).is_private
    except ValueError:
        local = host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal", ".localhost"))
    if not local:
        raise OdooError("Use https:// for an Odoo on the internet. Plain http:// is only for your own network.")


class Odoo:
    def __init__(self, settings):
        self.url, self.key = settings["url"].rstrip("/"), settings["key"]
        self.database = settings.get("database")
        check_url(self.url)
        self.opener = urllib.request.build_opener(Refuse, urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def call(self, name, body):
        headers = {"Content-Type": "application/json", "X-Machine-Key": self.key, "User-Agent": "ScidecsMachine/" + VERSION}
        if self.database:
            headers["X-Odoo-Database"] = self.database
        request = urllib.request.Request("%s/scidecs_machine/v1/%s" % (self.url, name), json.dumps(body).encode(), headers)
        try:
            with self.opener.open(request, timeout=60) as answer:
                return json.loads(answer.read())
        except urllib.error.HTTPError as error:
            reason = {401: "Odoo doesn't know this access key. Make a new one in Odoo and run setup.",
                      404: "The app wasn't found at this address. Check the address, and with several databases the database name.",
                      413: "The message was too large."}.get(error.code, "Odoo answered with error %d." % error.code)
            raise OdooError(reason) from error
        except (OSError, ValueError) as error:
            raise OdooError("Odoo can't be reached: %s" % (getattr(error, "reason", None) or error)) from error


class Store:
    """Readings that wait for Odoo, and the last settings, in one small file."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS queue (id INTEGER PRIMARY KEY AUTOINCREMENT, signal INTEGER, time REAL, value REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS memo (name TEXT PRIMARY KEY, value TEXT)")
        self.db.commit()
        if not self.get("uid"):
            self.set("uid", uuid.uuid4().hex)

    def get(self, name, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM memo WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, name, value):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO memo VALUES (?, ?)", (name, json.dumps(value)))

    def add(self, rows):
        """rows: (signal id, time, number or None when the value couldn't be read)"""
        if not rows:
            return
        with self.lock, self.db:
            self.db.executemany("INSERT INTO queue (signal, time, value) VALUES (?, ?, ?)", rows)
            last = self.db.execute("SELECT MAX(id) FROM queue").fetchone()[0]
            self.db.execute("DELETE FROM queue WHERE id <= ?", (last - KEEP,))

    def first(self, count):
        with self.lock:
            return self.db.execute("SELECT id, signal, time, value FROM queue ORDER BY id LIMIT ?", (count,)).fetchall()

    def waiting(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM queue").fetchone()[0]

    def sent(self, upto):
        with self.lock, self.db:
            self.db.execute("DELETE FROM queue WHERE id <= ?", (upto,))


class Reader(threading.Thread):
    """Reads one connection again and again. A slow or dead device never holds up the others."""

    def __init__(self, connection, store, folder):
        super().__init__(daemon=True, name="connection-%s" % connection["id"])
        self.connection, self.store, self.folder = connection, store, folder
        self.halt = threading.Event()
        self.sent = {}       # signal id: (value, time) last put in the queue
        self.error, self.errors, self.tried = "", {}, False

    def keep(self, now, values):
        rows = []
        for signal in self.connection["signals"]:
            number = values.get(signal["id"])
            if isinstance(number, Exception):
                self.errors[signal["id"]] = str(number)[:300]
                number = None
            else:
                self.errors.pop(signal["id"], None)
            before = self.sent.get(signal["id"])
            changed = before is None or (number is None) != (before[0] is None) or (
                number is not None and number != before[0] and abs(number - before[0]) >= float(signal.get("deadband") or 0))
            if changed or (number is not None and now - before[1] >= REPEAT):
                self.sent[signal["id"]] = (number, now)
                rows.append((signal["id"], round(now, 3), number))
        self.store.add(rows)

    def once(self, driver):
        now = time.time()
        try:
            values = driver.read(self.connection["signals"])
            self.error = ""
        except drivers.DriverError as error:
            values, self.error = {s["id"]: None for s in self.connection["signals"]}, str(error)[:300]
        except Exception as error:  # a fault in one driver must not stop the program
            log.exception("Connection %s", self.connection["name"])
            values, self.error = {s["id"]: None for s in self.connection["signals"]}, "Unexpected error: %s" % str(error)[:250]
        self.tried = True
        self.keep(now, values)

    def run(self):
        driver, wait, shown = None, 0, None
        while not self.halt.wait(wait):
            begin = time.monotonic()
            try:
                driver = driver or drivers.make(self.connection, self.folder)
                self.once(driver)
            except drivers.DriverError as error:
                self.error, self.tried = str(error)[:300], True
                self.keep(time.time(), {s["id"]: None for s in self.connection["signals"]})
            if self.error != shown:
                (log.warning if self.error else log.info)("%s: %s", self.connection["name"], self.error or "connected")
                shown = self.error
            pause = max(float(self.connection.get("poll") or 5), 0.5)
            wait = max((max(pause, 10) if self.error else pause) - (time.monotonic() - begin), 0.05)
        if driver:
            driver.close()


class Program:
    def __init__(self, folder):
        self.folder = pathlib.Path(folder)
        self.settings = json.loads((self.folder / "config.json").read_text(encoding="utf-8"))
        self.odoo, self.store = Odoo(self.settings), Store(self.folder / "readings.db")
        self.config, self.readers = self.store.get("config") or {}, {}
        self.halt = threading.Event()

    # ------------------------------------------------------------------ settings from Odoo
    def load(self):
        self.config = self.odoo.call("config", {"version": VERSION})
        self.store.set("config", self.config)

    def apply(self):
        """Start, restart or stop readers so that they match the settings."""
        wanted = {c["id"]: c for c in self.config.get("connections", [])}
        for number, reader in list(self.readers.items()):
            if wanted.get(number) != reader.connection:
                reader.halt.set()
                del self.readers[number]
                reader.join(8)
        for number, connection in wanted.items():
            if number not in self.readers and connection["signals"]:
                self.readers[number] = Reader(connection, self.store, self.folder)
                self.readers[number].start()

    def mark_gap(self):
        """If the program was off, say so, or Odoo would think the machines kept their last state."""
        alive = self.store.get("alive")
        if alive and time.time() - alive > 60:
            signals = [s["id"] for c in self.config.get("connections", []) for s in c["signals"]]
            self.store.add([(s, alive, None) for s in signals])

    # ------------------------------------------------------------------ sending
    def push(self):
        rows = self.store.first(BATCH)
        body = {
            "version": VERSION, "computer": platform.node()[:60], "sent_at": time.time(), "queue": self.store.get("uid"),
            "waiting": self.store.waiting(), "readings": [list(r) for r in rows],
            "connections": [{"id": n, "error": r.error, "signals": dict(r.errors)} for n, r in list(self.readers.items()) if r.tried],
        }
        answer = self.odoo.call("push", body)
        if not answer.get("ok"):
            raise OdooError(str(answer.get("error") or "Odoo refused the readings."))
        if rows:
            self.store.sent(rows[-1][0])
        return answer, len(rows) == BATCH

    def find(self, numbers):
        for number in numbers:
            connection = next((c for c in self.config.get("connections", []) if c["id"] == number), None)
            result, error, driver = [], "", None
            try:
                if not connection:
                    continue
                driver = drivers.make(connection, self.folder)
                driver.open()
                result = driver.find()
            except drivers.DriverError as problem:
                error = str(problem)
            except Exception as problem:
                log.exception("Signal list of connection %s", number)
                error = "Unexpected error: %s" % problem
            finally:
                if driver:
                    driver.close()
            self.odoo.call("found", {"connection": number, "signals": result, "error": error[:300]})
            log.info("Signal list of %s: %d signals %s", connection["name"], len(result), error)

    def step(self):
        """One round with Odoo. Returns True if more readings are waiting."""
        answer, more = self.push()
        if answer.get("config") != self.config.get("hash"):
            self.load()
            self.apply()
            log.info("Settings received: %d connections", len(self.config.get("connections", [])))
        if answer.get("find"):
            self.find(answer["find"])
        return more

    def run(self):
        log.info("Scidecs Machine Connector %s, sending to %s", VERSION, self.odoo.url)
        self.mark_gap()
        self.apply()  # the last known settings, so reading starts even without internet
        wait, last, failed = 0, 0, 0
        while not self.halt.wait(wait):
            self.store.set("alive", time.time())
            wait = max(float(self.config.get("send") or 5), 1)
            if not self.store.waiting() and time.time() - last < QUIET and not failed:
                continue
            try:
                if self.step():
                    wait = 0
                last = time.time()
                if failed:
                    log.info("Odoo can be reached again")
                failed = 0
            except OdooError as error:
                failed += 1
                wait = min(5 * failed, 60)
                if failed in (1, 10) or failed % 60 == 0:
                    log.warning("%s Readings are kept on this PC (%d waiting).", error, self.store.waiting())
            except Exception:
                failed += 1
                wait = 60
                log.exception("Unexpected error")

    def stop(self):
        self.halt.set()
        for reader in self.readers.values():
            reader.halt.set()


def one_at_a_time(folder):
    """Two programs in one folder would fight over the serial port. The lock ends with the program."""
    handle = open(folder / "running.lock", "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("The program is already running from this folder.")
    return handle


def setup(folder):
    path = folder / "config.json"
    old = {}
    for known in (path, folder / "odoo_address.json"):  # the second comes with the download and never replaces the first
        try:
            old = old or json.loads(known.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    ask = lambda text, value: input("%s%s: " % (text, " [%s]" % value if value else "")).strip() or value or ""
    new = {"url": ask("Odoo address", old.get("url")).rstrip("/"), "database": ask("Database (empty if there is only one)", old.get("database")),
           "key": getpass.getpass("Access key from Odoo (not shown while you paste): ").strip() or old.get("key", "")}
    try:
        answer = Odoo(new).call("config", {"version": VERSION})
    except OdooError as error:
        sys.exit("Not saved. %s" % error)
    drivers.private_file(path, json.dumps(new, indent=2).encode())
    print("Connected to Odoo as %s, with %d connections." % (answer.get("name"), len(answer.get("connections", []))))


def check(program):
    program.load()
    connections = program.config.get("connections", [])
    if not connections:
        print("Connected to Odoo. There are no connections yet: add them in Odoo.")
    for connection in connections:
        print("\n%s (connection %s)" % (connection["name"], connection["id"]))
        driver = None
        try:
            driver = drivers.make(connection, program.folder)
            driver.open()
            values = driver.read(connection["signals"])
            for signal in connection["signals"]:
                print("  %-30s %-28s %s" % (signal["name"][:30], signal["address"][:28], values.get(signal["id"])))
        except drivers.DriverError as error:
            print("  " + str(error))
        finally:
            if driver:
                driver.close()


def main():
    parser = argparse.ArgumentParser(description="Scidecs Machine Connector, factory program")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "setup", "check", "password"])
    parser.add_argument("connection", nargs="?")
    parser.add_argument("--folder", default=str(HERE), help="where settings and waiting readings are kept")
    args = parser.parse_args()
    folder = pathlib.Path(args.folder)
    file = logging.handlers.RotatingFileHandler(folder / "machine_program.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[file, logging.StreamHandler()])
    logging.getLogger("asyncua").setLevel(logging.CRITICAL)
    if args.command == "password":
        if not (args.connection or "").isdigit():
            sys.exit("Add the connection number, as shown in Odoo: python machine_program.py password 4")
        path = folder / "passwords.json"
        saved = json.loads(path.read_text()) if path.exists() else {}
        saved[args.connection] = getpass.getpass("Password (not shown while you type): ")
        drivers.private_file(path, json.dumps(saved).encode())
        print("Saved. Restart the program to use it.")
        return
    try:
        key = json.loads((folder / "config.json").read_text(encoding="utf-8")).get("key")
    except (OSError, ValueError):
        key = None
    if args.command == "setup" or not key:
        if not sys.stdin or not sys.stdin.isatty():
            sys.exit("There is no access key yet. Run: python machine_program.py setup")
        setup(folder)
        if args.command == "setup":
            return
    try:
        program = Program(folder)
        if args.command == "check":
            check(program)
            return
        _lock = one_at_a_time(folder)
        try:
            program.run()
        except KeyboardInterrupt:
            program.stop()
    except OdooError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
