# -*- coding: utf-8 -*-
"""How each kind of connection is read. This program only reads: there is no code in it that writes to a machine.

A driver has open(), read(signals) and close(). See my_drivers/example.py for adding another kind of hardware.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import socket
import struct
import time

import addressing
import simulator

HERE = pathlib.Path(__file__).resolve().parent


class DriverError(Exception):
    """A problem to show in Odoo, in words a user understands."""


class Driver:
    def __init__(self, connection, folder):
        self.connection, self.folder = connection, pathlib.Path(folder)
        self.timeout = float(connection.get("timeout") or 3)

    def open(self):
        """Connect. Raise DriverError with a clear reason if it isn't possible."""

    def read(self, signals):
        """{signal id: number} or {signal id: DriverError} for each signal. Raise DriverError if the whole device is gone."""
        raise NotImplementedError

    def find(self):
        """List the signals the device offers: [{"address", "path", "type", "value"}]."""
        raise DriverError("This kind of connection has no list of signals. Use the address list of the device.")

    def close(self):
        """Disconnect. Must never fail."""


# ---------------------------------------------------------------------------------------------- Modbus
REFUSED = {
    1: "The device doesn't support this kind of register.", 2: "The device has no register with this address.",
    3: "The device refused this number of registers.", 4: "The device reported a fault while reading.",
    6: "The device is busy.", 10: "The Modbus gateway has no path to this device.",
    11: "The device behind the Modbus gateway doesn't answer. Check its device number.",
}
MAX_REGISTERS, MAX_BITS = 100, 800


class Refused(Exception):
    """The device answered, but with a Modbus error code."""


