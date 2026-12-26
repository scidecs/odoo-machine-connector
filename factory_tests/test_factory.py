# -*- coding: utf-8 -*-
"""Tests of the factory program against independent servers: pymodbus, asyncua, Snap7, the
Allen-Bradley simulators cpppo and ab_server (part of libplctag, named by AB_SERVER), the MQTT brokers amqtt and Mosquitto, and a small stand-in for Odoo.

    pip install asyncua pymodbus pyserial paho-mqtt amqtt "python-snap7==2.0.2" pylogix pycomm3 cpppo && python -m unittest discover -s factory_tests -v
"""
import asyncio
import faulthandler
import http.server
import json
import logging
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "scidecs_machine_connector" / "factory"))
import addressing  # noqa: E402
import drivers  # noqa: E402
import machine_program as mp  # noqa: E402
import simulator  # noqa: E402

logging.disable(logging.CRITICAL)
if os.environ.get("CI"):  # say where it hangs instead of waiting for the job's time limit
    faulthandler.dump_traceback_later(400, exit=True)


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

    def test_s7_addresses(self):
        for text, want in {"DB10.DBW4": (0x84, 10, 4, None, "W"), "db1.dbx0.3": (0x84, 1, 0, 3, "X"), "%DB2.DBD8": (0x84, 2, 8, None, "D"),
                           "M10.2": (0x83, 0, 10, 2, "X"), "MW 20": (0x83, 0, 20, None, "W"), "I0.0": (0x81, 0, 0, 0, "X"), "E0.7": (0x81, 0, 0, 7, "X"),
                           "AW64": (0x82, 0, 64, None, "W"), "QB1": (0x82, 0, 1, None, "B")}.items():
            self.assertEqual(addressing.parse_s7(text), want, text)
        for text in ("", None, "DB10", "DB10.DBX0", "DB10.DBX0.8", "DB10.DBW4.1", "DB0.DBW0", "M10", "40001", "DB1.DBW", "DB70000.DBW0", "X1.0", "MW99999"):
            with self.assertRaises(ValueError, msg=repr(text)):
                addressing.parse_s7(text)
        self.assertEqual(addressing.s7_code("W", "auto"), (2, "h"))
        self.assertEqual(addressing.s7_code("B", "float64"), (8, "d"))
        for letter, kind in (("D", "auto"), ("W", "float32"), ("D", "int16"), ("D", "float64")):
            with self.assertRaises(ValueError):
                addressing.s7_code(letter, kind)

    def test_allen_bradley_addresses(self):
        for text, same in (("Line1_Speed", 0), ("Counts[3]", 0), ("Grid[1, 2].Speed.3", "Grid[1,2].Speed.3"), ("Program:Main.Speed", 0), ("Local:1:I.Data.5", 0), ("_IO_EM_DI_00", 0)):
            self.assertEqual(addressing.parse_logix(text), same or text)
        for text in ("", "1abc", "a..b", "x[-1]", "x[", "Status.64", "a b/c", "x" * 41, "N7:0/1", "é"):
            with self.assertRaises(ValueError, msg=text):
                addressing.parse_logix(text)
        for text, same in (("n7:0", "N7:0"), ("B3/17", "B3:1/1"), ("B3:1/4", 0), ("T4:0/DN", "T4:0.DN"), ("C5:0.ACC", 0), ("I:1/3", 0), ("I1:1.0/3", "I:1.0/3"), ("S2:1/15", "S:1/15")):
            self.assertEqual(addressing.parse_slc(text), same or text)
        for text in ("", "N7", "N7:0/16", "N7:256", "N2:0", "F8:0/1", "ST9:0", "T4:0.OV", "C5:0", "N7:0.1", "B3/4096", "Line1"):
            with self.assertRaises(ValueError, msg=text):
                addressing.parse_slc(text)

    def test_mqtt_addresses(self):
        self.assertEqual(addressing.parse_mqtt(" plant/line 1/speed "), ("plant/line 1/speed", ""))
        self.assertEqual(addressing.parse_mqtt("plant/state#motor.speed"), ("plant/state", "motor.speed"))
        for text in ("", None, "#", "plant/#", "plant/+/speed", "plant#", "plant/#x"):
            with self.assertRaises(ValueError, msg=repr(text)):
                addressing.parse_mqtt(text)
        data = {"motor": {"speed": 5}, "a.b": {"c": 1}, "list": [1, {"x": 2}], "0": 7}
        for place, want in {"motor.speed": 5, "a.b.c": 1, "list.0": 1, "list.1.x": 2, "0": 7, "": data}.items():
            self.assertEqual(addressing.pick(data, place), want)
        for place in ("motor.none", "none", "list.9", "list.x", "motor.speed.more"):
            with self.assertRaises(KeyError, msg=place):
                addressing.pick(data, place)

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
        for word in ("write_value", "write_attribute", "set_value", "call_method", "WriteValue", ".publish", "will_set"):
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


