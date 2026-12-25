# -*- coding: utf-8 -*-
"""Machines, and the engine that turns readings into status, stops, history, counts and alarms."""
import logging
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from .machine_signal import COUNTERS, SWITCHES

_logger = logging.getLogger(__name__)

STATES = [("none", "No status signal"), ("running", "Running"), ("stopped", "Stopped"), ("fault", "Fault"), ("offline", "No contact")]
HOLD = timedelta(minutes=10)  # a value stands for the time until the next one, at most this long
EPOCH = fields.Datetime.to_datetime("2000-01-01 00:00:00")


def counted(before, value, highest=0):
    """Pieces made between two counter values. A counter may start again at its end, or be reset by hand."""
    if value >= before:
        return value - before
    if highest and before > highest / 2 > value:
        return highest - before + value + 1
    if value > before / 2:
        return 0.0  # a small step back is a correction, not a new start
    return value


class MachineMachine(models.Model):
    _name = "machine.machine"
    _description = "Machine"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _mail_post_access = "read"
    _order = "sequence, name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    workcenter_id = fields.Many2one("mrp.workcenter", "Work Center", help="Pieces are counted for the work order that runs here, and stops with a reason are added to its lost time.")
    equipment_id = fields.Many2one("maintenance.equipment", "Equipment", help="Used for maintenance requests.")
    signal_ids = fields.One2many("machine.signal", "machine_id", string="Signals")
    log_downtime = fields.Boolean("Add Stops to Work Center", default=True, help="A stop with a reason becomes lost time of the work center, so Odoo's own OEE report includes it.")
    min_stop_minutes = fields.Float("Ask for a Reason After (minutes)", default=5.0, digits=(6, 1), help="Shorter stops are recorded but need no reason.")
    note = fields.Html("Notes")

    state = fields.Selection(STATES, "Status", default="none", readonly=True, copy=False, index=True)
    state_since = fields.Datetime("Since", readonly=True, copy=False)
    state_text = fields.Char("For", compute="_compute_state_text")
    good_today = fields.Float("Good Today", compute="_compute_today", digits=(16, 0))
    reject_today = fields.Float("Rejected Today", compute="_compute_today", digits=(16, 0))
    run_share = fields.Float("Running, Last 24 Hours (%)", compute="_compute_today", digits=(5, 1))
    alarm_count = fields.Integer("Open Alarms", compute="_compute_today")
    reason_count = fields.Integer("Stops Without a Reason", compute="_compute_today")
    values_text = fields.Char("Measurements", compute="_compute_values_text")

    # ------------------------------------------------------------------ display
    @api.depends("state_since")
    def _compute_state_text(self):
        now = fields.Datetime.now()
        for machine in self:
            minutes = int((now - machine.state_since).total_seconds() // 60) if machine.state_since else -1
            if minutes < 0:
                machine.state_text = False
            elif minutes < 60:
                machine.state_text = self.env._("%s min", minutes)
            elif minutes < 2880:
                machine.state_text = self.env._("%(hours)s h %(minutes)s min", hours=minutes // 60, minutes=minutes % 60)
            else:
                machine.state_text = self.env._("%s days", minutes // 1440)

    def _compute_today(self):
        now = fields.Datetime.now()
        begin = now - timedelta(hours=24)
        for machine in self:
            counts = self.env["machine.count"].search([("machine_id", "=", machine.id), ("date", "=", machine._day(now))])
            machine.good_today, machine.reject_today = sum(counts.mapped("good")), sum(counts.mapped("reject"))
            seconds = defaultdict(float)
            for period in self.env["machine.period"].search([("machine_id", "=", machine.id), ("start", "<", now), "|", ("end", "=", False), ("end", ">", begin)]):
                seconds[period.state] += ((period.end or now) - max(period.start, begin)).total_seconds()
            known = seconds["running"] + seconds["stopped"] + seconds["fault"]
            machine.run_share = 100 * seconds["running"] / known if known else 0.0
            machine.alarm_count = self.env["machine.alarm"].search_count([("machine_id", "=", machine.id), ("state", "=", "open")])
            machine.reason_count = self.env["machine.period"].search_count([("machine_id", "=", machine.id), ("needs_reason", "=", True)])

    @api.depends("signal_ids.last_value", "signal_ids.last_time")
    def _compute_values_text(self):
        for machine in self:
            shown = machine.signal_ids.filtered(lambda s: s.role == "measure" and s.last_time)[:3]
            machine.values_text = "  •  ".join("%s %s" % (s.name, s.display_value) for s in shown)

    def _day(self, moment):
        """The calendar day in the company's time zone."""
        self.ensure_one()
        zone = self.company_id.partner_id.tz or getattr(self.company_id.resource_calendar_id, "tz", False) or "UTC"
        return fields.Datetime.context_timestamp(self.with_context(tz=zone), moment).date()

    @api.constrains("workcenter_id", "equipment_id", "company_id")
    def _check_same_company(self):
        for machine in self:
            for other in (machine.workcenter_id, machine.equipment_id):
                if other.company_id and other.company_id != machine.company_id:
                    raise ValidationError(self.env._("%(name)s belongs to another company than the machine.", name=other.display_name))
            if machine.signal_ids.connection_id.company_id - machine.company_id:
                raise ValidationError(self.env._("The connections of this machine belong to another company."))

    def _open(self, model, name, view_mode="list,form", domain=(), **context):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": name, "res_model": model, "view_mode": view_mode,
            "domain": [("machine_id", "=", self.id), *domain], "context": dict({"default_machine_id": self.id}, **context),
        }

    def action_stops(self):
        return self._open("machine.period", self.env._("Stops"), "list,form,pivot,graph", [("state", "in", ("stopped", "fault"))])

    def action_alarms(self):
        return self._open("machine.alarm", self.env._("Alarms"))

    def action_counts(self):
        return self._open("machine.count", self.env._("Production Counts"), "list,form,pivot,graph")

    def action_readings(self):
        return self._open("machine.reading", self.env._("Readings"), "list,pivot,graph", search_default_today=1, search_default_measures=1, search_default_by_signal=1)

    # ------------------------------------------------------------------ engine
    def _process(self, rows):
        """Take readings of this machine, oldest first: (time, signal, value as sent or None when unreadable)."""
        self.ensure_one()
        self = self.with_company(self.company_id)
        signals = self.signal_ids
        now = {s.id: [s.last_value, s.last_time, s.last_ok] for s in signals}
        rules = defaultdict(list)
        for rule in signals.rule_ids.filtered("active"):
            rules[rule.signal_id.id].append(rule._start())
        buckets, pieces = {}, defaultdict(lambda: [0.0, 0.0, None, None])
        switches = signals.filtered(lambda s: s.role in SWITCHES)
        rows = [r for r in rows if not now[r[1].id][1] or r[0] >= now[r[1].id][1]]
        if not rows:
            return
        self._resume(rows[0][0])
        orders = self._running_orders()
        begun = min(orders.time_ids.mapped("date_start"), default=rows[0][0])  # pieces made before belong to no order

        i = 0
        while i < len(rows):
            moment, seen = rows[i][0], False
            while i < len(rows) and rows[i][0] == moment:
                _moment, signal, raw = rows[i]
                i += 1
                before, since, ok = now[signal.id]
                value = None if raw is None else raw * signal.scale + signal.offset
                if signal.keep_history:
                    if ok and since:
                        self._hold(buckets, signal, since, min(moment, since + HOLD), before)
                    if value is not None:
                        self._touch(buckets, signal, moment, value)
                if value is not None and since and signal.role in COUNTERS:
                    made = counted(before, value, signal.counter_max)
                    if made:
                        row = pieces[(self._day(moment), orders if orders and begun <= moment else orders.browse())]
                        row[COUNTERS.index(signal.role)] += made
                        row[2], row[3] = row[2] or moment, moment
                now[signal.id] = [before if value is None else value, moment, value is not None]
                for watch in rules[signal.id]:
                    watch.see(moment, value)
                seen = seen or signal in switches
            if seen:
                self._switch(self._state_from(switches, now), moment)

        for signal in signals:
            value, moment, ok = now[signal.id]
            if (signal.last_value, signal.last_time, signal.last_ok) != (value, moment, ok):
                signal.write({"last_value": value, "last_time": moment, "last_ok": ok})
        self._save_buckets(buckets)
        self._save_pieces(pieces)
        for watches in rules.values():
            for watch in watches:
                watch.save()

    @api.model
    def _state_from(self, switches, now):
        known = [s for s in switches if now[s.id][1]]
        if any(not now[s.id][2] for s in known):
            return "offline"
        if any(s.role == "fault" and s._is_true(now[s.id][0]) for s in known):
            return "fault"
        running = [s for s in known if s.role == "running"]
        if not running:
            return "none"
        return "running" if all(s._is_true(now[s.id][0]) for s in running) else "stopped"

    # -- status periods
    def _switch(self, state, moment):
        """Close the current period and start the next one."""
        if state == self.state and self.state_since:
            return
        Period = self.env["machine.period"]
        current = Period.search([("machine_id", "=", self.id), ("end", "=", False)], limit=1)
        if current:
            if current.start >= moment:
                current.unlink()
            else:
                current.write({"end": moment})
        if state != "none":
            last = Period.search([("machine_id", "=", self.id), ("end", "=", moment), ("state", "=", state)], limit=1)
            if last:  # the period in between had no length, so this one just goes on
                last.write({"end": False})
                moment = last.start
            else:
                Period.create({"machine_id": self.id, "state": state, "start": moment})
        self.write({"state": state, "state_since": moment})

    def _lose_contact(self):
        """The factory program is silent. Show it, but keep it open to correction: the readings may arrive later."""
        for machine in self:
            if machine.state in ("offline", "none"):
                continue
            seen = max((s.last_time for s in machine.signal_ids if s.role in SWITCHES and s.last_time), default=False)
            if seen:
                machine._switch("offline", max(seen, machine.state_since))
                self.env["machine.period"].search([("machine_id", "=", machine.id), ("end", "=", False)], limit=1).provisional = True

    def _resume(self, moment):
        """Readings arrive after a silence. If the program had kept them, the silence never happened."""
        Period = self.env["machine.period"]
        guess = Period.search([("machine_id", "=", self.id), ("end", "=", False), ("provisional", "=", True)], limit=1)
        if not guess:
            return
        before = Period.search([("machine_id", "=", self.id), ("end", "=", guess.start)], limit=1)
        guess.unlink()
        if before:
            before.write({"end": False})
            self.write({"state": before.state, "state_since": before.start})
        else:
            self.write({"state": "none", "state_since": False})

    # -- history
    @staticmethod
    def _bucket(signal, moment):
        size = int(signal.history_minutes) * 60
        return EPOCH + timedelta(seconds=(moment - EPOCH).total_seconds() // size * size)

    def _touch(self, buckets, signal, moment, value):
        row = buckets.setdefault((signal.id, self._bucket(signal, moment)), {"sum": 0.0, "seconds": 0.0, "min": value, "max": value, "last": value})
        row["min"], row["max"], row["last"] = min(row["min"], value), max(row["max"], value), value

    def _hold(self, buckets, signal, begin, end, value):
        """The value stood from begin to end; share that time between the readings it falls in."""
        while begin < end:
            start = self._bucket(signal, begin)
            stop = min(end, start + timedelta(minutes=int(signal.history_minutes)))
            self._touch(buckets, signal, begin, value)
            row, seconds = buckets[(signal.id, start)], (stop - begin).total_seconds()
            row["sum"] += value * seconds
            row["seconds"] += seconds
            begin = stop

    def _save_buckets(self, buckets):
        if not buckets:
            return
        Reading = self.env["machine.reading"]
        starts = [key[1] for key in buckets]
        old = {(r.signal_id.id, r.start): r for r in Reading.search([
            ("signal_id", "in", list({key[0] for key in buckets})), ("start", ">=", min(starts)), ("start", "<=", max(starts))])}
        new = []
        for (signal_id, start), row in buckets.items():
            record = old.get((signal_id, start))
            if record:
                row["sum"] += record.value_avg * record.seconds
                row["seconds"] += record.seconds
                row["min"], row["max"] = min(row["min"], record.value_min), max(row["max"], record.value_max)
            values = {
                "value_avg": row["sum"] / row["seconds"] if row["seconds"] else row["last"], "seconds": row["seconds"],
                "value_min": row["min"], "value_max": row["max"], "value_last": row["last"]}
            if record:
                record.write(values)
            else:
                new.append(dict(values, signal_id=signal_id, start=start))
        Reading.create(new)

    # -- pieces
    def _running_orders(self):
        """The one work order in progress at this work center. With several, a person decides."""
        orders = self.env["mrp.workorder"]
        if self.workcenter_id:
            orders = orders.search([("workcenter_id", "=", self.workcenter_id.id), ("state", "=", "progress")], limit=2)
        return orders if len(orders) == 1 else orders.browse()

    def _save_pieces(self, pieces):
        Count = self.env["machine.count"]
        for (day, order), (good, reject, first, last) in pieces.items():
            row = Count.search([("machine_id", "=", self.id), ("date", "=", day), ("workorder_id", "=", order.id), ("state", "=", "new")], limit=1)
            if row:
                row.write({"good": row.good + good, "reject": row.reject + reject, "last_time": last})
            else:
                Count.create({"machine_id": self.id, "date": day, "workorder_id": order.id, "good": good, "reject": reject, "first_time": first, "last_time": last})


class MachineGatewayEngine(models.Model):
    _inherit = "machine.gateway"

    def _take(self, rows):
        """Sort readings by machine and hand them over. rows: (signal id, time, value or None)"""
        self.ensure_one()
        signals = {s.id: s for s in self.connection_ids.signal_ids}
        by_machine = defaultdict(list)
        for signal_id, moment, value in rows:
            signal = signals.get(signal_id)
            if signal:
                by_machine[signal.machine_id].append((moment.replace(microsecond=0), signal, value))
        for machine, items in by_machine.items():
            items.sort(key=lambda r: (r[0], r[1].id))
            machine._process(items)
