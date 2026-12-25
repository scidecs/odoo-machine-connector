# -*- coding: utf-8 -*-
import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)
SEVERITY = [("info", "Notice"), ("warning", "Warning"), ("critical", "Critical")]


class MachineRule(models.Model):
    _name = "machine.rule"
    _description = "Alarm and Maintenance Rule"
    _order = "machine_id, name"

    name = fields.Char(required=True, help="Shown as the title of the alarm, for example: Bearing too hot")
    active = fields.Boolean(default=True)
    signal_id = fields.Many2one("machine.signal", "Signal", required=True, ondelete="cascade", index=True)
    machine_id = fields.Many2one(related="signal_id.machine_id", store=True, index=True)
    company_id = fields.Many2one(related="signal_id.company_id", store=True, index=True)
    uom = fields.Char(related="signal_id.uom")
    kind = fields.Selection([
        ("above", "is above"), ("below", "is below"), ("equal", "is exactly"), ("every", "has grown by"),
    ], "When the Value", required=True, default="above")
    limit = fields.Float("Limit", required=True, digits=(16, 4))
    minutes = fields.Float("For at Least (minutes)", digits=(6, 1), help="0 means at once.")
    margin = fields.Float("Ends After Falling Back By", digits=(16, 4), help="Stops the alarm from starting and ending again and again around the limit.")
    next_at = fields.Float("Next At", digits=(16, 2), copy=False, help="For running hours, energy or cycle counters: the value at which the rule fires next. Set by itself at the first reading; change it to match your last service.")
    severity = fields.Selection(SEVERITY, required=True, default="warning")
    user_id = fields.Many2one("res.users", "Notify", help="Gets a to-do in Odoo, and an email if their Odoo account is set to email.")
    instructions = fields.Text("What to Do")
    make_request = fields.Boolean("Create Maintenance Request")
    maintenance_type = fields.Selection([("corrective", "Corrective"), ("preventive", "Preventive")], default="corrective")
    request_id = fields.Many2one("maintenance.request", "Last Maintenance Request", readonly=True, copy=False, ondelete="set null")
    pending_since = fields.Datetime(readonly=True, copy=False)
    alarm_ids = fields.One2many("machine.alarm", "rule_id")
    summary = fields.Char("Rule", compute="_compute_summary")

    @api.depends("kind", "limit", "minutes", "uom", "signal_id.name")
    def _compute_summary(self):
        words = dict(self._fields["kind"]._description_selection(self.env))
        for rule in self:
            if rule.kind == "every":
                rule.summary = self.env._("%(signal)s: every %(limit)g %(unit)s", signal=rule.signal_id.name or "", limit=rule.limit, unit=rule.uom or "").strip()
                continue
            text = "%s %s %g %s" % (rule.signal_id.name or "", words.get(rule.kind, ""), rule.limit, rule.uom or "")
            rule.summary = self.env._("%(rule)s for %(minutes)g minutes", rule=text.strip(), minutes=rule.minutes) if rule.minutes else text.strip()

    @api.constrains("kind", "limit", "minutes", "margin")
    def _check_numbers(self):
        for rule in self:
            if rule.minutes < 0 or rule.margin < 0:
                raise ValidationError(self.env._("Minutes and margin can't be negative."))
            if rule.kind == "every" and rule.limit <= 0:
                raise ValidationError(self.env._("Enter how much the value grows between two services, for example 500."))

    def write(self, vals):
        if {"signal_id", "kind", "limit"} & set(vals):
            vals = dict({"pending_since": False}, **vals)
            if "next_at" not in vals:
                vals["next_at"] = 0
        return super().write(vals)

    def _start(self):
        return Watch(self)

    # ------------------------------------------------------------------ results
    def _raise_alarm(self, moment, value):
        self.ensure_one()
        alarm = self.env["machine.alarm"].create({
            "rule_id": self.id, "name": self.name, "signal_id": self.signal_id.id, "machine_id": self.machine_id.id, "severity": self.severity,
            "start": moment, "value": value, "peak": value, "instructions": self.instructions,
            "end": moment if self.kind == "every" else False})
        try:
            with self.env.cr.savepoint():
                self._follow_up(alarm)
        except Exception:  # a missing maintenance team or a full mailbox must not stop the readings
            _logger.warning("Follow-up of machine alarm %s failed", alarm.id, exc_info=True)
            alarm.message_post(body=self.env._("The to-do or maintenance request couldn't be created. Please check the rule."))
        return alarm

    @staticmethod
    def _closed(request):
        """Odoo 20 has a status on the request; before, the stage tells whether it is finished."""
        if "done" in request.stage_id._fields:
            return request.stage_id.done or request.archive
        return request.state in ("done", "cancelled")

    def _follow_up(self, alarm):
        text = "%s: %s" % (self.machine_id.name, self.name)
        if self.make_request:
            request = self.request_id
            if not request or self._closed(request):
                request = self.env["maintenance.request"].with_company(self.company_id).create({
                    "name": text, "equipment_id": self.machine_id.equipment_id.id, "maintenance_type": self.maintenance_type or "corrective",
                    "company_id": self.company_id.id, "description": self.instructions or False})
                self.request_id = request
            alarm.request_id = request
        if self.user_id:
            alarm.activity_schedule("mail.mail_activity_data_warning", user_id=self.user_id.id, summary=text, note=self.instructions or "")