class TestS7(unittest.TestCase):
    """Against the original Snap7 server, a C library that has nothing in common with our own reader."""

    @classmethod
    def setUpClass(cls):
        import ctypes
        import snap7
        cls.port, cls.server = free_port(), snap7.server.Server(log=False)
        cls.memory = {(kind, number): (ctypes.c_ubyte * 600)() for kind, number in (("DB", 1), ("DB", 10), ("MK", 0), ("PE", 0), ("PA", 0))}
        from snap7.type import SrvArea
        for (kind, number), area in cls.memory.items():
            cls.server.register_area(getattr(SrvArea, kind), number, area)
        cls.server.start(cls.port)

        def put(kind, number, start, data):
            for i, byte in enumerate(data):
                cls.memory[kind, number][start + i] = byte
        cls.put = staticmethod(put)
        put("DB", 10, 0, struct.pack(">BBhfiqd", 0b1001, 200, -5, 72.25, 1234567, -9876543210, 0.125))
        put("DB", 10, 400, struct.pack(">100h", *range(100)))
        put("MK", 0, 20, struct.pack(">H", 60000))
        put("PE", 0, 0, b"\x02")
        put("PA", 0, 64, struct.pack(">h", 27648))

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.server.destroy()

    def driver(self, **more):
        d = drivers.make(dict({"id": 1, "protocol": "s7", "host": "127.0.0.1", "port": self.port, "rack": 0, "slot": 1, "timeout": 2}, **more), ".")
        self.addCleanup(d.close)
        return d

    def test_every_area_and_type(self):
        rows = [("DB10.DBX0.0", "auto", 1), ("DB10.DBX0.1", "auto", 0), ("DB10.DBX0.3", "bool", 1), ("DB10.DBB1", "auto", 200), ("DB10.DBW2", "auto", -5),
                ("DB10.DBW2", "uint16", 65531), ("DB10.DBD4", "float32", 72.25), ("DB10.DBD8", "int32", 1234567), ("DB10.DBB12", "int64", -9876543210),
                ("DB10.DBB20", "float64", 0.125), ("MW20", "uint16", 60000), ("M20.7", "auto", 1), ("I0.1", "auto", 1), ("E0.0", "auto", 0), ("QW64", "auto", 27648)]
        values = self.driver().read([{"id": i, "address": a, "type": t} for i, (a, t, _v) in enumerate(rows)])
        self.assertEqual(values, {i: float(v) for i, (_a, _t, v) in enumerate(rows)})

    def test_more_signals_than_fit_in_one_question(self):
        together = [{"id": i, "address": "DB10.DBW%d" % (400 + 2 * i), "type": "auto"} for i in range(100)]
        self.assertEqual(self.driver().read(together), {i: float(i) for i in range(100)})
        apart = [{"id": i, "address": "DB10.DBB%d" % (401 + 4 * i), "type": "auto"} for i in range(50)]
        self.assertEqual(self.driver().read(apart), {i: float(2 * i) for i in range(50)})
        for size in (112, 240):
            d = self.driver()
            d.open()
            d.size = size
            self.assertEqual(d.read(together + [dict(s, id=s["id"] + 1000) for s in apart]),
                             {**{i: float(i) for i in range(100)}, **{i + 1000: float(2 * i) for i in range(50)}}, size)

    def test_one_wrong_address_does_not_hide_the_others(self):
        values = self.driver().read([
            {"id": 1, "address": "DB10.DBW596", "type": "auto"}, {"id": 2, "address": "DB10.DBW598", "type": "auto"}, {"id": 3, "address": "DB10.DBW600", "type": "auto"},
            {"id": 4, "address": "DB99.DBW0", "type": "auto"}, {"id": 5, "address": "nonsense", "type": "auto"}, {"id": 6, "address": "DB10.DBD4", "type": "auto"}])
        self.assertEqual((values[1], values[2]), (98.0, 99.0))
        for i in (3, 4, 5, 6):
            self.assertIsInstance(values[i], drivers.DriverError, i)
        self.assertIn("nothing at this address", str(values[3]))
        self.assertIn("data block", str(values[4]))
        self.assertIn("number format", str(values[6]))

    def test_our_values_match_the_snap7_client(self):
        import random
        import snap7
        client = snap7.client.Client()
        client.connect("127.0.0.1", 0, 1, self.port)
        self.addCleanup(client.destroy)
        random.seed(7)
        self.put("DB", 1, 0, bytes(random.randrange(256) for _ in range(600)))
        raw = bytes(client.db_read(1, 0, 600))
        signals = [{"id": i, "address": "DB1.DB%s%d" % ("W" if i % 2 else "D", random.randrange(596)), "type": "uint16" if i % 2 else "uint32"} for i in range(300)]
        values = self.driver().read(signals)
        for s in signals:
            start = int(s["address"][7:])
            self.assertEqual(values[s["id"]], int.from_bytes(raw[start:start + (2 if s["type"] == "uint16" else 4)], "big"), s["address"])

    def test_no_device_and_rubbish(self):
        one = [{"id": 1, "address": "M0.0", "type": "auto"}]
        with self.assertRaises(drivers.DriverError):
            self.driver(port=free_port()).read(one)
        accept = bytes([3, 0, 0, 11, 6, 0xD0, 0, 1, 0, 1, 0])

        def header(error, parameters=b"", data=b"", number=1):
            body = struct.pack(">BBHHHHBB", 0x32, 3, 0, number, len(parameters), len(data), error, 4) + parameters + data
            return struct.pack(">BBH", 3, 0, len(body) + 7) + b"\x02\xf0\x80" + body
        hello = header(0, struct.pack(">BBHHH", 0xF0, 0, 1, 1, 240))
        for replies, text in (([b"HTTP/1.1 400 Bad\r\n\r\n"], "valid S7"), ([b""], "rack and slot"), ([bytes([3, 0, 0, 7, 2, 0x80, 0])], "rack and slot"),
                              ([accept, header(0)], "valid S7"), ([accept, hello, header(0x81, number=2)], "PUT/GET"),
                              ([accept, hello, header(0, b"\x04\x01", b"\xff\x04", 2)], "valid S7"),
                              ([accept, hello, header(0, b"\x04\x01", b"\xff\x04\x00\x20abcd", 2)], "valid S7")):
            server = socket.create_server(("127.0.0.1", 0))

            def work(server=server, replies=replies):
                client, _ = server.accept()
                with client:
                    for reply in replies:
                        client.recv(500)
                        client.sendall(reply)
                    time.sleep(0.2)
            threading.Thread(target=work, daemon=True).start()
            with self.assertRaisesRegex(drivers.DriverError, text):
                self.driver(port=server.getsockname()[1], timeout=0.6).read(one)
            server.close()

    def test_connects_again(self):
        d, one = self.driver(), [{"id": 1, "address": "MW20", "type": "uint16"}]
        self.assertEqual(d.read(one), {1: 60000.0})
        d.sock.shutdown(socket.SHUT_RDWR)
        with self.assertRaises(drivers.DriverError):
            d.read(one)
        self.assertEqual(d.read(one), {1: 60000.0})

    def test_reader_has_no_write_function(self):
        asked, d = [], self.driver()
        d.open()
        send = d._send
        d._send = lambda data: (asked.append(data), send(data))
        d.read([{"id": 1, "address": "MW20", "type": "auto"}, {"id": 2, "address": "DB99.DBW0", "type": "auto"}])
        self.assertTrue(asked)
        for data in asked:
            self.assertEqual((data[4], data[13]), (1, 4), "every question is the read function")


