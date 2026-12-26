# -*- coding: utf-8 -*-
"""How each kind of connection is read. This program only reads: it never calls a function that writes to a machine.

A driver has open(), read(signals) and close(). See my_drivers/example.py for adding another kind of hardware.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import socket
import ssl
import struct
import threading
import time
import uuid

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

    def _password(self):
        """The password of this connection, saved on this PC only."""
        try:
            return json.loads((self.folder / "passwords.json").read_text()).get(str(self.connection["id"]), "")
        except (OSError, ValueError):
            return ""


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


# ---------------------------------------------------------------------------------------------- Siemens S7
S7_REFUSED = {
    0x01: "The PLC reported a hardware fault.", 0x03: "The PLC doesn't allow access to this address.",
    0x05: "The PLC has nothing at this address. Is the data block shorter?", 0x06: "The PLC doesn't support this kind of value.",
    0x07: "The PLC doesn't support this kind of value.",
    0x0A: "The PLC has no such data block, or its option Optimized block access is on.",
}
PUT_GET = "The PLC refused to be read. On an S7-1200 or S7-1500, allow PUT/GET access under Protection in TIA Portal."


class S7(Driver):
    """S7-300, 400, 1200 and 1500 over the network (ISO on TCP). Only the read function (4) is used, never the write function (5)."""
    sock, number, size = None, 0, 240

    def open(self):
        c = self.connection
        host, port = c.get("host"), int(c.get("port") or 102)
        try:
            self.sock = socket.create_connection((host, port), self.timeout)
            self.sock.settimeout(self.timeout)
        except OSError as error:
            raise DriverError("No connection to %s port %d: %s." % (host, port, error.strerror or error)) from error
        # Kind 3 leaves the places free that the PLC keeps for the programming device (1) and for panels (2)
        place = int(c.get("rack") or 0) * 32 + int(c.get("slot") or 0)
        try:
            self._send(bytes([17, 0xE0, 0, 0, 0, 1, 0, 0xC0, 1, 10, 0xC1, 2, 1, 0, 0xC2, 2, 3, place]))
            answer = self._packet()
            if len(answer) < 2 or answer[1] != 0xD0:
                raise DriverError("The PLC refused the connection. Check rack and slot.")
            number = self._ask(struct.pack(">BBHHH", 0xF0, 0, 1, 1, 480))
            if len(number[0]) < 8 or number[0][0] != 0xF0:
                raise DriverError("The device sent an answer that isn't valid S7.")
            self.size = max(struct.unpack(">H", number[0][6:8])[0], 112)
        except (OSError, DriverError) as error:
            self.close()
            if isinstance(error, DriverError):
                raise
            raise DriverError("The PLC doesn't answer. Check rack and slot.") from error

    def _send(self, data):
        self.sock.sendall(struct.pack(">BBH", 3, 0, len(data) + 4) + data)

    def _receive(self, count):
        data = b""
        while len(data) < count:
            part = self.sock.recv(count - len(data))
            if not part:
                raise DriverError("The PLC closed the connection. Check rack and slot, and whether it has a connection free.")
            data += part
        return data

    def _packet(self):
        version, _zero, length = struct.unpack(">BBH", self._receive(4))
        if version != 3 or not 7 <= length <= 4096:
            raise DriverError("The device sent an answer that isn't valid S7.")
        return self._receive(length - 4)

    def _ask(self, parameters):
        """Send one question and return (parameters, data) of its answer."""
        self.number = self.number % 65535 + 1
        self._send(b"\x02\xf0\x80" + struct.pack(">BBHHHH", 0x32, 1, 0, self.number, len(parameters), 0) + parameters)
        while True:
            body, last = b"", False
            while not last:
                part = self._packet()
                if len(part) < 3 or part[0] != 2 or part[1] != 0xF0 or len(body) > 4096:
                    raise DriverError("The device sent an answer that isn't valid S7.")
                body, last = body + part[3:], bool(part[2] & 0x80)
            if len(body) < 12 or body[0] != 0x32 or body[1] not in (2, 3):
                raise DriverError("The device sent an answer that isn't valid S7.")
            number, size, more, wrong, detail = struct.unpack(">HHHBB", body[4:12])
            if number != self.number:  # an answer to an earlier, timed-out question is dropped
                continue
            if wrong:
                raise DriverError(PUT_GET if wrong in (0x81, 0x83, 0xD6) else "The PLC answered with S7 error %02X %02X." % (wrong, detail))
            if len(body) != 12 + size + more:
                raise DriverError("The device sent an answer that isn't valid S7.")
            return body[12:12 + size], body[12 + size:]

    def _fetch(self, blocks):
        """The bytes of each (area, data block, first byte, count), or a DriverError in its place."""
        question = struct.pack(">BB", 4, len(blocks))
        for area, block, start, count in blocks:
            question += struct.pack(">BBBBHHB", 0x12, 10, 0x10, 2, count, block, area) + (start * 8).to_bytes(3, "big")
        head, data = self._ask(question)
        if head != struct.pack(">BB", 4, len(blocks)):
            raise DriverError("The device sent an answer that isn't valid S7.")
        out, at = [], 0
        for _area, _block, _start, count in blocks:
            if len(data) < at + 4:
                raise DriverError("The device sent an answer that isn't valid S7.")
            code, unit, length = struct.unpack(">BBH", data[at:at + 4])
            if code != 0xFF:
                out.append(DriverError(S7_REFUSED.get(code, "The PLC answered with S7 error %02X." % code)))
                at += 4
                continue
            length = (length + 7) // 8 if unit in (3, 4, 5) else length
            value = data[at + 4:at + 4 + length]
            if length != count or len(value) != count:
                raise DriverError("The device sent an answer that isn't valid S7.")
            out.append(value)
            at += 4 + length + length % 2
        return out

    def read(self, signals):
        if not self.sock:
            self.open()
        out, items = {}, []
        for signal in signals:
            try:
                area, block, start, bit, letter = addressing.parse_s7(signal["address"])
                count, code = addressing.s7_code(letter, signal.get("type"))
                items.append((area, block, start, count, bit, code, signal["id"]))
            except (ValueError, KeyError) as error:
                out[signal["id"]] = DriverError(str(error))
        room, blocks = self.size - 18, []
        for item in sorted(items, key=lambda i: i[:4]):  # neighbours are read together, gaps are never read
            last, end = blocks[-1] if blocks else None, item[2] + item[3]
            if last and last[:2] == list(item[:2]) and item[2] <= last[3] and max(end, last[3]) - last[2] <= room:
                last[3] = max(end, last[3])
                last[4].append(item)
            else:
                blocks.append([item[0], item[1], item[2], end, [item]])
        try:
            again = self._read_blocks(blocks, out)
            if again:  # one wrong address must not hide its neighbours
                self._read_blocks([[i[0], i[1], i[2], i[2] + i[3], [i]] for i in again], out)
        except (OSError, DriverError) as error:
            self.close()
            if isinstance(error, DriverError):
                raise
            raise DriverError("The PLC doesn't answer.") from error
        return out

    def _read_blocks(self, blocks, out):
        """Read in as few questions as the PLC allows. Returns the signals to read one by one."""
        rounds, again = [], []
        for block in blocks:
            need = block[3] - block[2] + 5  # 4 bytes in front, and one to fill up
            if not rounds or len(rounds[-1][1]) >= min(20, (self.size - 12) // 12) or rounds[-1][0] + need > self.size:
                rounds.append([14, []])
            rounds[-1][0] += need
            rounds[-1][1].append(block)
        for _size, members in rounds:
            for block, data in zip(members, self._fetch([(b[0], b[1], b[2], b[3] - b[2]) for b in members])):
                if isinstance(data, DriverError) and len(block[4]) > 1:
                    again += block[4]
                    continue
                for _area, _db, start, count, bit, code, number in block[4]:
                    if isinstance(data, DriverError):
                        out[number] = data
                        continue
                    value = struct.unpack(">" + code, data[start - block[2]:start - block[2] + count])[0]
                    out[number] = float(value if bit is None else (value >> bit) & 1)
        return again

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None


# ---------------------------------------------------------------------------------------------- Allen-Bradley
def eip_packet(sock):
    """One whole EtherNet/IP packet. The two libraries would wait forever if the controller hangs up in the middle of one."""
    data, need = b"", 24
    while len(data) < need:
        part = sock.recv(need - len(data))
        if not part:
            raise ConnectionError("The controller closed the connection.")
        data += part
        if len(data) == 24:
            need += struct.unpack_from("<H", data, 2)[0]
    return data


class AllenBradley(Driver):
    """ControlLogix, CompactLogix and Micro800 through pylogix, SLC 500 and MicroLogix through pycomm3. Only their read functions are used."""
    plc, end = None, 0.0

    def __init__(self, connection, folder):
        super().__init__(connection, folder)
        self.kind = connection.get("controller") or "logix"
        self.host, self.port = connection.get("host"), int(connection.get("port") or 44818)

    def open(self):
        (self._open_slc if self.kind == "slc" else self._open_logix)()

    def _open_logix(self):
        try:
            import pylogix
        except ImportError as error:
            raise DriverError("Allen-Bradley needs the Python package pylogix. Run: pip install pylogix") from error
        plc = pylogix.PLC(self.host, slot=int(self.connection.get("slot") or 0), timeout=self.timeout, Micro800=self.kind == "micro800", port=self.port)
        plc.CIPTypes[0xD2] = (2, "WORD", "<H")  # pylogix takes 4 bytes for this 2-byte type
        plc.CIPTypes.pop(0, None)  # for a type it doesn't know, pylogix would give the first byte as the value

        def receive():
            if time.time() > self.end:  # pylogix asks for the rest of a value as long as the controller says there is more
                plc.conn.SocketConnected = False
                raise DriverError("The controller's answer never ends.")
            try:
                return eip_packet(plc.conn.Socket)
            except OSError:
                return None
        plc.conn.receive_data = receive
        self.end = time.time() + 5 * self.timeout
        try:
            good, reason = plc.conn.connect()
        except Exception as error:  # an answer that isn't EtherNet/IP
            good, reason = False, error
        if not good:
            self._drop(plc.Close)
            if isinstance(reason, OSError):
                raise DriverError("No connection to %s port %d: %s." % (self.host, self.port, reason.strerror or reason))
            raise DriverError("The controller refused the connection. Check its type and the slot of the CPU.")
        self.plc = plc

    def _open_slc(self):
        try:
            import logging
            import pycomm3
            from pycomm3.socket_ import Socket
        except ImportError as error:
            raise DriverError("SLC 500 and MicroLogix need the Python package pycomm3. Run: pip install pycomm3") from error
        logging.getLogger("pycomm3").setLevel(logging.CRITICAL)  # every problem is shown in Odoo instead
        plc = pycomm3.SLCDriver("%s:%d" % (self.host, self.port))
        plc.socket_timeout = self.timeout
        plc._sock = type("WholePackets", (Socket,), {"receive": lambda self, timeout=0: eip_packet(self.sock)})(self.timeout)
        try:
            good = plc.open()
            if good:  # some controllers want the slot in the path, others no path at all; none of them takes large packets
                plc._cfg.update({"extended forward open": False, "connection_size": 500})
                good = plc._forward_open()
                if not good:
                    plc._cfg["cip_path"] = []
                    good = plc._forward_open()
        except Exception as error:
            self._drop(plc.close)
            raise DriverError("No connection to %s port %d." % (self.host, self.port)) from error
        if not good:
            self._drop(plc.close)
            raise DriverError("The controller refused the connection. Check its type.")
        self.plc = plc

    @staticmethod
    def _drop(close):
        try:
            close()
        except Exception:  # closing a broken connection may fail in any way
            pass

    def read(self, signals):
        out, tags = {}, {}
        for signal in signals:
            try:
                tags.setdefault((addressing.parse_slc if self.kind == "slc" else addressing.parse_logix)(signal["address"]), []).append(signal["id"])
            except ValueError as error:
                out[signal["id"]] = DriverError(str(error))
        if tags and not self.plc:
            self.open()
        try:
            values = (self._read_slc if self.kind == "slc" else self._read_logix)(list(tags)) if tags else {}
        except DriverError:
            self.close()
            raise
        for tag, numbers in tags.items():
            out.update((number, values[tag]) for number in numbers)
        return out

    # ------------------------------------------------ ControlLogix, CompactLogix, Micro800
    def _read_logix(self, tags):
        from pylogix.utils import parse_tag_name
        out, together = {}, []
        for tag in tags:
            # The first read of a tag finds out its type. Micro800 can't answer several tags at once.
            if self.kind == "micro800" or parse_tag_name(tag)[1] not in self.plc.KnownTags:
                out[tag] = self._ask(tag)[0]
            else:
                together.append(tag)
        for i in range(0, len(together), 100):
            part = together[i:i + 100]
            out.update(zip(part, self._ask(*part)))
        return out

    def _ask(self, *tags):
        self.end = time.time() + 5 * self.timeout
        try:
            answers = self.plc.Read(list(tags))
            if len(answers) != len(tags):
                raise ValueError("answers are missing")
        except DriverError:
            raise
        except Exception as error:  # the library stumbles over a value it doesn't know
            self._still_there()
            if len(tags) > 1:
                return [self._ask(tag)[0] for tag in tags]
            return [DriverError("The value can't be read: %s" % (str(error) or type(error).__name__))]
        self._still_there()
        return [self._result(tag, answer) for tag, answer in zip(tags, answers)]

    def _still_there(self):
        if not self.plc.conn.SocketConnected:
            raise DriverError("The controller doesn't answer.")

    def _result(self, tag, answer):
        from pylogix.utils import parse_tag_name
        if answer.Status != "Success":
            if answer.Status in ("Path segment error", "Path destination unknown", "Object does not exist"):
                return DriverError("The controller has no tag with this name, or its External Access is None. A tag of one program "
                                   "starts with Program: and the program name.")
            if answer.Status == "Privilege violation":
                return DriverError("The controller doesn't allow reading this tag.")
            return DriverError("The controller can't read this tag: %s. Check the name and, for an array, the number in brackets." % answer.Status)
        kind = self.plc.KnownTags.get(parse_tag_name(tag)[1], (0, 0))[0]
        if kind == 0xD3 and self.kind == "micro800":
            return DriverError("DWORD tags can't be read. Copy the value to a UDINT or DINT tag in the program.")
        if kind == 0xD3 and not tag.endswith("]"):
            return DriverError("This is a list of bits. Add the number of one bit in brackets, such as %s[0]." % tag)
        if kind == 0xA0:
            return DriverError("This tag has several parts. Add the name of one, such as %s.Speed." % tag)
        value = answer.Value
        if not isinstance(value, (bool, int, float)) or value != value or abs(value) == float("inf"):
            return DriverError("The value isn't a number or on/off.")
        return float(value)

    # ------------------------------------------------ SLC 500, MicroLogix
    def _read_slc(self, tags):
        out = {}
        for tag in tags:
            try:
                answer = self.plc.read(tag)
            except Exception as error:
                raise DriverError("The controller doesn't answer, or isn't an SLC 500 or MicroLogix.") from error
            if answer.error:
                out[tag] = DriverError("The controller refused this address: %s. Does the data file exist, and is it long enough?" % str(answer.error).rstrip("."))
            else:
                value = answer.value
                good = isinstance(value, (bool, int, float)) and value == value and abs(value) != float("inf")
                out[tag] = float(value) if good else DriverError("The value isn't a number or on/off.")
        return out

    def find(self, limit=2000, seconds=45):
        if self.kind == "slc":
            return super().find()
        if not self.plc:
            self.open()
        self.end = time.time() + 30
        try:
            answer = self.plc.GetTagList()
            listed, status = answer.Value, answer.Status
        except Exception:  # often the names have arrived, but not how some structure is built
            listed, status = None, None
        if status != "Success" or not self.plc.conn.SocketConnected:
            listed, layouts = self.plc.TagList, self.plc.UDT
            self.close()
            if not listed:
                raise DriverError("The controller didn't send its list of tags. You can still type the tag names.")
            self.open()
            self.plc.UDT = layouts
        rows = []
        for tag in listed or []:
            self._list(tag, tag.TagName, rows, 0)
        found, end = [], time.time() + seconds
        for i in range(0, len(rows), 100):
            part = rows[i:i + 100]
            for name, kind, _count in part:
                self.plc.KnownTags.setdefault(re.sub(r"\[0(,0)*\]$", "", name), (kind, self.plc.CIPTypes[kind][0]))
            values = self._read_logix([r[0] for r in part])
            for name, kind, count in part:
                if isinstance(values[name], float):
                    found.append({"address": name, "path": name.replace(".", " / "), "value": values[name],
                                  "type": ("On/off" if kind in (0xC1, 0xD3) else "Number") + (", list" if count else "")})
            if len(found) >= limit or time.time() > end:
                break
        return found[:limit]

    def _list(self, tag, name, rows, depth):
        """Add this tag, or the parts of a structure. Only the first element of an array is listed."""
        last = tag.TagName.rsplit(".", 1)[-1]
        if last.startswith(("__", "ZZZZ")) or len(name) > 200:
            return
        if tag.Array:
            name += "[%s]" % ",".join("0" * tag.Array)
        if tag.Struct:
            parts = self.plc.UDT.get(tag.DataTypeValue)
            for part in parts.Fields if parts and depth < 4 else []:
                self._list(part, name + "." + part.TagName, rows, depth + 1)
        elif tag.SymbolType in self.plc.CIPTypes and tag.SymbolType not in (0, 0xA0, 0xD0, 0xDA):
            rows.append((name, tag.SymbolType, tag.Array))

    def close(self):
        if self.plc:
            self._drop(self.plc.close if self.kind == "slc" else self.plc.Close)
        self.plc = None


# ---------------------------------------------------------------------------------------------- MQTT
WORDS = {"true": 1.0, "on": 1.0, "yes": 1.0, "false": 0.0, "off": 0.0, "no": 0.0}


def as_number(value):
    """A number from a message: 21.5, "21.5", true or "ON". None if it is something else."""
    if isinstance(value, str):
        value = value.strip()
        if value.lower() in WORDS:
            return WORDS[value.lower()]
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, (bool, int, float)):
        try:
            value = float(value)
        except OverflowError:
            return None
        return value if value == value and abs(value) != float("inf") else None
    return None


def message(payload):
    """What a message says: decoded JSON, or its text."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


