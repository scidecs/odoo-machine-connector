# -*- coding: utf-8 -*-
import re

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from ..factory import addressing, simulator
from .machine_connection import MODBUS

SWITCHES = ("running", "fault")
COUNTERS = ("good", "reject")


class MachineSignal(models.Model):
    _name = "machine.signal"
    _description = "Machine Signal"
    _order = "machine_id, sequence, id"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    machine_id = fields.Many2one("machine.machine", "Machine", required=True, ondelete="cascade", index=True)
    connection_id = fields.Many2one("machine.connection", "Connection", required=True, ondelete="cascade", index=True)
    protocol = fields.Selection(related="connection_id.protocol")
    company_id = fields.Many2one(related="machine_id.company_id", store=True, index=True)
    address = fields.Char(required=True, help="Modbus: the number from the manual, such as 40001, or holding:0. One bit of a register: 40001.3\n"
                          "Siemens S7: DB10.DBW4, DB10.DBD8, DB10.DBX0.3, M10.2 or IW64\n"
                          "Allen-Bradley: the tag name, such as Line1_Speed, Counts[3] or Program:MainProgram.Speed. SLC 500 and MicroLogix: N7:0, F8:2, B3:1/4 or C5:0.ACC\n"
                          "OPC UA: the node ID, such as ns=2;s=Line1.Temperature\nMQTT: the topic, such as plant/line1/speed. Inside a JSON message: plant/line1/state#motor.speed\nSimulator: 1.running, 1.good, 1.temperature")
    unit = fields.Integer("Device Number", help="Only if it differs from the connection, for several devices on one line.")
    data_type = fields.Selection([
        ("auto", "Automatic"), ("bool", "On/off"), ("int16", "16-bit, signed"), ("uint16", "16-bit, unsigned"), ("int32", "32-bit, signed"),
        ("uint32", "32-bit, unsigned"), ("float32", "32-bit, decimal"), ("int64", "64-bit, signed"), ("uint64", "64-bit, unsigned"), ("float64", "64-bit, decimal"),
    ], "Number Format", default="auto", required=True, help="Modbus: the manual of the device names it. Automatic means 16-bit, unsigned.\n"
        "Siemens S7: INT is 16-bit signed, WORD 16-bit unsigned, DINT 32-bit signed, REAL 32-bit decimal, LREAL 64-bit decimal. Automatic works for bits, bytes and INT.")
    role = fields.Selection([
        ("measure", "Measurement"), ("running", "Running"), ("fault", "Fault"), ("good", "Good pieces counter"), ("reject", "Rejected pieces counter"),
    ], "Used As", required=True, default="measure")
    true_when = fields.Selection([
        ("nonzero", "The value is not 0"), ("zero", "The value is 0"), ("above", "The value is above"), ("values", "The value is one of"),
    ], "Yes When", default="nonzero", required=True)
    true_above = fields.Float("Above", digits=(16, 4))
    true_values = fields.Char("Values", help="Separated by commas, for example 2, 3")
    scale = fields.Float("Multiply By", default=1.0, digits=(16, 6), help="For example 0.1 if the PLC sends 215 for 21.5.")
    offset = fields.Float("Then Add", digits=(16, 4))
    uom = fields.Char("Unit", help="For example °C, bar, kWh")
    deadband = fields.Float("Ignore Changes Below", digits=(16, 4), help="Smaller changes are not sent at once. The value is still sent once a minute.")
    counter_max = fields.Float("Counter Ends At", digits=(16, 0), help="Highest value before the counter starts again, for example 65535. Leave 0 if it only starts again when someone resets it.")
    keep_history = fields.Boolean("Keep History", default=True)
    history_minutes = fields.Selection([("1", "1 minute"), ("5", "5 minutes"), ("15", "15 minutes"), ("60", "1 hour")], "One Reading Per", default="5", required=True)

    last_value = fields.Float("Value", readonly=True, copy=False, digits=(16, 4))
    last_time = fields.Datetime("Read At", readonly=True, copy=False)
    last_ok = fields.Boolean("Readable", readonly=True, copy=False)
    display_value = fields.Char("Current Value", compute="_compute_display_value")
    error = fields.Char("Problem", readonly=True, copy=False)
    rule_ids = fields.One2many("machine.rule", "signal_id", string="Rules")

    @api.depends("last_value", "last_time", "last_ok", "uom", "role", "true_when", "true_above", "true_values")
    def _compute_display_value(self):
        for signal in self:
            if not signal.last_time:
                signal.display_value = ""
            elif not signal.last_ok:
                signal.display_value = self.env._("Not readable")
            elif signal.role in SWITCHES:
                signal.display_value = self.env._("Yes") if signal._is_true(signal.last_value) else self.env._("No")
            else:
                text = "{:,.3f}".format(signal.last_value).rstrip("0").rstrip(".")
                signal.display_value = "%s %s" % (text, signal.uom) if signal.uom else text

    def _numbers(self):
        return [float(v) for v in re.split(r"[,;\s]+", (self.true_values or "").strip()) if v]

    def _is_true(self, value):
        if self.true_when == "zero":
            return value == 0
        if self.true_when == "above":
            return value > self.true_above
        if self.true_when == "values":
            return value in self._numbers()
        return value != 0

    @api.constrains("address", "connection_id", "data_type")
    def _check_address(self):
        for signal in self:
            address, protocol = (signal.address or "").strip(), signal.connection_id.protocol
            if protocol in MODBUS:
                try:
                    addressing.parse(address)
                except ValueError as error:
                    raise ValidationError("%s: %s" % (signal.name, error)) from error
            elif protocol == "s7":
                try:
                    addressing.s7_code(addressing.parse_s7(address)[4], signal.data_type)
                except ValueError as error:
                    raise ValidationError("%s: %s" % (signal.name, error)) from error
            elif protocol == "ab":
                try:
                    (addressing.parse_slc if signal.connection_id.ab_controller == "slc" else addressing.parse_logix)(address)
                except ValueError as error:
                    raise ValidationError("%s: %s" % (signal.name, error)) from error
            elif protocol == "mqtt":
                try:
                    addressing.parse_mqtt(address)
                except ValueError as error:
                    raise ValidationError("%s: %s" % (signal.name, error)) from error
            elif protocol == "opcua" and not re.fullmatch(r"(ns=\d+;)?[isgb]=.+", address):
                raise ValidationError(self.env._("%s: an OPC UA node ID looks like ns=2;s=Line1.Temperature", signal.name))
            elif protocol == "simulator" and simulator.value(address, 0) is None:
                raise ValidationError(self.env._("%s: use a simulated signal such as 1.running, 1.good or 1.temperature", signal.name))

    @api.constrains("scale", "true_when", "true_values", "deadband", "counter_max", "unit")
    def _check_numbers(self):
        for signal in self:
            if not signal.scale:
                raise ValidationError(self.env._("%s: Multiply By can't be 0.", signal.name))
            if signal.deadband < 0 or signal.counter_max < 0 or not 0 <= signal.unit <= 255:
                raise ValidationError(self.env._("%s: enter no negative numbers, and a device number up to 255.", signal.name))
            if signal.true_when == "values" and signal.role in SWITCHES:
                try:
                    numbers = signal._numbers()
                except ValueError:
                    numbers = []
                if not numbers:
                    raise ValidationError(self.env._("%s: list the values as numbers separated by commas, for example 2, 3", signal.name))

    @api.constrains("machine_id", "connection_id")
    def _check_same_company(self):
        for signal in self:
            if signal.machine_id.company_id != signal.connection_id.company_id:
                raise ValidationError(self.env._("%s: the machine and the connection belong to different companies.", signal.name))

    def write(self, vals):
        # The stored value was made with the old settings. Forget it, so a counter doesn't jump and count pieces that never were.
        if {"address", "connection_id", "data_type", "scale", "offset", "unit"} & set(vals):
            changed = self.filtered(lambda s: any((s[f].id if f == "connection_id" else s[f]) != vals[f] for f in vals if f in (
                "address", "connection_id", "data_type", "scale", "offset", "unit")))
            if changed:
                super(MachineSignal, changed).write({"last_time": False, "last_ok": False, "last_value": 0, "error": False})
                changed.rule_ids.sudo().write({"pending_since": False})
        return super().write(vals)

    def _program_settings(self):
        kind = "uint16" if self.data_type == "auto" and self.connection_id.protocol not in ("s7", "ab", "mqtt") else self.data_type
        data = {"id": self.id, "name": self.name, "address": self.address.strip(), "type": kind}
        if self.unit:
            data["unit"] = self.unit
        if self.deadband and self.role == "measure":
            data["deadband"] = round(self.deadband / abs(self.scale), 9)
        return data

    def action_readings(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": self.name, "res_model": "machine.reading", "view_mode": "graph,list",
            "domain": [("signal_id", "=", self.id)], "context": {"search_default_today": 1, "graph_measure": "value_avg"},
        }