class AbCases:
    """Reading an Allen-Bradley controller. The values are put there by the writing half of the libraries, which our program never uses."""
    controller, started = "logix", None

    def setUp(self):
        self.port = free_port()
        self.start()
        self.fill()

    def start(self, *more):
        self.process = subprocess.Popen(self.command(*more), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)

        def ready():
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.3).close()
                return True
            except OSError:
                return False
        self.assertTrue(until(ready), "the simulator didn't start")

    def stop(self):
        self.process.kill()
        self.process.wait()

    def driver(self, **more):
        d = drivers.make(dict({"id": 1, "protocol": "ab", "controller": self.controller, "host": "127.0.0.1", "port": self.port, "slot": 0, "timeout": 2}, **more), ".")
        self.addCleanup(d.close)
        return d

    def ask(self, *addresses, driver=None):
        values = (driver or self.driver()).read([{"id": i, "address": a, "type": "auto"} for i, a in enumerate(addresses)])
        return [values[i] for i in range(len(addresses))]

    def test_values_first_and_again(self):
        d = self.driver()
        for _time in range(3):  # types are found out the first time, and known afterwards
            self.assertEqual(self.ask(*self.values, driver=d), [float(v) for v in self.values.values()])

    def test_one_wrong_address_does_not_hide_the_others(self):
        d, good = self.driver(), list(self.values)[0]
        for _time in range(2):
            first, *wrong, last = self.ask(good, *self.wrong, "no such / thing", good, driver=d)
            self.assertEqual((first, last), (float(self.values[good]),) * 2)
            for address, value in zip(self.wrong, wrong):
                self.assertIsInstance(value, drivers.DriverError, address)
                self.assertIn(self.wrong[address], str(value))

    def test_gone_and_back(self):
        d, many = self.driver(timeout=1), list(self.values)
        self.ask(*many, driver=d)
        self.stop()
        begin = time.time()
        with self.assertRaises(drivers.DriverError):
            self.ask(*many, driver=d)
        with self.assertRaisesRegex(drivers.DriverError, "No connection"):
            self.ask(*many, driver=d)
        self.assertLess(time.time() - begin, 5, "a lost controller must not cost the timeout once per signal")
        self.start()
        self.fill()
        self.assertEqual(self.ask(*many, driver=d), [float(v) for v in self.values.values()])

    def test_rubbish(self):
        many = list(self.values)
        for reply in (b"HTTP/1.1 400 Bad Request\r\n\r\n" * 9, b"", b"\x65\x00\x04\x00" + bytes(12), b"\x65\x00\xff\xff" + bytes(40)):
            server = socket.create_server(("127.0.0.1", 0))

            def work(server=server, reply=reply):
                while True:
                    try:
                        client, _ = server.accept()
                    except OSError:
                        return
                    with client:
                        client.settimeout(1)
                        try:
                            client.recv(500)
                            client.sendall(reply)
                        except OSError:
                            pass
            threading.Thread(target=work, daemon=True).start()
            begin = time.time()
            with self.assertRaises(drivers.DriverError):
                self.ask(*many, driver=self.driver(port=server.getsockname()[1], timeout=0.6))
            self.assertLess(time.time() - begin, 6)
            server.close()


