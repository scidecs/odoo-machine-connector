# -*- coding: utf-8 -*-
"""Sample machines: the simulator feeds the same engine as a real factory, so everything can be tried without a PLC."""
from datetime import timedelta

from odoo import api, fields, models

from ..factory import simulator
from .machine_gateway import utc

EPOCH = fields.Datetime.to_datetime("1970-01-01 00:00:00")
MACHINES = ("Filling Line 1", "CNC Lathe 2", "Packing Machine 3")
SIGNALS = [  # name, signal, role, unit
    ("Running", "running", "running", False), ("Fault", "fault", "fault", False), ("Good pieces", "good", "good", "pcs"),
    ("Rejected pieces", "reject", "reject", "pcs"), ("Motor temperature", "temperature", "measure", "°C"),
    ("Running hours", "hours", "measure", "h"), ("Energy", "energy", "measure", "kWh"),
]


class MachineGateway(models.Model):
    _inherit = "machine.gateway"

    @api.model
    def action_add_sample(self):
        """Three simulated machines with the last 24 hours already filled in."""
        company = self.env.company
        gateway = self.search([("is_sample", "=", True), ("company_id", "=", company.id)], limit=1)
        if not gateway:
            now = fields.Datetime.now()
            gateway = self.create({"name": self.env._("Sample Factory"), "is_sample": True, "company_id": company.id, "last_seen": now})
            connection = self.env["machine.connection"].create({"name": self.env._("Simulator"), "gateway_id": gateway.id, "protocol": "simulator", "status": "ok"})
            for number, name in enumerate(MACHINES, 1):
                machine = self.env["machine.machine"].create({"name": name, "company_id": company.id, "sequence": number})
                signals = self.env["machine.signal"].create([{
                    "name": label, "machine_id": machine.id, "connection_id": connection.id, "address": "%d.%s" % (number, code),
                    "role": role, "uom": uom, "sequence": 10 * i, "keep_history": role == "measure",
                } for i, (label, code, role, uom) in enumerate(SIGNALS, 1)])
                warm = simulator.RATES[number][1]
                self.env["machine.rule"].create([{
                    "name": self.env._("Motor too hot"), "signal_id": signals[4].id, "kind": "above", "limit": warm + 16, "minutes": 2, "margin": 3,
                    "severity": "critical", "instructions": self.env._("Check the cooling fan and the belt tension."),
                }, {
                    "name": self.env._("Service every 500 hours"), "signal_id": signals[5].id, "kind": "every", "limit": 500,
                    "severity": "info", "instructions": self.env._("Grease the bearings and change the filter."),
                }])
            gateway.sudo()._sample_feed(now - timedelta(hours=24))
        return self.env["ir.actions.act_window"]._for_xml_id("scidecs_machine_connector.action_machine_machine")

    @api.model
    def action_remove_sample(self):
        gateways = self.with_context(active_test=False).search([("is_sample", "=", True), ("company_id", "=", self.env.company.id)])
        machines = gateways.connection_ids.with_context(active_test=False).signal_ids.machine_id
        # A machine that also has real signals by now is kept
        machines.filtered(lambda m: all(s.connection_id.gateway_id in gateways for s in m.with_context(active_test=False).signal_ids)).unlink()
        gateways.unlink()
        return self.env["ir.actions.act_window"]._for_xml_id("scidecs_machine_connector.action_machine_machine")

    def _sample_feed(self, begin=None):
        """Bring the simulated machines up to now, one reading a minute."""
        now = fields.Datetime.now().replace(microsecond=0)
        for gateway in self:
            signals, rows = gateway.connection_ids.signal_ids, []
            last = begin or max((s.last_time for s in signals if s.last_time), default=now - timedelta(hours=1))
            moment = max(last, now - timedelta(hours=24)) + timedelta(seconds=0 if begin else 60)
            while moment <= now:
                seconds = (moment - EPOCH).total_seconds()
                rows += [(s.id, utc(seconds), simulator.value(s.address, seconds)) for s in signals]
                moment += timedelta(seconds=60)
            if rows:
                gateway._take(rows)
            gateway.connection_ids.write({"status": "ok", "last_ok": now})
            gateway.write({"last_seen": now})
