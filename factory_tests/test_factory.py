# -*- coding: utf-8 -*-
"""Tests of the factory program against independent servers: pymodbus, asyncua and a small stand-in for Odoo.

    pip install asyncua pymodbus pyserial && python -m unittest discover -s factory_tests -v
"""
import asyncio
import http.server
import json
import logging
import pathlib
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scidecs_machine_connector" / "factory"))
import addressing  # noqa: E402
import drivers  # noqa: E402
import machine_program as mp  # noqa: E402
import simulator  # noqa: E402

logging.disable(logging.CRITICAL)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(check, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


class Background:
    """Runs an async server in its own thread."""

    def __init__(self, start, stop):
        self.loop, self.stop_it = asyncio.new_event_loop(), stop
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.server = self.run(start())

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(20)

    def stop(self):
        self.run(self.stop_it(self.server))
        self.loop.call_soon_threadsafe(self.loop.stop)


class TestAddressing(unittest.TestCase):
    def test_addresses(self):
        for text, want in {"40001": ("holding", 0, None), "400001": ("holding", 0, None), "30010": ("input", 9, None),
                           "10001": ("discrete", 0, None), "00001": ("coil", 0, None), "465536": ("holding", 65535, None),
                           "holding:0": ("holding", 0, None), " Input:12 ": ("input", 12, None), "40001.3": ("holding", 0, 3)}.items():
            self.assertEqual(addressing.parse(text), want, text)
        for text in ("", None, "0", "40000", "50001", "465537", "holding:70000", "abc:1", "00001.2", "40001.16", "holding", "-1", "4 0 0"):
            with self.assertRaises(ValueError, msg=repr(text)):
                addressing.parse(text)

    def test_numbers(self):
        words = list(struct.unpack(">2H", struct.pack(">f", 21.5)))
        self.assertEqual(addressing.decode(words, "float32"), 21.5)
        self.assertEqual(addressing.decode(words[::-1], "float32", low_word_first=True), 21.5)
        swapped = [((w & 255) << 8) | (w >> 8) for w in words]
        self.assertEqual(addressing.decode(swapped, "float32", swap_bytes=True), 21.5)
        self.assertEqual(addressing.decode([0xFFFF], "int16"), -1)
        self.assertEqual(addressing.decode([0b1000], "uint16", bit=3), 1)
        self.assertEqual(addressing.decode([0b1000], "uint16", bit=2), 0)


class TestSimulator(unittest.TestCase):
    def test_counters_only_grow(self):
        for name in ("good", "reject", "hours", "energy"):
            values = [simulator.value("1." + name, simulator.START + i * 97) for i in range(3000)]
            self.assertEqual(values, sorted(values), name)
        self.assertIsNone(simulator.value("1.unknown", time.time()))
        self.assertIsNone(simulator.value(None, time.time()))


class TestModbusTcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pymodbus.server import ModbusTcpServer
        from pymodbus.simulator import DataType, SimData, SimDevice
        cls.port = free_port()
        number = struct.unpack(">2H", struct.pack(">f", 72.25))
        big = struct.unpack(">2H", struct.pack(">I", 1234567))
        coils = [SimData(0, values=[True, False, True, True], datatype=DataType.BITS)]
        discrete = [SimData(0, values=[False, True], datatype=DataType.BITS)]
        holding = [SimData(0, values=[5, 65535, *number, *big, 9], datatype=DataType.REGISTERS), SimData(20, values=[77], datatype=DataType.REGISTERS)]
        inputs = [SimData(0, values=[11, 12], datatype=DataType.REGISTERS)]
        device = SimDevice(1, simdata=(coils, discrete, holding, inputs))

        async def start():
            server = ModbusTcpServer(device, address=("127.0.0.1", cls.port))
            await server.serve_forever(background=True)
            return server
        cls.server = Background(start, lambda s: s.shutdown())

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def driver(self, **more):
        d = drivers.make(dict({"id": 1, "protocol": "modbus_tcp", "host": "127.0.0.1", "port": self.port, "unit": 1, "timeout": 2}, **more), ".")
        self.addCleanup(d.close)
        return d

    def test_every_area_and_type(self):
        rows = [("40001", "uint16", 5), ("40002", "int16", -1), ("40003", "float32", 72.25), ("40005", "uint32", 1234567),
                ("40007", "uint16", 9), ("40021", "uint16", 77), ("40001.0", "bool", 1), ("40001.1", "bool", 0), ("40001.2", "bool", 1),
                ("30002", "uint16", 12), ("00001", "bool", 1), ("00002", "bool", 0), ("00004", "bool", 1), ("10002", "bool", 1)]
        signals = [{"id": i, "address": a, "type": t} for i, (a, t, _v) in enumerate(rows)]
        values = self.driver().read(signals)
        for i, (address, _type, want) in enumerate(rows):
            self.assertEqual(values[i], want, address)

    def test_one_wrong_address_does_not_hide_the_others(self):
        values = self.driver().read([{"id": 1, "address": "40007", "type": "uint16"}, {"id": 2, "address": "40008", "type": "uint16"},
                                     {"id": 3, "address": "40500", "type": "uint16"}, {"id": 4, "address": "nonsense", "type": "uint16"}])
        self.assertEqual(values[1], 9)
        for i in (2, 3, 4):
            self.assertIsInstance(values[i], drivers.DriverError)

    def test_no_device(self):
        with self.assertRaises(drivers.DriverError):
            self.driver(port=free_port()).read([{"id": 1, "address": "40001", "type": "uint16"}])

    def test_reader_cannot_write(self):
        self.assertEqual(sorted(addressing.AREAS.values()), [1, 2, 3, 4], "only the four Modbus read functions")
        text = (ROOT / "scidecs_machine_connector/factory/drivers.py").read_text()
        for word in ("write_value", "write_attribute", "set_value", "call_method", "WriteValue"):
            self.assertNotIn(word, text)


class TestModbusOddities(unittest.TestCase):
    """A device that answers slowly, late or with rubbish."""

    def serve(self, answer):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def work():
            while True:
                try:
                    client, _ = server.accept()
                except OSError:
                    return
                with client:
                    while True:
                        try:
                            data = client.recv(260)
                            if not data:
                                break
                            client.sendall(answer(data))
                        except OSError:
                            break
        threading.Thread(target=work, daemon=True).start()
        d = drivers.make({"id": 1, "protocol": "modbus_tcp", "host": "127.0.0.1", "port": server.getsockname()[1], "unit": 1, "timeout": 0.5}, ".")
        self.addCleanup(d.close)
        return d

    one = [{"id": 1, "address": "40001", "type": "uint16"}]

    def test_rubbish(self):
        for reply in (b"HTTP/1.1 400 Bad Request\r\n\r\n", b"", b"\x00" * 7):
            with self.assertRaises(drivers.DriverError):
                self.serve(lambda _d, r=reply: r).read(self.one)

    def test_late_answer_is_not_taken_for_the_next_one(self):
        def answer(data):
            number = struct.unpack(">H", data[:2])[0]
            old = struct.pack(">HHHBBBH", number - 1, 0, 5, 1, 3, 2, 999)
            return old + struct.pack(">HHHBBBH", number, 0, 5, 1, 3, 2, 42)
        self.assertEqual(self.serve(answer).read(self.one), {1: 42})


class TestModbusRtu(unittest.TestCase):
    def test_crc_and_values(self):
        self.assertEqual(drivers.crc16(bytes.fromhex("010300000001")), bytes.fromhex("840A"))  # example from the Modbus guide
        d = drivers.make({"id": 1, "protocol": "modbus_rtu", "unit": 7, "timeout": 1}, ".")

        class Port:
            baudrate, asked, reply = 9600, b"", b""

            def reset_input_buffer(self):
                pass

            def write(self, data):
                Port.asked = data
                body = bytes([data[0], 3, 2, 0, 88]) if data[0] == 7 else b""
                Port.reply = body + drivers.crc16(body) if body else b""

            def read(self, count):
                part, Port.reply = Port.reply[:count], Port.reply[count:]
                return part

            def close(self):
                pass
        d.port = Port()
        values = d.read([{"id": 1, "address": "40001", "type": "uint16"}, {"id": 2, "address": "40001", "type": "uint16", "unit": 9}])
        self.assertEqual(values[1], 88)
        self.assertIsInstance(values[2], drivers.DriverError, "a silent meter must not stop the others on the line")

    @unittest.skipIf(sys.platform == "win32", "needs a pseudo terminal")
    def test_real_serial_port_against_pymodbus(self):
        import os
        import tty
        from pymodbus.server import ModbusSerialServer
        from pymodbus.simulator import DataType, SimData, SimDevice
        ends = [os.openpty(), os.openpty()]  # two serial ports joined by a cable
        for pair in ends:
            tty.setraw(pair[0]), tty.setraw(pair[1])

        def cable(source, target):
            while True:
                try:
                    os.write(target, os.read(source, 256))
                except OSError:
                    return
        for a, b in ((ends[0][0], ends[1][0]), (ends[1][0], ends[0][0])):
            threading.Thread(target=cable, args=(a, b), daemon=True).start()
        words = list(struct.unpack(">2H", struct.pack(">f", 50.5)))
        device = SimDevice(3, simdata=[SimData(0, values=words, datatype=DataType.REGISTERS)])

        async def start():
            server = ModbusSerialServer(device, port=os.ttyname(ends[0][1]), baudrate=9600)
            await server.serve_forever(background=True)
            return server
        server = Background(start, lambda s: s.shutdown())
        self.addCleanup(server.stop)
        d = drivers.make({"id": 1, "protocol": "modbus_rtu", "serial_port": os.ttyname(ends[1][1]), "baudrate": 9600, "unit": 3, "timeout": 2}, ".")
        self.addCleanup(d.close)
        self.assertEqual(d.read([{"id": 1, "address": "40001", "type": "float32"}]), {1: 50.5})


class TestOpcUa(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from asyncua import Server, ua
        try:
            from asyncua.crypto.permission_rules import User, UserRole
        except ImportError:  # asyncua 1
            from asyncua.server.users import User, UserRole
        cls.port, cls.folder = free_port(), pathlib.Path(tempfile.mkdtemp())
        cls.url = "opc.tcp://127.0.0.1:%d/line/" % cls.port

        class Users:
            def get_user(self, _session, username=None, password=None, certificate=None):
                return User(role=UserRole.User) if username is None or (username, password) == ("odoo", "right") else None

        async def start():
            from asyncua.crypto.cert_gen import setup_self_signed_certificate
            from cryptography.x509.oid import ExtendedKeyUsageOID
            key, cert = cls.folder / "server.pem", cls.folder / "server.der"
            await setup_self_signed_certificate(key, cert, "urn:test:server", "127.0.0.1", [ExtendedKeyUsageOID.SERVER_AUTH], {"commonName": "Test"})
            server = Server(user_manager=Users())
            await server.init()
            await server.set_application_uri("urn:test:server")
            server.set_endpoint(cls.url)
            server.set_security_policy([ua.SecurityPolicyType.NoSecurity, ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
            await server.load_certificate(str(cert))
            await server.load_private_key(str(key))
            n = await server.register_namespace("urn:line")
            line = await server.nodes.objects.add_object(n, "Line 1")

            async def add(name, value, kind):
                method = getattr(line, "add_variable_with_id", line.add_variable)  # its own method since asyncua 3
                await method(ua.NodeId("Line1." + name, n), ua.QualifiedName(name, n), ua.Variant(value, kind))
            await add("Temperature", 64.5, ua.VariantType.Double)
            await add("Running", True, ua.VariantType.Boolean)
            await add("Count", 1200, ua.VariantType.UInt32)
            await add("Recipe", "Mango", ua.VariantType.String)
            await server.start()
            return server
        cls.server = Background(start, lambda s: s.stop())

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def driver(self, folder=None, **more):
        d = drivers.make(dict({"id": 4, "protocol": "opcua", "endpoint": self.url, "timeout": 4}, **more), folder or tempfile.mkdtemp())
        self.addCleanup(d.close)
        return d

    signals = [{"id": 1, "address": "ns=2;s=Line1.Temperature"}, {"id": 2, "address": "ns=2;s=Line1.Running"}, {"id": 3, "address": "ns=2;s=Line1.Count"}]

    def test_values(self):
        values = self.driver().read(self.signals + [{"id": 4, "address": "ns=2;s=Missing"}, {"id": 5, "address": "ns=2;s=Line1.Recipe"}, {"id": 6, "address": "bad"}])
        self.assertEqual([values[1], values[2], values[3]], [64.5, 1.0, 1200.0])
        for i in (4, 5, 6):
            self.assertIsInstance(values[i], drivers.DriverError)

    def test_encrypted(self):
        folder = tempfile.mkdtemp()
        self.assertEqual(self.driver(folder, security="encrypt").read(self.signals)[1], 64.5)
        self.assertEqual(self.driver(folder, security="encrypt").read(self.signals)[1], 64.5, "same server again")
        known = pathlib.Path(folder) / "known_servers.json"
        known.write_text(json.dumps({"4": [self.url, "another certificate"]}))
        with self.assertRaisesRegex(drivers.DriverError, "another certificate"):
            self.driver(folder, security="encrypt").open()

    def test_password_stays_on_this_pc(self):
        folder = pathlib.Path(tempfile.mkdtemp())
        (folder / "passwords.json").write_text(json.dumps({"4": "right"}))
        self.assertEqual(self.driver(folder, username="odoo").read(self.signals)[1], 64.5)
        (folder / "passwords.json").write_text(json.dumps({"4": "wrong"}))
        with self.assertRaises(drivers.DriverError):
            self.driver(folder, username="odoo").open()

    def test_find_lists_numbers_only(self):
        found = {f["address"]: f for f in self.driver().find()}
        self.assertEqual(found["ns=2;s=Line1.Temperature"]["path"], "Line 1 / Temperature")
        self.assertEqual(found["ns=2;s=Line1.Running"]["type"], "On/off")
        self.assertNotIn("ns=2;s=Line1.Recipe", found)

    def test_no_server(self):
        with self.assertRaises(drivers.DriverError):
            self.driver(endpoint="opc.tcp://127.0.0.1:%d/" % free_port()).read(self.signals)


class FakeOdoo:
    def __init__(self, config, port=0):
        self.config, self.rows, self.bodies, self.found, self.status, self.want = config, {}, [], [], 200, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = self.path.rsplit("/", 1)[1]
                if self.headers["X-Machine-Key"] != "k" * 40:
                    return self.reply(401, {})
                if outer.status != 200:
                    return self.reply(outer.status, {})
                if name == "config":
                    return self.reply(200, outer.config)
                if name == "found":
                    outer.found.append(body)
                    outer.want = []
                    return self.reply(200, {"ok": True})
                outer.bodies.append(body)
                for number, signal, when, value in body["readings"]:
                    outer.rows[number] = (signal, when, value)
                self.reply(200, {"ok": True, "config": outer.config["hash"], "find": outer.want})

            def reply(self, code, data):
                data = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestProgram(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(tempfile.mkdtemp())
        self.config = {"hash": "a", "name": "Plant", "send": 1, "connections": [
            {"id": 1, "name": "Sim", "protocol": "simulator", "poll": 0.5, "signals": [
                {"id": 10, "name": "Hours", "address": "1.hours"}, {"id": 11, "name": "Bad", "address": "1.none"}]}]}
        self.odoo = FakeOdoo(self.config)
        self.addCleanup(lambda: self.odoo.close())

    def program(self):
        (self.folder / "config.json").write_text(json.dumps({"url": "http://127.0.0.1:%d" % self.odoo.port, "key": "k" * 40}))
        program = mp.Program(self.folder)
        threading.Thread(target=program.run, daemon=True).start()
        self.addCleanup(program.stop)
        return program

    def test_readings_errors_and_settings(self):
        program = self.program()
        self.assertTrue(until(lambda: any(r[0] == 10 for r in self.odoo.rows.values())))
        self.assertTrue(until(lambda: any(b["connections"] and "11" in b["connections"][0]["signals"] for b in self.odoo.bodies)))
        self.odoo.config = dict(self.config, hash="b", connections=[])
        self.assertTrue(until(lambda: not program.readers, 40))

    def test_nothing_is_lost_or_doubled_while_odoo_is_away(self):
        store = mp.Store(self.folder / "readings.db")
        store.add([(10, 1000.0 + i, float(i)) for i in range(4500)])
        self.odoo.status = 500
        program = self.program()
        time.sleep(1.5)
        self.assertEqual(self.odoo.rows, {})
        self.assertGreaterEqual(program.store.waiting(), 4500)
        self.odoo.status = 200
        self.assertTrue(until(lambda: len([r for r in self.odoo.rows.values() if r[1] < 9000]) == 4500, 40))
        numbers = [r[0] for b in self.odoo.bodies for r in b["readings"]]
        self.assertEqual(numbers, sorted(numbers), "sent in order")

    def test_time_the_program_was_off_is_reported(self):
        store = mp.Store(self.folder / "readings.db")
        store.set("config", self.config)
        store.set("alive", time.time() - 600)
        self.program()
        self.assertTrue(until(lambda: any(r[2] is None and r[1] < time.time() - 500 for r in self.odoo.rows.values())))

    def test_signal_list(self):
        self.odoo.want = [1]
        self.program()
        self.assertTrue(until(lambda: self.odoo.found))
        self.assertIn("no list", self.odoo.found[0]["error"])

    def test_key_never_travels_unprotected(self):
        for url in ("http://example.com", "ftp://x", "example.com", "http://8.8.8.8", "https://"):
            with self.assertRaises(mp.OdooError, msg=url):
                mp.check_url(url)
        for url in ("https://example.com", "http://localhost:8069", "http://192.168.1.5:8069", "http://odoo-server:8069"):
            mp.check_url(url)

    def test_wrong_key_is_explained(self):
        with self.assertRaisesRegex(mp.OdooError, "access key"):
            mp.Odoo({"url": "http://127.0.0.1:%d" % self.odoo.port, "key": "wrong"}).call("config", {})

    def test_own_driver(self):
        with self.assertRaises(drivers.DriverError):
            drivers.make({"id": 1, "protocol": "other", "driver": "../machine_program"}, self.folder)
        made = drivers.make({"id": 1, "protocol": "other", "driver": "example", "options": {}}, self.folder)
        self.assertTrue(callable(made.read))

    def test_deadband_and_repeat(self):
        store = mp.Store(self.folder / "other.db")
        reader = mp.Reader({"id": 1, "name": "x", "signals": [{"id": 1, "deadband": 0.5}]}, store, self.folder)
        for when, value in ((0, 10.0), (5, 10.2), (10, 10.6), (15, 10.6), (75, 10.6), (80, None), (85, None), (90, 10.6)):
            reader.keep(when, {1: value if value is not None else drivers.DriverError("x")})
        self.assertEqual([(r[2], r[3]) for r in store.first(99)], [(0, 10.0), (10, 10.6), (75, 10.6), (80, None), (90, 10.6)])


if __name__ == "__main__":
    unittest.main()
