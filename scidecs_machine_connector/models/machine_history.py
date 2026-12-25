# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .compat import aggregator, check_write, sql_constraints
from .machine_machine import STATES

STOPS = ("stopped", "fault")


class MachinePeriod(models.Model):
    _name = "machine.period"
    _description = "Machine Status Period"
    _order = "start desc, id desc"
    _rec_name = "machine_id"

    machine_id = fields.Many2one("machine.machine", "Machine", required=True, ondelete="cascade", index=True, readonly=True)
    company_id = fields.Many2one(related="machine_id.company_id", store=True, index=True)
    workcenter_id = fields.Many2one(related="machine_id.workcenter_id", store=True)
    state = fields.Selection([s for s in STATES if s[0] != "none"], "Status", required=True, readonly=True, index=True)
    start = fields.Datetime(required=True, readonly=True, index=True)
    end = fields.Datetime(readonly=True, index=True)
    duration = fields.Float("Minutes", compute="_compute_duration", store=True, digits=(16, 1))
    reason_id = fields.Many2one("mrp.workcenter.productivity.loss", "Reason", ondelete="restrict", domain=[("loss_type", "in", ("availability", "performance", "quality"))])
    note = fields.Char()
    needs_reason = fields.Boolean(compute="_compute_needs_reason", store=True)
    productivity_id = fields.Many2one("mrp.workcenter.productivity", "Lost Time Entry", readonly=True, copy=False, ondelete="set null")
    provisional = fields.Boolean(readonly=True)

    @api.depends("start", "end")
    def _compute_duration(self):
        for period in self:
            period.duration = (period.end - period.start).total_seconds() / 60 if period.end and period.start else 0.0

    @api.depends("state", "end", "duration", "reason_id", "machine_id.min_stop_minutes")
    def _compute_needs_reason(self):
        for period in self:
            period.needs_reason = bool(period.state in STOPS and period.end and not period.reason_id and period.duration >= period.machine_id.min_stop_minutes)

    def write(self, vals):
        if not self.env.su and set(vals) - {"reason_id", "note"}:
            raise AccessError(self.env._("Only the reason and the note of a stop can be changed."))
        if vals.get("reason_id") and self.filtered(lambda p: p.state not in STOPS):
            raise UserError(self.env._("Only a stop or a fault can have a reason."))
        result = super().write(vals)
        if {"reason_id", "note", "end"} & set(vals):
            self.sudo()._sync_lost_time()
        return result

    def _sync_lost_time(self):
        """Keep one lost time entry of the work center in step with the stop."""
        for period in self:
            wanted = period.end and period.reason_id and period.machine_id.log_downtime and period.workcenter_id
            if not wanted:
                period.productivity_id.unlink()
                continue
            values = {"loss_id": period.reason_id.id, "date_start": period.start, "date_end": period.end,
                      "description": " - ".join(t for t in (period.machine_id.name, period.note) if t)}
            if period.productivity_id:
                period.productivity_id.write(values)
            else:
                company = period.workcenter_id.company_id or period.company_id
                period.productivity_id = self.env["mrp.workcenter.productivity"].with_company(company).create(
                    dict(values, workcenter_id=period.workcenter_id.id, company_id=company.id, user_id=self.env.uid))

    @api.ondelete(at_uninstall=False)
    def _remove_lost_time(self):
        self.sudo().productivity_id.unlink()


class MachineReading(models.Model):
    _name = "machine.reading"
    _description = "Machine Reading"
    _order = "start desc, id desc"
    _rec_name = "signal_id"

    signal_id = fields.Many2one("machine.signal", "Signal", required=True, ondelete="cascade", readonly=True)
    machine_id = fields.Many2one(related="signal_id.machine_id", store=True, index=True)
    company_id = fields.Many2one(related="signal_id.company_id", store=True)
    role = fields.Selection(related="signal_id.role", store=True)
    uom = fields.Char(related="signal_id.uom")
    start = fields.Datetime("Time", required=True, readonly=True, index=True)
    value_avg = fields.Float("Average", readonly=True, digits=(16, 4), **aggregator("avg"))
    value_min = fields.Float("Lowest", readonly=True, digits=(16, 4), **aggregator("min"))
    value_max = fields.Float("Highest", readonly=True, digits=(16, 4), **aggregator("max"))
    value_last = fields.Float("Last", readonly=True, digits=(16, 4), **aggregator("max"))
    seconds = fields.Float("Seconds Covered", readonly=True, digits=(16, 0))

    sql_constraints(locals(), ("signal_start_unique", "UNIQUE(signal_id, start)", "There is already a reading of this signal at this time."))


class MachineCount(models.Model):
    _name = "machine.count"
    _description = "Machine Production Count"
    _order = "date desc, id desc"
    _rec_name = "machine_id"

    machine_id = fields.Many2one("machine.machine", "Machine", required=True, ondelete="cascade", index=True, readonly=True)
    company_id = fields.Many2one(related="machine_id.company_id", store=True, index=True)
    date = fields.Date(required=True, readonly=True, index=True)
    first_time = fields.Datetime("From", readonly=True)
    last_time = fields.Datetime("To", readonly=True)
    workorder_id = fields.Many2one("mrp.workorder", "Work Order", ondelete="set null", index=True)
    production_id = fields.Many2one(related="workorder_id.production_id", store=True, string="Manufacturing Order")
    product_id = fields.Many2one(related="workorder_id.production_id.product_id", store=True, string="Product")
    good = fields.Float(readonly=True, digits=(16, 0))
    reject = fields.Float("Rejected", readonly=True, digits=(16, 0))
    state = fields.Selection([("new", "To confirm"), ("done", "Confirmed")], "Status", default="new", readonly=True, required=True, copy=False)
    confirmed_by = fields.Many2one("res.users", readonly=True, copy=False)
    confirmed_at = fields.Datetime("Confirmed On", readonly=True, copy=False)

    def write(self, vals):
        if not self.env.su:
            if set(vals) - {"workorder_id"}:
                raise AccessError(self.env._("Machine counts can't be changed. You can only choose the work order."))
            if self.filtered(lambda c: c.state == "done"):
                raise UserError(self.env._("This count is confirmed already."))
        return super().write(vals)

    def action_confirm(self):
        """Put the good pieces counted so far on the manufacturing order. Closing the order stays with the user."""
        check_write(self)
        rows = self.filtered(lambda c: c.state == "new")
        if not rows:
            raise UserError(self.env._("These counts are confirmed already."))
        if rows.filtered(lambda c: not c.workorder_id):
            raise UserError(self.env._("Choose the work order first."))
        for order in rows.workorder_id:
            if order.state in ("done", "cancel"):
                raise UserError(self.env._("Work order %s is closed already.", order.display_name))
            if order.production_id.product_id.tracking == "serial":
                raise UserError(self.env._("%s has serial numbers. Enter them in the manufacturing order; a machine count isn't enough.", order.production_id.product_id.display_name))
            mine = rows.filtered(lambda c, o=order: c.workorder_id == o)
            before = self.sudo().search([("workorder_id", "=", order.id), ("state", "=", "done")])
            total = sum((before | mine).mapped("good"))
            if total <= 0:
                raise UserError(self.env._("There are no good pieces to confirm."))
            order.qty_producing = total  # with the user's own rights in Manufacturing
        rows.sudo().write({"state": "done", "confirmed_by": self.env.uid, "confirmed_at": fields.Datetime.now()})
        return True