class LogixCases(AbCases):
    wrong = {"Nope": "no tag with this name", "Good[7]": "", "Good.45": ""}

    def fill(self):
        from pylogix import PLC
        with PLC("127.0.0.1", port=self.port, timeout=3, Micro800=self.controller == "micro800") as plc:
            for tag, value in self.put.items():
                self.assertEqual(plc.Write(tag, value).Status, "Success", tag)

    def test_reader_never_writes(self):
        d, asked = self.driver(), []
        d.open()
        kind = type(d.plc.conn)
        send = kind.send
        self.addCleanup(setattr, kind, "send", send)
        kind.send = lambda conn, request, *more: (asked.append(request[0]), send(conn, request, *more))[1]
        for _time in range(2):
            self.ask(*self.values, "Nope", driver=d)
        if self.lists:
            d.find()
        self.assertTrue(asked)
        # read, read a long value, several questions at once, list the tags, attributes and layout of a structure
        self.assertLessEqual(set(asked), {0x4C, 0x52, 0x0A, 0x55, 0x03} if self.lists else {0x4C, 0x52, 0x0A})

    def test_find(self):
        if self.lists:
            d = self.driver()
            found = {f["address"]: f["value"] for f in d.find()}
            for address, value in self.lists.items():
                self.assertEqual(found.get(address), value, "%s in %s, read alone: %s" % (address, found, self.ask(address, driver=d)))


