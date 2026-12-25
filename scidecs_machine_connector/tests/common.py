# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import fields
from odoo.tests.common import TransactionCase, new_test_user

from ..models.machine_gateway import utc

EPOCH = fields.Datetime.to_datetime("1970-01-01 00:00:00")


class MachineCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.partner_id.tz = "UTC"
        cls.gateway = cls.env["machine.gateway"].create({"name": "Plant", "user_id": cls.env.ref("base.user_admin").id})
        cls.connection = cls.env["machine.connection"].create({"name": "PLC", "gateway_id": cls.gateway.id, "host": "192.168.1.20"})
        cls.center = cls.env["mrp.workcenter"].create({"name": "Line 1"})
        cls.machine = cls.env["machine.machine"].create({"name": "Press", "workcenter_id": cls.center.id})
        cls.running = cls.signal("Running", "00001", "running")
        cls.fault = cls.signal("Fault", "00002", "fault")
        cls.good = cls.signal("Good", "40001", "good")
        cls.reject = cls.signal("Rejected", "40002", "reject")
        cls.heat = cls.signal("Temperature", "40003", "measure", uom="°C", scale=0.1)
        cls.t0 = fields.Datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
        cls.number = 0

    @classmethod
    def signal(cls, name, address, role, **more):
        return cls.env["machine.signal"].create(dict({
            "name": name, "address": address, "role": role, "machine_id": cls.machine.id, "connection_id": cls.connection.id}, **more))

    @classmethod
    def user(cls, login, groups="scidecs_machine_connector.group_machine_user", **more):
        return new_test_user(cls.env, login=login, groups=groups, **more)

    def at(self, minutes):
        return self.t0 + timedelta(minutes=minutes)

    def feed(self, *rows):
        """rows: (minutes after t0, signal, raw value or None)"""
        self.gateway._take([(s.id, self.at(m), None if v is None else float(v)) for m, s, v in rows])

    def message(self, *rows, **more):
        """The same rows as the factory program sends them."""
        out = []
        for minutes, signal, value in rows:
            type(self).number += 1
            out.append([self.number, signal.id if hasattr(signal, "id") else signal, (self.at(minutes) - EPOCH).total_seconds(), value])
        return dict({"version": "1.0.0", "computer": "pc", "queue": "q1", "waiting": len(out), "readings": out,
                     "sent_at": (fields.Datetime.now() - EPOCH).total_seconds(), "connections": []}, **more)

    def periods(self, machine=None):
        return [(p.state, round((p.start - self.t0).total_seconds() / 60), p.end and round((p.end - self.t0).total_seconds() / 60))
                for p in self.env["machine.period"].search([("machine_id", "=", (machine or self.machine).id)], order="start, id")]


assert utc(0) == EPOCH
