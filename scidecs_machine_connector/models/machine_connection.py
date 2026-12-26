# -*- coding: utf-8 -*-
import re

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

MODBUS = ("modbus_tcp", "modbus_rtu")
NETWORK = ("modbus_tcp", "s7", "ab", "mqtt")  # reached by address and port
FIRST_VERSION = {"s7": 2, "mqtt": 2, "ab": 3}    # the factory program that can read it


def usual_port(connection):
    return {"s7": 102, "ab": 44818, "mqtt": 8883 if connection.mqtt_tls else 1883}.get(connection.protocol, 502)


class MachineConnection(models.Model):
    _name = "machine.connection"
    _description = "Machine Connection"
    _order = "name"

    name = fields.Char(required=True, help="For example the PLC, the meter panel or the SCADA server.")
    active = fields.Boolean(default=True)
    gateway_id = fields.Many2one("machine.gateway", "Factory Program", required=True, ondelete="cascade", index=True,
                                 default=lambda self: self.env["machine.gateway"].search([("is_sample", "=", False)], limit=1))
    company_id = fields.Many2one(related="gateway_id.company_id", store=True, index=True)
    protocol = fields.Selection([
        ("modbus_tcp", "Modbus TCP"), ("modbus_rtu", "Modbus RTU (serial line)"), ("opcua", "OPC UA"),
        ("s7", "Siemens S7"), ("ab", "Allen-Bradley (EtherNet/IP)"), ("mqtt", "MQTT"), ("simulator", "Simulator"), ("other", "Own driver"),
    ], "Type", required=True, default="modbus_tcp")
    host = fields.Char("Address", help="IP address or name of the device or MQTT broker in the factory network, for example 192.168.1.20.")
    port = fields.Integer(compute="_compute_port", store=True, readonly=False, precompute=True,
                          help="Usually 502 for Modbus TCP, 102 for Siemens S7, 44818 for Allen-Bradley, 1883 for MQTT and 8883 for encrypted MQTT.")
    rack = fields.Integer(help="Almost always 0.")
    slot = fields.Integer(default=1, help="S7-1200 and S7-1500: 1. S7-300: 2. S7-400: see the hardware configuration.")
    ab_controller = fields.Selection([
        ("logix", "ControlLogix or CompactLogix"), ("micro800", "Micro800"), ("slc", "SLC 500 or MicroLogix"),
    ], "Controller", default="logix")
    ab_slot = fields.Integer("CPU Slot", help="CompactLogix: 0. ControlLogix: the place of the CPU in the rack, counted from 0.")
    mqtt_tls = fields.Boolean("Encrypted (TLS)", help="If the broker uses its own certificate, save the CA as broker_ca.pem in the folder of the factory program.")
    mqtt_silence = fields.Float("Value Too Old After (minutes)", default=10.0, digits=(6, 1), help="A broker keeps the last message, even if the machine is off. "
                                "Without a new message for this long, the value counts as not readable. 0 means never, for devices that only send changes.")
    mqtt_base = fields.Char("List Topics Below", help="Only for Get Signal List, for example plant/line1. Empty lists every topic of the broker.")
    program_note = fields.Char(compute="_compute_program_note")
    unit = fields.Integer("Device Number", default=1, help="Also called unit ID, slave ID or station. A signal can have its own number when several devices share one line.")
    serial_port = fields.Char(help="COM3 on Windows, /dev/ttyUSB0 on Linux.")
    baudrate = fields.Selection([(str(b), str(b)) for b in (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)], "Speed", default="9600")
    parity = fields.Selection([("N", "None"), ("E", "Even"), ("O", "Odd")], default="N")
    stopbits = fields.Selection([("1", "1"), ("2", "2")], "Stop Bits", default="1")
    low_word_first = fields.Boolean("Low Word First", help="Turn on if 32-bit values look wrong while 16-bit values are right.")
    swap_bytes = fields.Boolean("Swap Bytes", help="Rarely needed. Turn on if every value looks wrong.")
    endpoint = fields.Char("Server Address", help="For example opc.tcp://192.168.1.30:4840")
    security = fields.Selection([("none", "None"), ("encrypt", "Sign and encrypt (Basic256Sha256)")], default="none")
    username = fields.Char("User Name", help="The password is not stored in Odoo. Save it on the factory PC with: python machine_program.py password <connection number>")
    driver = fields.Char("Driver File", help="Name of a file in the my_drivers folder of the factory program, without .py.")
    options = fields.Text(help="Settings for your own driver, one per line: name = value")
    poll_seconds = fields.Float("Read Every (seconds)", default=5.0, digits=(6, 1))
    timeout_seconds = fields.Float("Timeout (seconds)", default=3.0, digits=(6, 1))
    signal_ids = fields.One2many("machine.signal", "connection_id", string="Signals")
    signal_count = fields.Integer(compute="_compute_signal_count")
    found_ids = fields.One2many("machine.found", "connection_id", string="Signals Offered by the Server")
    find_requested = fields.Boolean("Signal List Requested", readonly=True, copy=False)
    find_note = fields.Char("Signal List", readonly=True, copy=False)

    status = fields.Selection([("new", "Not read yet"), ("ok", "Connected"), ("error", "Problem")], default="new", readonly=True, copy=False)
    error = fields.Char("Problem", readonly=True, copy=False)
    last_ok = fields.Datetime("Last Read", readonly=True, copy=False)

    @api.depends("signal_ids")
    def _compute_signal_count(self):
        for connection in self:
            connection.signal_count = len(connection.signal_ids)

    @api.depends("protocol", "mqtt_tls")
    def _compute_port(self):
        for connection in self:
            if connection.port in (False, 0, 502, 102, 44818, 1883, 8883):  # a port someone chose stays
                connection.port = usual_port(connection)

    @api.depends("protocol", "gateway_id.program_version")
    def _compute_program_note(self):
        for connection in self:
            version = connection.gateway_id.program_version or ""
            need, major = FIRST_VERSION.get(connection.protocol, 0), version.split(".")[0]
            connection.program_note = need and major.isdigit() and int(major) < need and self.env._(
                "The factory program is version %(old)s and can't read this type yet. Download it again and unpack it over the old folder.",
                old=version) or False

    @api.constrains("protocol", "host", "port", "unit", "serial_port", "endpoint", "driver", "poll_seconds", "timeout_seconds", "rack", "slot", "ab_controller", "ab_slot", "mqtt_silence", "mqtt_base")
    def _check_settings(self):
        for c in self:
            if c.protocol in NETWORK and not re.fullmatch(r"[^\s/]+", (c.host or "").strip()):
                raise ValidationError(self.env._("Enter the address of the device, such as 192.168.1.20, without http:// or mqtt://."))
            if c.protocol in NETWORK and not 1 <= c.port <= 65535:
                raise ValidationError(self.env._("The port is a number from 1 to 65535. This type normally uses %s.", usual_port(c)))
            if c.protocol == "s7" and not (0 <= c.rack <= 7 and 0 <= c.slot <= 31):
                raise ValidationError(self.env._("The rack goes from 0 to 7 and the slot from 0 to 31."))
            if c.protocol == "ab" and not (c.ab_controller and 0 <= c.ab_slot <= 31):
                raise ValidationError(self.env._("Choose the controller. The CPU slot goes from 0 to 31."))
            if c.protocol == "mqtt" and (c.mqtt_silence < 0 or re.search(r"[+#]", c.mqtt_base or "")):
                raise ValidationError(self.env._("Enter no negative minutes, and a topic without + or #."))
            if c.protocol in MODBUS and not 0 <= c.unit <= 255:
                raise ValidationError(self.env._("The device number goes from 0 to 255."))
            if c.protocol == "modbus_rtu" and not (c.serial_port or "").strip():
                raise ValidationError(self.env._("Enter the serial port, for example COM3."))
            if c.protocol == "opcua" and not re.match(r"opc\.tcp://[^/\s]+", (c.endpoint or "").strip()):
                raise ValidationError(self.env._("The server address starts with opc.tcp://, for example opc.tcp://192.168.1.30:4840"))
            if c.protocol == "other" and not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", c.driver or ""):
                raise ValidationError(self.env._("The driver file name has small letters, digits and _ only, for example weigh_scale."))
            if not 0.5 <= c.poll_seconds <= 3600 or not 0.2 <= c.timeout_seconds <= 60:
                raise ValidationError(self.env._("Read every 0.5 to 3600 seconds, with a timeout of 0.2 to 60 seconds."))

    def write(self, vals):
        result = super().write(vals)
        if {"protocol", "ab_controller"} & set(vals):
            self.signal_ids._check_address()
        return result

    def _options(self):
        out = {}
        for line in (self.options or "").splitlines():
            name, sign, value = line.partition("=")
            if sign and name.strip():
                out[name.strip()] = value.strip()
        return out

    def _program_settings(self):
        """What the factory program needs to read this connection. No password: that stays on the factory PC."""
        self.ensure_one()
        data = {"id": self.id, "name": self.name, "protocol": self.protocol, "poll": self.poll_seconds, "timeout": self.timeout_seconds}
        if self.protocol in MODBUS:
            data.update(unit=self.unit, low_word_first=self.low_word_first, swap_bytes=self.swap_bytes)
        if self.protocol == "modbus_tcp":
            data.update(host=self.host.strip(), port=self.port)
        elif self.protocol == "modbus_rtu":
            data.update(serial_port=self.serial_port.strip(), baudrate=int(self.baudrate or 9600), parity=self.parity or "N", stopbits=int(self.stopbits or 1))
        elif self.protocol == "opcua":
            data.update(endpoint=self.endpoint.strip(), security=self.security or "none", username=(self.username or "").strip())
        elif self.protocol == "s7":
            data.update(host=self.host.strip(), port=self.port, rack=self.rack, slot=self.slot)
        elif self.protocol == "ab":
            data.update(host=self.host.strip(), port=self.port, controller=self.ab_controller, slot=self.ab_slot)
        elif self.protocol == "mqtt":
            data.update(host=self.host.strip(), port=self.port, tls=self.mqtt_tls, username=(self.username or "").strip(),
                        silence=round(self.mqtt_silence * 60), base=(self.mqtt_base or "").strip())
        elif self.protocol == "other":
            data.update(driver=self.driver, options=self._options())
        data["signals"] = [s._program_settings() for s in self.signal_ids.filtered(lambda s: s.active and s.machine_id.active).sorted("id")]
        return data

    # ------------------------------------------------------------------ signal list of an OPC UA server, Allen-Bradley controller or MQTT broker
    def action_find(self):
        self.ensure_one()
        if self.protocol in ("opcua", "ab", "mqtt") and not self.gateway_id.last_seen:
            raise UserError(self.env._("Start the factory program first. It fetches the list from the server."))
        self.write({"find_requested": True, "find_note": self.env._("Asked at %s. The list appears here within a minute.",
                                                                    fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime("%H:%M"))})

    def _take_found(self, rows, error):
        self.ensure_one()
        self.found_ids.unlink()
        used = set(self.signal_ids.mapped("address"))
        values = []
        for row in rows[:2000]:
            if isinstance(row, dict) and row.get("address"):
                value = row.get("value")
                values.append({
                    "connection_id": self.id, "address": str(row["address"])[:250], "name": str(row.get("path") or row["address"])[:250],
                    "kind": str(row.get("type") or "")[:20], "value": "%g" % value if isinstance(value, (int, float)) else "",
                    "added": row["address"] in used})
        self.env["machine.found"].create(values)
        note = error or self.env._("%(count)s signals found.", count=len(values))
        self.write({"find_requested": False, "find_note": str(note)[:250]})

    def action_signals(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": self.env._("Signals of %s", self.name), "res_model": "machine.signal", "view_mode": "list,form",
            "domain": [("connection_id", "=", self.id)], "context": {"default_connection_id": self.id},
        }

    def action_found(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": self.env._("Signals Offered by %s", self.name), "res_model": "machine.found", "view_mode": "list",
            "domain": [("connection_id", "=", self.id)],
        }