class TestAbCpppo(LogixCases, unittest.TestCase):
    put = {"Good": 70001, "Heat[2]": 64.5, "Run": True, "Small": -5, "Speed[1]": -300, "Big": 2 ** 40, "Wide": 0.125}
    values = dict(put, **{"Good.0": 1, "Good.1": 0, "Good.4": 1, "Heat[0]": 0})
    lists = {"Good": 70001.0, "Heat[0]": 0.0, "Run": 1.0, "Big": float(2 ** 40)}

    def command(self, *more):
        return [sys.executable, "-W", "ignore", "-m", "cpppo.server.enip", "-a", "127.0.0.1:%d" % self.port,
                "Good=DINT", "Heat=REAL[4]", "Run=BOOL", "Small=SINT", "Speed=INT[3]", "Big=LINT", "Wide=LREAL"]


AB_SERVER = os.environ.get("AB_SERVER")


@unittest.skipUnless(AB_SERVER, "ab_server is not on this computer")
class TestAbServerLogix(LogixCases, unittest.TestCase):
    put = {"Good[0]": 70001, "Heat[2]": 64.5, "Small[0]": -5, "Speed[1]": -300, "Big[0]": 2 ** 40, "Wide[0]": 0.125, "Flags[33]": True, "Grid[1,2]": 12}
    values = dict(put, **{"Good[0].0": 1, "Good[0].1": 0, "Heat[0]": 0, "Flags[32]": 0, "Flags[1]": 0, "Many[150]": 0})
    lists = {"Good[0]": 70001.0, "Heat[0]": 0.0, "Big[0]": float(2 ** 40)}
    wrong = {"Nope": "", "Good[70]": "", "Flags": "list of bits", "Text[0]": ""}
    plc, path = "ControlLogix", ["--path=1,0"]
    tags = ["Good:DINT[2]", "Heat:REAL[4]", "Small:SINT[1]", "Speed:INT[3]", "Big:LINT[1]", "Wide:LREAL[1]", "Flags:BOOL[64]", "Grid:DINT[3,4]", "Many:DINT[200]", "Text:STRING[2]"]

    def command(self, *more):
        return [AB_SERVER, "--plc=" + self.plc, "--port=%d" % self.port, *self.path, *more, *("--tag=" + t for t in self.tags)]

    def again(self, *more):
        self.stop()
        self.start(*more)

    def test_many_tags_in_one_go(self):
        d = self.driver()
        for _time in range(2):
            self.assertEqual(self.ask(*("Many[%d]" % i for i in range(200)), driver=d), [0.0] * 200)

    def test_an_answer_that_never_ends(self):
        self.again("--empty_frag=100000000")
        begin = time.time()
        try:
            self.assertFalse([v for v in self.ask(*self.values, driver=self.driver(timeout=0.5)) if isinstance(v, float)])
        except drivers.DriverError:
            pass
        self.assertLess(time.time() - begin, 60)

    def test_trouble_never_gives_a_wrong_value(self):
        many = list(self.values)
        for fault in (["--no_reply=1"], ["--close-every=5"], ["--no_large_fo"], ["--reject_size=1"], ["--out_of_connections=4"], ["--corrupt=short_cpf:2"],
                      ["--corrupt=item_len:2"], ["--startup-close-ms=300"], ["--delay-ms=5"]):
            with self.subTest(fault=fault):
                self.again(*fault)
                d, begin, whole = self.driver(timeout=0.7), time.time(), 0
                for _time in range(12):
                    try:
                        answers = self.ask(*many, driver=d)
                    except drivers.DriverError:
                        time.sleep(0.1)
                        continue
                    self.assertLessEqual({a for a in answers if isinstance(a, float)}, {0.0}, "the restarted simulator holds zeros only")
                    whole += all(isinstance(a, float) for a in answers)
                self.assertLess(time.time() - begin, 25)
                if fault != ["--close-every=5"]:
                    self.assertGreater(whole, 5, "reading works again afterwards")