class Modbus(Driver):
    """Reads with functions 1 to 4 only (coils, discrete inputs, holding and input registers)."""

    def _exchange(self, unit, pdu):
        raise NotImplementedError

    def _ask(self, unit, area, start, count):
        function = addressing.AREAS[area]
        answer = self._exchange(unit, struct.pack(">BHH", function, start, count))
        if len(answer) >= 2 and answer[0] == function | 0x80:
            raise Refused(REFUSED.get(answer[1], "The device answered with Modbus error %d." % answer[1]))
        bits = area in addressing.BIT_AREAS
        need = (count + 7) // 8 if bits else count * 2
        if len(answer) != need + 2 or answer[0] != function or answer[1] != need:
            raise DriverError("The device sent an answer that isn't valid Modbus.")
        data = answer[2:]
        if bits:
            return [(data[i // 8] >> (i % 8)) & 1 for i in range(count)]
        return list(struct.unpack(">%dH" % count, data))

    def _value(self, item, words):
        signal, area, _start, _count, bit = item
        if area in addressing.BIT_AREAS:
            return float(words[0])
        c = self.connection
        return addressing.decode(words, signal.get("type"), bit, c.get("low_word_first"), c.get("swap_bytes"))

    def read(self, signals):
        out, groups = {}, {}
        for signal in signals:
            try:
                area, start, bit = addressing.parse(signal["address"])
                count = addressing.size(area, bit, signal.get("type") or "uint16")
            except (ValueError, KeyError) as error:
                out[signal["id"]] = DriverError(str(error))
                continue
            unit = int(signal.get("unit") or self.connection.get("unit") or 0)
            groups.setdefault((unit, area), []).append((signal, area, start, count, bit))
        reached, last = False, None
        for (unit, area), items in groups.items():
            items.sort(key=lambda i: (i[2], i[3]))
            limit = MAX_BITS if area in addressing.BIT_AREAS else MAX_REGISTERS
            blocks = []
            for item in items:  # neighbours are read together, gaps are never read
                end = item[2] + item[3]
                if blocks and item[2] <= blocks[-1][1] and max(end, blocks[-1][1]) - blocks[-1][0] <= limit:
                    blocks[-1][1] = max(end, blocks[-1][1])
                    blocks[-1][2].append(item)
                else:
                    blocks.append([item[2], end, [item]])
            for n, (start, end, members) in enumerate(blocks):
                try:
                    try:
                        words = self._ask(unit, area, start, end - start)
                        for item in members:
                            out[item[0]["id"]] = self._value(item, words[item[2] - start:item[2] - start + item[3]])
                    except Refused as error:
                        if len(members) == 1:
                            out[members[0][0]["id"]] = DriverError(str(error))
                        else:  # one wrong address must not hide the others
                            for item in members:
                                try:
                                    out[item[0]["id"]] = self._value(item, self._ask(unit, area, item[2], item[3]))
                                except Refused as single:
                                    out[item[0]["id"]] = DriverError(str(single))
                    reached = True
                except DriverError as error:
                    last = error
                    for item in [i for b in blocks[n:] for i in b[2]]:
                        out[item[0]["id"]] = error  # this device number is silent; others on the line may answer
                    break
        if last and not reached:
            raise last
        return out


class ModbusTcp(Modbus):
    sock, number = None, 0

    def open(self):
        host, port = self.connection.get("host"), int(self.connection.get("port") or 502)
        try:
            self.sock = socket.create_connection((host, port), self.timeout)
            self.sock.settimeout(self.timeout)
        except OSError as error:
            raise DriverError("No connection to %s port %d: %s." % (host, port, error.strerror or error)) from error

    def _receive(self, count):
        data = b""
        while len(data) < count:
            part = self.sock.recv(count - len(data))
            if not part:
                raise DriverError("The device closed the connection.")
            data += part
        return data

    def _exchange(self, unit, pdu):
        if not self.sock:
            self.open()
        self.number = self.number % 65535 + 1
        try:
            self.sock.sendall(struct.pack(">HHHB", self.number, 0, len(pdu) + 1, unit) + pdu)
            while True:
                number, protocol, length, _unit = struct.unpack(">HHHB", self._receive(7))
                if protocol or not 2 <= length <= 254:
                    raise DriverError("The device sent an answer that isn't valid Modbus.")
                body = self._receive(length - 1)
                if number == self.number:  # an answer to an earlier, timed-out question is dropped
                    return body
        except (OSError, DriverError) as error:
            self.close()
            if isinstance(error, DriverError):
                raise
            raise DriverError("Device %d doesn't answer." % unit) from error

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None


def crc16(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class ModbusRtu(Modbus):
    port = None

    def open(self):
        try:
            import serial
        except ImportError as error:
            raise DriverError("Serial connections need the Python package pyserial. Run: pip install pyserial") from error
        c = self.connection
        try:
            self.port = serial.Serial(c.get("serial_port"), int(c.get("baudrate") or 9600), bytesize=8,
                                      parity=c.get("parity") or "N", stopbits=int(c.get("stopbits") or 1), timeout=self.timeout)
        except (serial.SerialException, ValueError, OSError) as error:
            raise DriverError("The serial port %s can't be opened: %s" % (c.get("serial_port"), error)) from error

    def _exchange(self, unit, pdu):
        if not self.port:
            self.open()
        frame = bytes([unit]) + pdu
        try:
            # The bus must be quiet for 3.5 characters between two messages
            time.sleep(max(0.00175, 38.5 / self.port.baudrate))
            self.port.reset_input_buffer()
            self.port.write(frame + crc16(frame))
            head = self.port.read(3)
            if len(head) < 3:
                raise DriverError("Device %d doesn't answer." % unit)
            rest = self.port.read(2 if head[1] & 0x80 else head[2] + 2)
        except OSError as error:  # serial.SerialException is an OSError
            self.close()
            raise DriverError("The serial line failed: %s" % error) from error
        answer = head + rest
        if len(answer) < 5 or crc16(answer[:-2]) != answer[-2:] or head[0] != unit:
            raise DriverError("Device %d sent a damaged answer. Check speed, parity and cabling." % unit)
        return answer[1:-2]

    def close(self):
        if self.port:
            try:
                self.port.close()
            except OSError:
                pass
        self.port = None


# ---------------------------------------------------------------------------------------------- OPC UA
def field(record, name):
    """asyncua called some fields ``NodeClass_`` before version 3."""
    return getattr(record, name + "_") if hasattr(record, name + "_") else getattr(record, name)


class OpcUa(Driver):
    client = None

    def _password(self):
        try:
            return json.loads((self.folder / "passwords.json").read_text()).get(str(self.connection["id"]), "")
        except (OSError, ValueError):
            return ""

    def _check_server(self, certificate):
        """Remember the server's certificate the first time and refuse another one later."""
        path, key = self.folder / "known_servers.json", str(self.connection["id"])
        try:
            known = json.loads(path.read_text())
        except (OSError, ValueError):
            known = {}
        seen = hashlib.sha256(certificate or b"").hexdigest()
        entry = [self.connection.get("endpoint"), seen]
        if key in known and known[key][0] == entry[0] and known[key][1] != seen:
            raise DriverError("The server shows another certificate than before. If it was replaced on purpose, delete "
                              "known_servers.json on the factory PC.")
        if known.get(key) != entry:
            known[key] = entry
            path.write_text(json.dumps(known))

    def _secure(self, client):
        from asyncua import ua
        from asyncua.crypto.cert_gen import generate_private_key, generate_self_signed_app_certificate, dump_private_key_as_pem
        from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
        from cryptography.hazmat.primitives.serialization import Encoding
        from cryptography.x509.oid import ExtendedKeyUsageOID
        uri = "urn:scidecs:machine-connector"
        certificate, key = self.folder / "certificate.der", self.folder / "certificate_key.pem"
        if not certificate.exists() or not key.exists():
            private = generate_private_key()
            made = generate_self_signed_app_certificate(
                private, "Scidecs Machine Connector", {"organizationName": "Scidecs Machine Connector"},
                [__import__("cryptography.x509", fromlist=["x"]).UniformResourceIdentifier(uri)],
                [ExtendedKeyUsageOID.CLIENT_AUTH], days=3650)
            private_file(key, dump_private_key_as_pem(private))
            certificate.write_bytes(made.public_bytes(Encoding.DER))
        client.application_uri = uri
        endpoints = client.connect_and_get_server_endpoints()
        match = [e for e in endpoints if e.SecurityMode == ua.MessageSecurityMode.SignAndEncrypt
                 and e.SecurityPolicyUri == SecurityPolicyBasic256Sha256.URI]
        if not match:
            raise DriverError("The server doesn't offer Basic256Sha256 with sign and encrypt.")
        self._check_server(match[0].ServerCertificate)
        client.set_security(SecurityPolicyBasic256Sha256, str(certificate), str(key), mode=ua.MessageSecurityMode.SignAndEncrypt)

    def open(self):
        try:
            from asyncua.sync import Client
        except ImportError as error:
            raise DriverError("OPC UA needs the Python package asyncua. Run: pip install asyncua") from error
        client = Client(self.connection.get("endpoint") or "", timeout=self.timeout)
        try:
            if self.connection.get("security") == "encrypt":
                self._secure(client)
            if self.connection.get("username"):
                client.set_user(self.connection["username"])
                client.set_password(self._password())
            client.connect()
        except DriverError:
            self._drop(client)
            raise
        except Exception as error:  # the library raises many kinds
            self._drop(client)
            raise DriverError("No connection to the OPC UA server: %s" % (str(error) or type(error).__name__)) from error
        self.client = client

    @staticmethod
    def _drop(client):
        for step in (client.disconnect, client.tloop.stop):
            try:
                step()
            except Exception:  # closing a broken connection may fail in any way
                pass

    @staticmethod
    def _number(value):
        if isinstance(value, bool) or (isinstance(value, (int, float)) and value == value and abs(value) != float("inf")):
            return float(value)
        return None

    def _attributes(self, nodes, attribute):
        return self.client.tloop.post(self.client.aio_obj.uaclient.read_attributes(nodes, attribute))

    def read(self, signals):
        from asyncua import ua
        if not self.client:
            self.open()
        out, nodes = {}, []
        for signal in signals:
            try:
                nodes.append((signal, ua.NodeId.from_string(signal["address"])))
            except Exception:  # the library's parser raises its own errors
                out[signal["id"]] = DriverError("This isn't an OPC UA node ID. Example: ns=2;s=Line1.Temperature")
        try:
            for i in range(0, len(nodes), 200):
                part = nodes[i:i + 200]
                for (signal, _node), result in zip(part, self._attributes([n for _s, n in part], ua.AttributeIds.Value)):
                    status = field(result, "StatusCode")
                    if status is not None and not status.is_good():
                        out[signal["id"]] = DriverError("The server has no good value: %s." % status.name)
                        continue
                    number = self._number(result.Value.Value if result.Value else None)
                    out[signal["id"]] = DriverError("The value isn't a number or on/off.") if number is None else number
        except Exception as error:
            self.close()
            raise DriverError("The OPC UA server stopped answering: %s" % (str(error) or type(error).__name__)) from error
        return out

    def find(self, limit=2000, seconds=45):
        from asyncua import ua
        if not self.client:
            self.open()
        end, found, seen = time.time() + seconds, [], set()
        todo = [(self.client.nodes.objects, "", 0)]
        while todo and len(found) < limit and time.time() < end:
            node, path, depth = todo.pop(0)
            try:
                children = node.get_children_descriptions()
            except Exception:  # a folder this user may not open
                continue
            for child in children:
                node_id, name = child.NodeId, child.DisplayName.Text or child.BrowseName.Name
                key = node_id.to_string()
                if key in seen or (node_id.NamespaceIndex == 0 and node_id.Identifier == 2253):  # the server's own data
                    continue
                seen.add(key)
                here = (path + " / " if path else "") + str(name)
                target = self.client.get_node(ua.NodeId(node_id.Identifier, node_id.NamespaceIndex, node_id.NodeIdType))
                if field(child, "NodeClass") == ua.NodeClass.Variable:
                    try:
                        value = target.read_value()
                    except Exception:
                        continue
                    number = self._number(value)
                    if number is not None:
                        found.append({"address": target.nodeid.to_string(), "path": here[:250], "value": number,
                                      "type": "On/off" if isinstance(value, bool) else "Number"})
                if depth < 9 and field(child, "NodeClass") in (ua.NodeClass.Object, ua.NodeClass.Variable):
                    todo.append((target, here, depth + 1))
        return found[:limit]

    def close(self):
        if self.client:
            self._drop(self.client)
        self.client = None


class Simulator(Driver):
    def read(self, signals):
        now, out = time.time(), {}
        for signal in signals:
            number = simulator.value(signal["address"], now)
            out[signal["id"]] = DriverError("There is no such simulated signal.") if number is None else number
        return out


BUILT_IN = {"modbus_tcp": ModbusTcp, "modbus_rtu": ModbusRtu, "opcua": OpcUa, "simulator": Simulator}


def private_file(path, data):
    """Write a file that only this user can read (on Windows the folder's own rights apply)."""
    handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "wb") as out:
        out.write(data)


def make(connection, folder):
    protocol = connection.get("protocol")
    if protocol in BUILT_IN:
        return BUILT_IN[protocol](connection, folder)
    name = str(connection.get("driver") or "")
    path = HERE / "my_drivers" / (name + ".py")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", name) or not path.is_file():
        raise DriverError("There is no driver file my_drivers/%s.py on the factory PC." % (name or "<name>"))
    spec = importlib.util.spec_from_file_location("my_drivers_" + name, path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        return module.Driver(connection, folder)
    except Exception as error:
        raise DriverError("The driver %s.py doesn't start: %s" % (name, error)) from error