class MachineFound(models.Model):
    _name = "machine.found"
    _description = "Signal offered by a server"
    _order = "name"

    connection_id = fields.Many2one("machine.connection", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="connection_id.company_id", store=True)
    name = fields.Char("Place and Name", readonly=True)
    address = fields.Char(readonly=True)
    kind = fields.Char("Type", readonly=True)
    value = fields.Char("Value When Listed", readonly=True)
    added = fields.Boolean(readonly=True)

    def action_add(self):
        return {
            "type": "ir.actions.act_window", "name": self.env._("Add %s Signals to a Machine", len(self)), "res_model": "machine.found.add",
            "view_mode": "form", "target": "new", "context": {"default_found_ids": [(6, 0, self.ids)]},
        }


class MachineFoundAdd(models.TransientModel):
    _name = "machine.found.add"
    _description = "Add listed signals to a machine"

    machine_id = fields.Many2one("machine.machine", "Machine", required=True)
    found_ids = fields.Many2many("machine.found", string="Signals")

    def action_add(self):
        self.ensure_one()
        rows = self.found_ids.filtered(lambda f: not f.added)
        self.env["machine.signal"].create([{
            "name": row.name.split(" / ")[-1][:60], "machine_id": self.machine_id.id, "connection_id": row.connection_id.id,
            "address": row.address, "data_type": "auto"} for row in rows])
        rows.sudo().write({"added": True})
        return {
            "type": "ir.actions.act_window", "name": self.machine_id.name, "res_model": "machine.machine", "view_mode": "form", "res_id": self.machine_id.id,
        }