class TestAbServerMicro800(TestAbServerLogix):
    controller, plc, path, lists = "micro800", "Micro800", [], {}
    tags = [t for t in TestAbServerLogix.tags if "Flags" not in t and "Grid" not in t]
    put = {k: v for k, v in TestAbServerLogix.put.items() if "Flags" not in k and "Grid" not in k}
    values = dict(put, **{"Good[0].0": 1, "Good[0].1": 0, "Heat[0]": 0, "Many[150]": 0})
    wrong = {"Nope": "", "Good[70]": ""}


@unittest.skipUnless(AB_SERVER, "ab_server is not on this computer")
class TestAbServerSlc(AbCases, unittest.TestCase):
    controller, plc = "slc", "SLC500"
    put = {"N7:0": -1234, "N7:9": 77, "F8:2": 64.5, "L19:1": 700001, "B3:1": 0b10010}
    values = dict(put, **{"N7:9/0": 1, "N7:9/1": 0, "B3:1/4": 1, "B3/17": 1, "B3/16": 0, "B3/20": 1})
    wrong = {"N7:200": "refused", "N99:0": "refused"}

    def command(self, *more):
        return [AB_SERVER, "--plc=" + self.plc, "--port=%d" % self.port, *more, "--tag=N7[10]", "--tag=F8[4]", "--tag=L19[3]", "--tag=B3[4]"]

    def fill(self):
        """With write packets of our own (function AA), since the library's own ones only fit 16-bit values."""
        import pycomm3
        from pycomm3.packets import SendUnitDataRequestPacket
        with pycomm3.SLCDriver("127.0.0.1:%d" % self.port) as plc:
            plc._cfg.update({"cip_path": [], "extended forward open": False, "connection_size": 500})  # this simulator has no slot in its path
            self.assertTrue(plc._forward_open())
            for number, (address, value) in enumerate(self.put.items(), 1):
                name, element = address.split(":")
                kind, code = {"N": (0x89, "<h"), "B": (0x85, "<h"), "F": (0x8A, "<f"), "L": (0x91, "<i")}[name[0]]
                data = struct.pack(code, value)
                packet = SendUnitDataRequestPacket(plc._sequence)
                packet.add(b"\x4b\x02\x20\x67\x24\x01\x07" + bytes(6) + b"\x0f\x00" + struct.pack("<H", number) + b"\xaa"
                           + bytes([len(data), int(name[1:]), kind, int(element), 0]) + data)
                plc.send(packet)

    def test_reader_never_writes(self):
        d, asked = self.driver(), []
        d.open()
        send = d.plc._sock.send
        d.plc._sock.send = lambda message, *more: (asked.append(message), send(message, *more))[1]
        self.ask(*self.values, "N7:200", driver=d)
        self.assertGreaterEqual(len(asked), len(self.values))
        for message in asked:
            # connected data, then "execute PCCC" (4B) with its 13 bytes, command 0F, status, number, and function A2, the read function
            self.assertEqual((message[0], message[46], message[59], message[63]), (0x70, 0x4B, 0x0F, 0xA2))

    def test_no_list(self):
        with self.assertRaisesRegex(drivers.DriverError, "no list"):
            self.driver().find()


class TestAbServerMicroLogix(TestAbServerSlc):
    plc = "Micrologix"


