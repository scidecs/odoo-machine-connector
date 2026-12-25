# -*- coding: utf-8 -*-
import hashlib
import json
import math
import secrets
from datetime import datetime, timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from .compat import check_write

ONLINE = timedelta(minutes=2)
MAX_ROWS = 5000


def number(value):
    """A finite number, or None for anything else that may arrive."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def utc(timestamp):
    """Seconds since 1970 as the naive UTC date Odoo stores."""
    return datetime(1970, 1, 1) + timedelta(seconds=timestamp)


class MachineGateway(models.Model):
    _name = "machine.gateway"
    _description = "Factory Program"
    _order = "name"

    name = fields.Char(required=True, help="For example the plant or hall where the program runs.")
    active = fields.Boolean(default=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    user_id = fields.Many2one("res.users", string="Responsible", default=lambda self: self.env.user,
                              help="Gets a to-do when the program stops sending.")
    alert_minutes = fields.Integer("Alert After (minutes)", default=15, help="Minutes without contact before the responsible person gets a to-do. 0 turns it off.")
    send_seconds = fields.Integer("Send Every (seconds)", default=5)
    keep_days = fields.Integer("Keep Readings (days)", default=90, help="Older readings are deleted every day. Stops, alarms and production counts stay. 0 keeps everything.")
    is_sample = fields.Boolean("Sample Data", readonly=True)
    connection_ids = fields.One2many("machine.connection", "gateway_id", string="Connections")

    key_hash = fields.Char(readonly=True, copy=False, groups="base.group_no_one")
    key_hint = fields.Char("Access Key", readonly=True, copy=False)
    last_seen = fields.Datetime("Last Contact", readonly=True, copy=False)
    program_version = fields.Char("Program Version", readonly=True, copy=False)
    computer = fields.Char(readonly=True, copy=False)
    waiting = fields.Integer("Readings Waiting", readonly=True, copy=False, help="Readings on the factory PC that Odoo hasn't received yet.")
    clock_offset = fields.Integer("Clock Difference (seconds)", readonly=True, copy=False)
    clock_note = fields.Char(compute="_compute_status")
    status = fields.Selection([("new", "Not connected yet"), ("online", "Online"), ("offline", "Offline")], compute="_compute_status")
    queue_uid = fields.Char(readonly=True, copy=False)
    queue_last = fields.Float(readonly=True, copy=False, digits=(16, 0))
    alert_open = fields.Boolean(readonly=True, copy=False)

    @api.depends("last_seen", "clock_offset")
    def _compute_status(self):
        now = fields.Datetime.now()
        for gateway in self:
            seen = gateway.last_seen
            gateway.status = "new" if not seen else "online" if now - seen <= ONLINE else "offline"
            minutes = round(abs(gateway.clock_offset or 0) / 60)
            gateway.clock_note = minutes and self.env._(
                "The clock of the factory PC is %s minutes off. Readings are corrected, but please set the clock.", minutes) or False

    # ------------------------------------------------------------------ access key
    def action_new_key(self):
        """Make a new key. Only its fingerprint is stored, so it is shown this one time."""
        self.ensure_one()
        check_write(self)
        key = secrets.token_urlsafe(32)
        self.sudo().write({"key_hash": hashlib.sha256(key.encode()).hexdigest(), "key_hint": "…" + key[-4:]})
        return {
            "type": "ir.actions.act_window", "name": self.env._("Access Key"), "res_model": "machine.gateway.key",
            "view_mode": "form", "target": "new", "context": {"default_key": key},
        }

    def action_download(self):
        self.ensure_one()
        return {"type": "ir.actions.act_url", "url": "/scidecs_machine/program/%d" % self.id, "target": "self"}

    @api.model
    def _by_key(self, key):
        if not isinstance(key, str) or not 30 <= len(key) <= 100:
            return self.browse()
        return self.sudo().search([("key_hash", "=", hashlib.sha256(key.encode()).hexdigest()), ("is_sample", "=", False)], limit=1)

    # ------------------------------------------------------------------ settings for the program
    def _program_settings(self):
        self.ensure_one()
        data = {
            "name": self.name, "send": min(max(self.send_seconds or 5, 1), 60),
            "connections": [c._program_settings() for c in self.connection_ids.filtered("active").sorted("id")],
        }
        data["hash"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
        return data

    # ------------------------------------------------------------------ offline
    @api.model
    def _cron_watch(self):
        """Every minute: sample machines, machines without contact, and the to-do for the responsible person."""
        self.env["machine.gateway"].search([("is_sample", "=", True)])._sample_feed()
        now = fields.Datetime.now()
        for gateway in self.search([("last_seen", "!=", False), ("last_seen", "<", now - ONLINE), ("is_sample", "=", False)]):
            # Skip it if the program is delivering at this very moment
            self.env.cr.execute("SELECT id FROM machine_gateway WHERE id = %s FOR UPDATE SKIP LOCKED", (gateway.id,))
            if not self.env.cr.fetchone():
                continue
            gateway.connection_ids.signal_ids.machine_id._lose_contact()
            limit = gateway.alert_minutes
            if limit and not gateway.alert_open and gateway.user_id and now - gateway.last_seen >= timedelta(minutes=limit):
                gateway.alert_open = True
                gateway._alert()

    def _alert(self):
        self.ensure_one()
        machine = self.connection_ids.signal_ids.machine_id[:1]
        if machine:
            machine.activity_schedule(
                "mail.mail_activity_data_warning", user_id=self.user_id.id,
                summary=self.env._("No contact with factory program %s", self.name),
                note=self.env._("Check that the PC is on, connected to the internet, and that the program runs."))

    @api.model
    def _cron_clean(self):
        for gateway in self.with_context(active_test=False).search([("keep_days", ">", 0)]):
            limit = fields.Datetime.now() - timedelta(days=gateway.keep_days)
            old = self.env["machine.reading"].search([("signal_id.connection_id.gateway_id", "=", gateway.id), ("start", "<", limit)], limit=50000)
            for i in range(0, len(old), 5000):
                old[i:i + 5000].unlink()

    @api.constrains("alert_minutes", "send_seconds", "keep_days")
    def _check_numbers(self):
        if any(g.alert_minutes < 0 or g.keep_days < 0 or not 1 <= g.send_seconds <= 60 for g in self):
            raise ValidationError(self.env._("Enter 1 to 60 seconds for sending, and no negative minutes or days."))


class MachineGatewayKey(models.TransientModel):
    _name = "machine.gateway.key"
    _description = "Show a new access key once"

    key = fields.Char("Access Key", readonly=True)


class MachineGatewayReceive(models.Model):
    _inherit = "machine.gateway"

    def _receive(self, data):
        """Store one message of the factory program. The same message twice changes nothing."""
        self.ensure_one()
        # One message at a time for each program, in the order they arrive
        self.env.cr.execute("SELECT queue_uid, queue_last FROM machine_gateway WHERE id = %s FOR UPDATE", (self.id,))
        uid, last = self.env.cr.fetchone()
        now = fields.Datetime.now()
        sent_at = number(data.get("sent_at"))
        offset = round((now - utc(sent_at)).total_seconds()) if sent_at and abs(sent_at) < 1e11 else 0
        if abs(offset - (self.clock_offset or 0)) <= 5:
            offset = self.clock_offset or 0  # the same difference, so readings keep their order
        shift = timedelta(seconds=offset) if abs(offset) > 30 else timedelta(0)  # a wrong clock on the factory PC
        queue = str(data.get("queue") or "")[:64]
        last = float(last or 0) if uid == queue else 0
        oldest = now - timedelta(days=self.keep_days or 3650)
        rows, top, readings = [], last, data.get("readings")
        for row in (readings if isinstance(readings, list) else [])[:MAX_ROWS]:
            if not isinstance(row, list) or len(row) != 4 or number(row[0]) is None or number(row[2]) is None or abs(row[2]) > 1e11:
                continue
            if row[0] <= last:
                continue
            top = max(top, row[0])
            moment = min(utc(row[2]) + shift, now)
            if moment >= oldest and isinstance(row[1], int):
                rows.append((row[1], moment, number(row[3])))
        if rows:
            self._take(rows)
        values = {
            "last_seen": now, "queue_uid": queue, "queue_last": top, "clock_offset": offset, "alert_open": False,
            "waiting": max(int(number(data.get("waiting")) or 0) - len(readings if isinstance(readings, list) else []), 0),
            "program_version": str(data.get("version") or "")[:20], "computer": str(data.get("computer") or "")[:60]}
        if self.alert_open:
            kind = self.env.ref("mail.mail_activity_data_warning")
            self.connection_ids.signal_ids.machine_id.activity_ids.filtered(
                lambda a: a.automated and a.activity_type_id == kind).action_feedback(feedback=self.env._("The factory program is in contact again."))
        self.write(values)
        self._receive_problems(data.get("connections"), now)
        return {"ok": True, "config": self._program_settings()["hash"], "find": self.connection_ids.filtered("find_requested").ids}

    def _receive_problems(self, connections, now):
        mine = {c.id: c for c in self.connection_ids}
        for item in connections if isinstance(connections, list) else []:
            connection = mine.get(item.get("id")) if isinstance(item, dict) else None
            if not connection:
                continue
            error = str(item.get("error") or "")[:300]
            values = {"status": "error" if error else "ok", "error": error or False}
            if not error:
                values["last_ok"] = now
            connection.write(values)
            problems = item.get("signals") if isinstance(item.get("signals"), dict) else {}
            for signal in connection.signal_ids:
                problem = False if error else str(problems.get(str(signal.id)) or "")[:300] or False
                if (signal.error or False) != problem:
                    signal.error = problem