class Watch:
    """Follows one rule through a series of readings and saves the result once at the end."""

    def __init__(self, rule):
        self.rule, self.pending, self.next_at = rule, rule.pending_since, rule.next_at
        self.alarm = rule.env["machine.alarm"].search([("rule_id", "=", rule.id), ("end", "=", False)], limit=1)
        self.peak = self.alarm.peak

    def see(self, moment, value):
        rule = self.rule
        if value is None:  # unknown isn't the same as over the limit
            self.pending = False
            return
        if rule.kind == "every":
            if not self.next_at:
                self.next_at = value + rule.limit
            elif value >= self.next_at:
                rule._raise_alarm(moment, value)
                self.next_at += rule.limit * (int((value - self.next_at) / rule.limit) + 1)
            return
        side = -1 if rule.kind == "below" else 1
        hit = abs(value - rule.limit) < 1e-9 if rule.kind == "equal" else (value - rule.limit) * side > 0
        if self.alarm:
            if hit or (rule.kind != "equal" and (value - rule.limit) * side > -rule.margin and rule.margin):
                if (value - self.peak) * side > 0:
                    self.peak = value
            else:
                self.save_peak()
                self.alarm._finish(moment)
                self.alarm, self.pending = self.alarm.browse(), False
        elif not hit:
            self.pending = False
        else:
            self.pending = self.pending or moment
            if moment - self.pending >= timedelta(minutes=rule.minutes):
                self.alarm = rule._raise_alarm(self.pending, value)
                self.peak = value

    def save_peak(self):
        if self.alarm and self.alarm.peak != self.peak:
            self.alarm.peak = self.peak

    def save(self):
        self.save_peak()
        if self.rule.pending_since != self.pending:
            self.rule.pending_since = self.pending
        if abs(self.rule.next_at - self.next_at) > 1e-6:
            self.rule.next_at = self.next_at


class MachineAlarm(models.Model):
    _name = "machine.alarm"
    _description = "Machine Alarm"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _mail_post_access = "read"
    _order = "start desc, id desc"

    name = fields.Char("Alarm", required=True, readonly=True)
    rule_id = fields.Many2one("machine.rule", "Rule", readonly=True, ondelete="set null", index=True)
    signal_id = fields.Many2one("machine.signal", "Signal", readonly=True, ondelete="set null")
    uom = fields.Char(related="signal_id.uom")
    machine_id = fields.Many2one("machine.machine", "Machine", required=True, readonly=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="machine_id.company_id", store=True, index=True)
    severity = fields.Selection(SEVERITY, required=True, default="warning", readonly=True)
    start = fields.Datetime(required=True, readonly=True, index=True)
    end = fields.Datetime(readonly=True)
    minutes = fields.Float(compute="_compute_minutes", store=True, digits=(16, 1))
    value = fields.Float("Value at Start", readonly=True, digits=(16, 2))
    peak = fields.Float("Extreme Value", readonly=True, digits=(16, 2))
    instructions = fields.Text("What to Do", readonly=True)
    seen_by = fields.Many2one("res.users", "Acknowledged By", readonly=True)
    seen_at = fields.Datetime("Acknowledged On", readonly=True)
    state = fields.Selection([("open", "Open"), ("seen", "Acknowledged"), ("ended", "Ended")], "Status", compute="_compute_state", store=True, index=True)
    request_id = fields.Many2one("maintenance.request", "Maintenance Request", readonly=True, ondelete="set null")

    @api.depends("end", "seen_by")
    def _compute_state(self):
        for alarm in self:
            alarm.state = "seen" if alarm.seen_by else "ended" if alarm.end else "open"

    @api.depends("start", "end")
    def _compute_minutes(self):
        for alarm in self:
            alarm.minutes = (alarm.end - alarm.start).total_seconds() / 60 if alarm.end else 0.0

    def _finish(self, moment):
        self.write({"end": moment})

    def action_acknowledge(self):
        self.read(["name"])  # anyone who may see the alarm may acknowledge it
        todo = self.filtered(lambda a: not a.seen_by).sudo()
        todo.write({"seen_by": self.env.uid, "seen_at": fields.Datetime.now()})
        todo.activity_ids.action_feedback(feedback=self.env._("Acknowledged by %s", self.env.user.name))
        return True