class MqttCases:
    """The same tests for every broker. ``start`` runs one with a user odoo and the password right."""

    def start(self, port, folder):
        raise NotImplementedError

    def setUp(self):
        self.port, self.folder = free_port(), pathlib.Path(tempfile.mkdtemp())
        self.stop = self.start(self.port, self.folder)
        self.addCleanup(lambda: self.stop())
        (self.folder / "passwords.json").write_text(json.dumps({"7": "right"}))
        self.machine = self.sender()

    def sender(self):
        import paho.mqtt.client as paho
        client = paho.Client(paho.CallbackAPIVersion.VERSION2)
        client.username_pw_set("odoo", "right")
        client.connect("127.0.0.1", self.port)
        client.loop_start()
        self.addCleanup(client.loop_stop)
        self.assertTrue(until(client.is_connected))
        return client

    def send(self, topic, text, retain=False):
        self.machine.publish(topic, text, qos=1, retain=retain).wait_for_publish(5)

    def driver(self, **more):
        d = drivers.make(dict({"id": 7, "protocol": "mqtt", "host": "127.0.0.1", "port": self.port, "username": "odoo", "timeout": 3, "silence": 600}, **more), self.folder)
        self.addCleanup(d.close)
        return d

    def test_values(self):
        for topic, text in {"plant/speed": "21.5", "plant/run": "ON", "plant/off": "false", "plant/name": "Mango", "plant/nan": "NaN", "plant/raw": b"\xff\xfe",
                            "plant/state": json.dumps({"motor": {"speed": 1450, "on": True}, "list": [3, 4], "note": "x"})}.items():
            self.send(topic, text, retain=True)
        rows = {"plant/speed": 21.5, "plant/run": 1, "plant/off": 0, "plant/state#motor.speed": 1450, "plant/state#motor.on": 1, "plant/state#list.1": 4,
                "plant/name": "isn't a number", "plant/nan": "isn't a number", "plant/raw": "isn't a number", "plant/state": "Add # and the name", "plant/state#none": "no value named",
                "plant/state#note": "isn't a number", "plant/silent": "No message", "plant/#": "without"}
        values = self.driver().read([{"id": a, "address": a} for a in rows])
        for address, want in rows.items():
            if isinstance(want, str):
                self.assertIsInstance(values[address], drivers.DriverError, address)
                self.assertIn(want, str(values[address]))
            else:
                self.assertEqual(values[address], want, address)

    def test_new_values_and_silence(self):
        d, one = self.driver(silence=1), [{"id": 1, "address": "plant/count"}]
        d.read(one)
        self.send("plant/count", "5")
        self.assertTrue(until(lambda: d.read(one)[1] == 5))
        self.send("plant/count", "6")
        self.assertTrue(until(lambda: d.read(one)[1] == 6))
        self.assertTrue(until(lambda: "No new message" in str(d.read(one)[1]), 5), "an old value must not look like a new one")

    def test_wrong_password_and_no_broker(self):
        (self.folder / "passwords.json").write_text(json.dumps({"7": "wrong"}))
        with self.assertRaisesRegex(drivers.DriverError, "password"):
            self.driver().read([{"id": 1, "address": "plant/x"}])
        with self.assertRaisesRegex(drivers.DriverError, "No connection"):
            self.driver(port=free_port()).read([{"id": 1, "address": "plant/x"}])

    def test_find(self):
        self.send("plant/line1/state", json.dumps({"speed": 12, "on": False, "name": "A"}), retain=True)
        self.send("other/speed", "9", retain=True)
        found = {f["address"]: f for f in self.driver(base="plant").find(seconds=1)}
        self.assertEqual(sorted(found), ["plant/line1/state#on", "plant/line1/state#speed"])
        self.assertEqual((found["plant/line1/state#speed"]["path"], found["plant/line1/state#on"]["type"]), ("plant / line1 / state / speed", "On/off"))
        self.assertIn("other/speed", [f["address"] for f in self.driver().find(seconds=1)])

    def test_broker_restarts(self):
        one = [{"id": 1, "address": "plant/speed"}]
        self.send("plant/speed", "3", retain=True)
        d = self.driver()
        self.assertEqual(d.read(one)[1], 3)
        self.stop()

        def lost():
            try:
                d.read(one)
            except drivers.DriverError:
                return True
        self.assertTrue(until(lost), "a lost broker must not look like a machine that kept its state")
        self.stop = self.start(self.port, self.folder)
        self.machine = self.sender()
        self.send("plant/speed", "4", retain=True)

        def back():
            try:
                return d.read(one)[1] == 4
            except drivers.DriverError:
                return False
        self.assertTrue(until(back, 40))