class Mqtt(Driver):
    """Listens to a broker. It subscribes and never sends a message of its own."""
    client = None
    LARGEST = 256 * 1024  # bytes of one message
    MOST = 5000           # topics while making a list

    def open(self):
        try:
            import paho.mqtt.client as paho
            version = paho.CallbackAPIVersion.VERSION2
        except (ImportError, AttributeError) as error:
            raise DriverError("MQTT needs the Python package paho-mqtt 2. Run: pip install -r requirements.txt") from error
        c = self.connection
        host, port = c.get("host"), int(c.get("port") or 1883)
        self.values, self.denied, self.asked, self.waiting = {}, {}, set(), {}
        self.connected, self.reason, self.since, self.answered = False, "", 0, threading.Event()
        client = paho.Client(version, client_id="scidecs-" + uuid.uuid4().hex[:12])
        client.connect_timeout = self.timeout
        client.reconnect_delay_set(1, 30)
        client.on_connect, client.on_disconnect = self._on_connect, self._on_disconnect
        client.on_message, client.on_subscribe = self._on_message, self._on_subscribe
        if c.get("username"):
            client.username_pw_set(c["username"], self._password())
        try:
            if c.get("tls"):
                context, own = ssl.create_default_context(), self.folder / "broker_ca.pem"
                if own.exists():
                    context.load_verify_locations(str(own))
                client.tls_set_context(context)
            client.connect(host, port, keepalive=30)
        except ssl.SSLCertVerificationError as error:
            raise DriverError("The broker's certificate isn't trusted: %s. For your own certificate, save its CA as "
                              "broker_ca.pem on the factory PC." % error.verify_message) from error
        except ssl.SSLError as error:
            raise DriverError("No encrypted connection to %s port %d. Is this the broker's TLS port?" % (host, port)) from error
        except (OSError, ValueError) as error:
            raise DriverError("No connection to %s port %d: %s." % (host, port, getattr(error, "strerror", None) or error)) from error
        self.client = client
        client.loop_start()
        self.answered.wait(self.timeout)
        if not self.connected:
            reason = self.reason or "The broker at %s port %d doesn't answer." % (host, port)
            self.close()
            raise DriverError(reason)

    # ------------------------------------------------------------------ called from the library's own thread
    def _on_connect(self, _client, _data, _flags, code, _properties):
        if code.is_failure:
            text = str(code)
            self.reason = ("The broker refused the user name or password." if "uthori" in text or "assword" in text
                           else "The broker refused the connection: %s." % text)
        else:
            self.values, self.denied = {}, {}
            self.connected, self.reason, self.since = True, "", time.monotonic()
            self._subscribe(sorted(self.asked))
        self.answered.set()

    def _on_disconnect(self, _client, _data, _flags, _code, _properties):
        self.connected = False

    def _on_message(self, _client, _data, received):
        if len(received.payload) <= self.LARGEST and (received.topic in self.values or len(self.values) < self.MOST):
            self.values[received.topic] = (time.monotonic(), received.payload)

    def _on_subscribe(self, _client, _data, number, codes, _properties):
        for topic, code in zip(self.waiting.pop(number, []), codes):
            if code.is_failure:
                self.denied[topic] = True

    # ------------------------------------------------------------------ reading
    def _subscribe(self, topics):
        for i in range(0, len(topics), 50):
            part = topics[i:i + 50]
            _result, number = self.client.subscribe([(t, 1) for t in part])
            if number is not None:
                self.waiting[number] = part

    def _check(self):
        if not self.connected:
            raise DriverError(self.reason or "The connection to the MQTT broker is lost. Trying again.")

    def read(self, signals):
        out, wanted = {}, []
        for signal in signals:
            try:
                wanted.append((signal["id"],) + addressing.parse_mqtt(signal["address"]))
            except ValueError as error:
                out[signal["id"]] = DriverError(str(error))
        if not self.client:
            self.open()
        self._check()
        topics = {w[1] for w in wanted}
        new = sorted(topics - self.asked)
        if new:
            self.asked |= topics
            self.since = time.monotonic()
            self._subscribe(new)
        # Just after connecting, the broker needs a moment to hand over the messages it kept
        while time.monotonic() < self.since + min(self.timeout, 2) and self.connected and any(
                t not in self.values and t not in self.denied for t in topics):
            time.sleep(0.02)
        self._check()
        oldest, seen = float(self.connection.get("silence") or 0), {}
        for number, topic, place in wanted:
            if topic in self.denied:
                out[number] = DriverError("The broker doesn't allow this user to read this topic.")
                continue
            if topic not in self.values:
                out[number] = DriverError("No message on this topic yet.")
                continue
            when, payload = self.values[topic]
            if oldest and time.monotonic() - when > oldest:
                out[number] = DriverError("No new message for more than %g minutes." % (oldest / 60))
                continue
            if topic not in seen:
                seen[topic] = message(payload)
            try:
                value = as_number(addressing.pick(seen[topic], place))
                out[number] = DriverError(
                    "The message is JSON. Add # and the name of the value, such as %s#temperature" % topic
                    if not place and isinstance(seen[topic], (dict, list)) else "The value isn't a number or on/off.") if value is None else value
            except KeyError:
                out[number] = DriverError("The message has no value named %s." % place)
        return out

    def find(self, limit=2000, seconds=20):
        """Listen for a while and list every number that comes by."""
        if not self.client:
            self.open()
        base = str(self.connection.get("base") or "").strip().strip("/")
        everything = base + "/#" if base else "#"
        self._subscribe([everything])
        end = time.monotonic() + seconds
        while time.monotonic() < end and self.connected and everything not in self.denied:
            time.sleep(0.05)
        if everything in self.denied:
            raise DriverError("The broker doesn't allow this user to list %s. Type the topics yourself." % everything)
        self._check()
        found = []
        for topic, (_when, payload) in sorted(self.values.copy().items()):
            self._leaves(topic, message(payload), "", found, 0)
        return [f for f in found if len(f["address"]) <= 250][:limit]

    def _leaves(self, topic, data, place, found, depth):
        if isinstance(data, (dict, list)):
            if depth < 6:
                for name, value in list(data.items() if isinstance(data, dict) else enumerate(data))[:200]:
                    self._leaves(topic, value, "%s.%s" % (place, name) if place else str(name), found, depth + 1)
            return
        number = as_number(data)
        if number is not None:
            switch = isinstance(data, bool) or (isinstance(data, str) and data.strip().lower() in WORDS)
            found.append({"address": topic + "#" + place if place else topic, "value": number, "type": "On/off" if switch else "Number",
                          "path": " / ".join(topic.split("/") + (place.split(".") if place else []))[:250]})

    def close(self):
        if self.client:
            try:
                self.client.disconnect()
                self.client.loop_stop()
            except Exception:  # closing a broken connection may fail in any way
                pass
        self.client = None


class Simulator(Driver):
    def read(self, signals):
        now, out = time.time(), {}
        for signal in signals:
            number = simulator.value(signal["address"], now)
            out[signal["id"]] = DriverError("There is no such simulated signal.") if number is None else number
        return out


BUILT_IN = {"modbus_tcp": ModbusTcp, "modbus_rtu": ModbusRtu, "opcua": OpcUa, "s7": S7, "mqtt": Mqtt, "ab": AllenBradley,
            "simulator": Simulator}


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