class TestMqttAmqtt(MqttCases, unittest.TestCase):
    def start(self, port, folder):
        from amqtt.broker import Broker

        async def start():
            broker = Broker({"listeners": {"default": {"type": "tcp", "bind": "127.0.0.1:%d" % port}},
                             "plugins": {"broker_user.OnlyOdoo": {}}})
            await broker.start()
            return broker
        return Background(start, lambda b: b.shutdown()).stop


@unittest.skipUnless(shutil.which("mosquitto"), "Mosquitto is not installed")
class TestMqttMosquitto(MqttCases, unittest.TestCase):
    more = ""

    def start(self, port, folder):
        users = folder / "users"
        if not users.exists():
            subprocess.run(["mosquitto_passwd", "-b", "-c", str(users), "odoo", "right"], check=True, capture_output=True)
            users.chmod(0o644)
            folder.chmod(0o755)
        (folder / "broker.conf").write_text("listener %d 127.0.0.1\nallow_anonymous false\npassword_file %s\n%s" % (port, users, self.more))
        with open(folder / "broker.log", "ab") as log:
            run = subprocess.Popen(["mosquitto", "-c", str(folder / "broker.conf")], stdout=log, stderr=log)

        def ready():
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                return True
            except OSError:
                return False
        self.assertTrue(until(ready), (folder / "broker.log").read_text())

        def stop():
            run.terminate()
            run.wait(10)
        return stop

    def test_topic_that_is_not_allowed(self):
        self.stop()
        (self.folder / "rules").write_text("user odoo\ntopic readwrite plant/#\n")
        (self.folder / "rules").chmod(0o644)
        self.more = "acl_file %s\n" % (self.folder / "rules")
        self.stop = self.start(self.port, self.folder)
        self.machine = self.sender()
        self.send("plant/ok", "1", retain=True)
        values = self.driver().read([{"id": 1, "address": "plant/ok"}, {"id": 2, "address": "secret/x"}])
        self.assertEqual(values[1], 1)
        self.assertIsInstance(values[2], drivers.DriverError)

    def test_encrypted(self):
        import datetime
        import ipaddress
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        self.stop()
        now, keys = datetime.datetime.now(datetime.timezone.utc), {}

        def certificate(name, issuer=None):
            keys[name] = ec.generate_private_key(ec.SECP256R1())
            title = lambda n: x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, n)])  # noqa: E731
            made = (x509.CertificateBuilder().subject_name(title(name)).issuer_name(title(issuer or name)).public_key(keys[name].public_key())
                    .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=9))
                    .add_extension(x509.BasicConstraints(ca=not issuer, path_length=None), critical=True)
                    .add_extension(x509.SubjectKeyIdentifier.from_public_key(keys[name].public_key()), critical=False)
                    .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(keys[issuer or name].public_key()), critical=False))
            if issuer:
                made = made.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            else:
                made = made.add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            (self.folder / (name + ".pem")).write_bytes(made.sign(keys[issuer or name], hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
            (self.folder / (name + ".key")).write_bytes(keys[name].private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        certificate("ca")
        certificate("broker", "ca")
        secure = free_port()
        self.more = "listener %d 127.0.0.1\ncertfile %s\nkeyfile %s\n" % (secure, self.folder / "broker.pem", self.folder / "broker.key")
        self.stop = self.start(self.port, self.folder)
        self.machine = self.sender()
        self.send("plant/speed", "8", retain=True)
        one = [{"id": 1, "address": "plant/speed"}]
        with self.assertRaisesRegex(drivers.DriverError, "isn't trusted"):
            self.driver(port=secure, tls=True).read(one)
        shutil.copy(self.folder / "ca.pem", self.folder / "broker_ca.pem")
        self.assertEqual(self.driver(port=secure, tls=True).read(one)[1], 8)
        with self.assertRaises(drivers.DriverError):
            self.driver(tls=True).read(one)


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
