# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from ..models.machine_machine import counted
from .common import MachineCase


@tagged("post_install", "-at_install")
class TestEngine(MachineCase):
    # ------------------------------------------------------------------ status and stops
    def test_status_follows_the_signals(self):
        r, f = self.running, self.fault
        self.feed((0, r, 1), (0, f, 0), (10, r, 0), (30, r, 1), (40, r, 0), (40, f, 1), (50, r, 1), (50, f, 0))
        self.assertEqual(self.periods(), [("running", 0, 10), ("stopped", 10, 30), ("running", 30, 40), ("fault", 40, 50), ("running", 50, False)])
        self.assertEqual((self.machine.state, self.machine.state_since), ("running", self.at(50)))
        stop = self.env["machine.period"].search([("state", "=", "stopped")])
        self.assertEqual(stop.duration, 20)
        self.assertTrue(stop.needs_reason)

    def test_same_value_again_changes_nothing(self):
        self.feed((0, self.running, 1), (1, self.running, 1), (2, self.running, 1))
        self.feed((3, self.running, 1))
        self.assertEqual(self.periods(), [("running", 0, False)])

    def test_unreadable_signal_means_no_contact(self):
        self.feed((0, self.running, 1), (5, self.running, None), (9, self.running, 1))
        self.assertEqual(self.periods(), [("running", 0, 5), ("offline", 5, 9), ("running", 9, False)])

    def test_older_readings_are_ignored(self):
        self.feed((10, self.running, 1))
        self.feed((5, self.running, 0))
        self.assertEqual(self.periods(), [("running", 10, False)])

    def test_status_word(self):
        self.running.write({"true_when": "values", "true_values": "2, 3"})
        self.fault.write({"true_when": "above", "true_above": 9})
        self.feed((0, self.running, 3), (0, self.fault, 3), (5, self.running, 4), (5, self.fault, 4), (8, self.running, 10), (8, self.fault, 10))
        self.assertEqual(self.periods(), [("running", 0, 5), ("stopped", 5, 8), ("fault", 8, False)])

    def test_silence_and_readings_that_come_later(self):
        self.feed((0, self.running, 1))
        self.gateway.last_seen = self.at(2)
        self.env["machine.gateway"]._cron_watch()
        self.assertEqual(self.machine.state, "offline")
        self.env["machine.gateway"]._cron_watch()
        self.assertEqual(len(self.periods()), 1, "the silence began right at the start, so only one period is left")
        # The program had kept its readings: the machine ran all the time and stopped once
        self.feed((1, self.running, 1), (20, self.running, 0), (22, self.running, 1))
        self.assertEqual([p for p in self.periods() if p[0] == "offline"], [])
        self.assertEqual(self.periods()[-2:], [("stopped", 20, 22), ("running", 22, False)])

    def test_silence_after_a_while(self):
        self.feed((0, self.running, 1), (30, self.running, 1))
        self.gateway.last_seen = self.at(31)
        self.env["machine.gateway"]._cron_watch()
        self.assertEqual(self.periods(), [("running", 0, 30), ("offline", 30, False)])
        self.feed((60, self.running, 1))
        self.assertEqual(self.periods(), [("running", 0, False)])
        self.assertEqual(self.machine.state, "running")

    def test_responsible_gets_one_todo_and_it_closes_by_itself(self):
        self.feed((0, self.running, 1))
        self.gateway.last_seen = self.at(2)
        self.env["machine.gateway"]._cron_watch()
        self.env["machine.gateway"]._cron_watch()
        self.assertEqual(len(self.machine.activity_ids), 1)
        self.gateway._receive(self.message((5, self.running, 1)))
        self.assertFalse(self.machine.activity_ids)
        self.assertFalse(self.gateway.alert_open)
        self.assertEqual(self.gateway.status, "online")

    def test_reason_becomes_lost_time_of_the_work_center(self):
        self.feed((0, self.running, 1), (10, self.running, 0), (30, self.running, 1))
        stop = self.env["machine.period"].search([("state", "=", "stopped")])
        user = self.user("op1")
        reason = self.env["mrp.workcenter.productivity.loss"].search([("loss_type", "=", "availability")], limit=1)
        stop.with_user(user).write({"reason_id": reason.id, "note": "No material"})
        entry = stop.productivity_id
        self.assertEqual((entry.workcenter_id, entry.loss_id, entry.date_start, entry.date_end), (self.center, reason, self.at(10), self.at(30)))
        self.assertFalse(stop.needs_reason)
        with self.assertRaises(AccessError):
            stop.with_user(user).write({"start": self.at(0)})
        with self.assertRaises(UserError):
            self.env["machine.period"].search([("state", "=", "running")], limit=1).with_user(user).write({"reason_id": reason.id})
        stop.with_user(user).write({"reason_id": False})
        self.assertFalse(entry.exists())
        self.assertTrue(stop.needs_reason)

    def test_short_stop_needs_no_reason(self):
        self.feed((0, self.running, 1), (10, self.running, 0), (12, self.running, 1))
        self.assertFalse(self.env["machine.period"].search([("state", "=", "stopped")]).needs_reason)

    # ------------------------------------------------------------------ history
    def test_average_counts_how_long_a_value_stood(self):
        self.feed((0, self.heat, 200), (4, self.heat, 300), (5, self.heat, 300))
        reading = self.env["machine.reading"].search([("signal_id", "=", self.heat.id), ("start", "=", self.at(0))])
        self.assertAlmostEqual(reading.value_avg, (4 * 20 + 30) / 5, 3)
        self.assertEqual((reading.value_min, reading.value_max, reading.value_last), (20, 30, 30))
        self.feed((9, self.heat, 100))  # another message, the same five minutes
        second = self.env["machine.reading"].search([("signal_id", "=", self.heat.id), ("start", "=", self.at(5))])
        self.assertAlmostEqual(second.value_avg, 30, 3)
        self.assertEqual(second.value_min, 10)

    def test_one_message_or_many_give_the_same_history(self):
        rows = [(m, self.heat, 200 + (m * 37) % 60) for m in range(0, 43)]
        other = self.signal("Copy", "40009", "measure", scale=0.1)
        self.feed(*rows)
        for minute, _signal, value in rows:
            self.feed((minute, other, value))
        get = lambda s: [(r.start, round(r.value_avg, 3), round(r.value_min, 3), round(r.value_max, 3), round(r.seconds))  # noqa: E731
                         for r in self.env["machine.reading"].search([("signal_id", "=", s.id)], order="start")]
        self.assertEqual(get(self.heat), get(other))
        self.assertEqual(sum(r[4] for r in get(other)), 42 * 60)

    def test_old_readings_are_deleted(self):
        self.feed((0, self.heat, 200))
        self.env["machine.reading"].create({"signal_id": self.heat.id, "start": fields.Datetime.now() - timedelta(days=100), "value_avg": 1})
        self.env["machine.gateway"]._cron_clean()
        self.assertEqual(self.env["machine.reading"].search([("signal_id", "=", self.heat.id)]).start, self.at(0))

    # ------------------------------------------------------------------ pieces
    def test_counter_arithmetic(self):
        self.assertEqual(counted(100, 107), 7)
        self.assertEqual(counted(100, 100), 0)
        self.assertEqual(counted(100, 3), 3, "reset by hand")
        self.assertEqual(counted(65530, 4, 65535), 10, "started again at its end")
        self.assertEqual(counted(30000, 4, 65535), 4, "reset by hand long before its end")
        self.assertEqual(counted(10500, 10499), 0, "a small correction")

    def test_first_value_is_not_production(self):
        self.feed((0, self.good, 5000))
        self.assertFalse(self.env["machine.count"].search([]))
        self.feed((1, self.good, 5007), (2, self.good, None), (3, self.good, 5010), (3, self.reject, 2), (4, self.reject, 3))
        count = self.env["machine.count"].search([])
        self.assertEqual((count.good, count.reject), (10, 1), "pieces made while the counter was unreadable are included")

    def test_changed_scale_does_not_invent_pieces(self):
        self.feed((0, self.good, 5000), (1, self.good, 5001))
        self.good.scale = 10
        self.feed((2, self.good, 5002), (3, self.good, 5003))
        self.assertEqual(sum(self.env["machine.count"].search([]).mapped("good")), 11)

    def order(self, tracking="none"):
        product = self.env["product.product"].create({"name": "Bracket", "tracking": tracking} | (
            {"is_storable": True} if "is_storable" in self.env["product.product"]._fields else {"type": "product"}))
        part = self.env["product.product"].create({"name": "Sheet"})
        bom = self.env["mrp.bom"].create({
            "product_tmpl_id": product.product_tmpl_id.id, "product_qty": 1, "bom_line_ids": [(0, 0, {"product_id": part.id, "product_qty": 1})],
            "operation_ids": [(0, 0, {"name": "Press", "workcenter_id": self.center.id, "time_cycle_manual": 1})]})
        order = self.env["mrp.production"].create({"product_id": product.id, "product_qty": 100, "bom_id": bom.id})
        order.action_confirm()
        order.workorder_ids.button_start()
        order.workorder_ids.time_ids.write({"date_start": self.at(0)})
        return order

    def test_pieces_reach_the_manufacturing_order_when_confirmed(self):
        order = self.order()
        self.feed((1, self.good, 0), (5, self.good, 40), (5, self.reject, 0), (6, self.reject, 2))
        count = self.env["machine.count"].search([])
        self.assertEqual(count.workorder_id, order.workorder_ids)
        worker = self.user("op2", "scidecs_machine_connector.group_machine_user,mrp.group_mrp_user")
        count.with_user(worker).action_confirm()
        self.assertEqual((order.qty_producing, count.state, count.confirmed_by), (40, "done", worker))
        with self.assertRaises(UserError):
            count.with_user(worker).action_confirm()
        self.feed((9, self.good, 65))
        new = self.env["machine.count"].search([("state", "=", "new")])
        self.assertEqual(new.good, 25)
        new.with_user(worker).action_confirm()
        self.assertEqual(order.qty_producing, 65, "all confirmed pieces of the order together")
        self.assertNotEqual(order.state, "done", "closing the order stays with a person")

    def test_two_running_orders_are_not_guessed(self):
        self.order(), self.order()
        self.feed((1, self.good, 0), (5, self.good, 4))
        count = self.env["machine.count"].search([])
        self.assertFalse(count.workorder_id)
        with self.assertRaises(UserError):
            count.action_confirm()

    def test_serial_numbers_are_refused(self):
        self.order("serial")
        self.feed((1, self.good, 0), (5, self.good, 4))
        with self.assertRaises(UserError):
            self.env["machine.count"].search([]).action_confirm()

    # ------------------------------------------------------------------ rules
    def rule(self, **more):
        return self.env["machine.rule"].create(dict({"name": "Too hot", "signal_id": self.heat.id, "kind": "above", "limit": 80, "minutes": 5}, **more))

    def alarms(self, rule):
        return self.env["machine.alarm"].search([("rule_id", "=", rule.id)], order="start")

    def test_limit_for_some_minutes(self):
        rule = self.rule(margin=3)
        self.feed((0, self.heat, 850), (3, self.heat, 850), (4, self.heat, 700))
        self.assertFalse(self.alarms(rule), "only four minutes")
        self.feed((10, self.heat, 850), (13, self.heat, 850))
        self.assertEqual(rule.pending_since, self.at(10))
        self.feed((15, self.heat, 910), (16, self.heat, 790), (17, self.heat, 850))
        alarm = self.alarms(rule)
        self.assertEqual((alarm.start, alarm.peak, alarm.state), (self.at(10), 91, "open"), "79 is within the margin of 3")
        self.feed((20, self.heat, 760))
        self.assertEqual((alarm.end, alarm.state, len(self.alarms(rule))), (self.at(20), "ended", 1))

    def test_unreadable_value_raises_nothing(self):
        rule = self.rule()
        self.feed((0, self.heat, 850), (3, self.heat, None), (9, self.heat, 850), (10, self.heat, 850))
        self.assertFalse(self.alarms(rule))

    def test_below_and_exactly(self):
        low, zero = self.rule(kind="below", limit=10, minutes=0), self.rule(kind="equal", limit=0, minutes=0)
        self.feed((0, self.heat, 90), (1, self.heat, 0), (2, self.heat, 200))
        self.assertEqual((len(self.alarms(low)), self.alarms(low).peak, self.alarms(low).end), (1, 0, self.at(2)))
        self.assertEqual((self.alarms(zero).start, self.alarms(zero).end), (self.at(1), self.at(2)))

    def test_service_every_500_hours(self):
        hours = self.signal("Hours", "40010", "measure")
        rule = self.rule(signal_id=hours.id, kind="every", limit=500, make_request=True, maintenance_type="preventive")
        self.feed((0, hours, 1200))
        self.assertEqual(rule.next_at, 1700)
        self.feed((1, hours, 1699), (2, hours, 1700), (3, hours, 1701))
        self.assertEqual((len(self.alarms(rule)), rule.next_at), (1, 2200))
        request = rule.request_id
        self.assertEqual((request.maintenance_type, self.alarms(rule).request_id), ("preventive", request))
        self.feed((4, hours, 3300))
        self.assertEqual((len(self.alarms(rule)), rule.next_at), (2, 3700))
        self.assertEqual(rule.request_id, request, "no second request while the first is open")

    def test_todo_and_acknowledge(self):
        user = self.user("op3")
        rule = self.rule(minutes=0, user_id=user.id, instructions="Check the fan")
        self.feed((0, self.heat, 850))
        alarm = self.alarms(rule)
        self.assertEqual(alarm.activity_ids.user_id, user)
        alarm.with_user(user).action_acknowledge()
        self.assertEqual((alarm.state, alarm.seen_by), ("seen", user))
        self.assertFalse(alarm.activity_ids)
        with self.assertRaises(AccessError):
            alarm.with_user(user).write({"value": 1})

    def test_readings_survive_a_failing_follow_up(self):
        rule = self.rule(minutes=0, make_request=True)
        self.patch(type(self.env["maintenance.request"]), "create", lambda *a, **k: 1 / 0)
        with self.assertLogs("odoo.addons.scidecs_machine_connector.models.machine_rule", "WARNING"):
            self.feed((0, self.heat, 850))
        self.assertEqual(len(self.alarms(rule)), 1)
        self.assertEqual(self.heat.last_value, 85)

    # ------------------------------------------------------------------ checks and rights
    def test_wrong_settings_are_refused(self):
        for values in ({"address": "nonsense"}, {"address": "40000"}, {"scale": 0}, {"unit": 300}, {"deadband": -1}):
            with self.assertRaises(ValidationError, msg=str(values)), self.cr.savepoint():
                self.heat.write(values)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.running.write({"true_when": "values", "true_values": "a, b"})
        for values in ({"host": False}, {"port": 0}, {"protocol": "opcua", "endpoint": "http://x"}, {"protocol": "other", "driver": "../x"},
                       {"protocol": "modbus_rtu"}, {"poll_seconds": 0}, {"unit": 256}):
            with self.assertRaises(ValidationError, msg=str(values)), self.cr.savepoint():
                self.connection.write(values)
        for values in ({"send_seconds": 0}, {"keep_days": -1}):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.gateway.write(values)

    def test_a_user_sees_but_does_not_set_up(self):
        user = self.user("op4")
        self.feed((0, self.running, 1), (0, self.heat, 215))
        self.assertEqual(self.machine.with_user(user).state, "running")
        self.assertEqual(self.heat.with_user(user).display_value, "21.5 °C")
        for record, values in ((self.machine, {"name": "x"}), (self.connection, {"host": "x"}), (self.gateway, {"name": "x"}), (self.heat, {"name": "x"})):
            with self.assertRaises(AccessError):
                record.with_user(user).write(values)
        with self.assertRaises(AccessError):
            self.gateway.with_user(user).action_new_key()
        outsider = self.user("op5", "base.group_user")
        with self.assertRaises(AccessError):
            self.env["machine.machine"].with_user(outsider).search([])

    def test_companies_are_separate(self):
        other = self.env["res.company"].create({"name": "Other"})
        user = self.user("op6", "scidecs_machine_connector.group_machine_manager", company_id=other.id, company_ids=[(6, 0, [other.id])])
        self.feed((0, self.running, 1), (0, self.heat, 200), (0, self.good, 0), (1, self.good, 5))
        for model in ("gateway", "connection", "machine", "signal", "reading", "period", "count"):
            self.assertFalse(self.env["machine." + model].with_user(user).search([]), model)
        theirs = self.env["machine.machine"].with_user(user).create({"name": "Theirs"})
        self.assertEqual(theirs.company_id, other)
        with self.assertRaises(ValidationError):
            self.env["machine.signal"].create({"name": "x", "machine_id": theirs.id, "connection_id": self.connection.id, "address": "40001"})

    # ------------------------------------------------------------------ samples
    def test_sample_machines(self):
        self.env["machine.gateway"].action_add_sample()
        gateway = self.env["machine.gateway"].search([("is_sample", "=", True)])
        machines = gateway.connection_ids.signal_ids.machine_id
        self.assertEqual(len(machines), 3)
        self.assertEqual(gateway.status, "online")
        for machine in machines:
            self.assertIn(machine.state, ("running", "stopped", "fault"))
            self.assertGreater(machine.run_share, 70)
            periods = self.env["machine.period"].search([("machine_id", "=", machine.id)], order="start")
            self.assertGreater(len(periods), 15)
            for one, two in zip(periods, periods[1:]):
                self.assertEqual(one.end, two.start, "no gap and no overlap")
        self.assertTrue(self.env["machine.alarm"].search([("machine_id", "in", machines.ids)]))
        self.env["machine.gateway"].action_add_sample()
        self.assertEqual(self.env["machine.gateway"].search_count([("is_sample", "=", True)]), 1)
        gateway.connection_ids.signal_ids.write({"last_time": fields.Datetime.now() - timedelta(minutes=5)})
        self.env["machine.gateway"]._cron_watch()
        self.assertLess(fields.Datetime.now() - gateway.connection_ids.signal_ids[0].last_time, timedelta(minutes=2))
        self.env["machine.gateway"].action_remove_sample()
        self.assertFalse(machines.exists() | self.env["machine.machine"].search([("name", "=", "CNC Lathe 2")]))
        self.assertTrue(self.machine.exists())

    def test_empty_database(self):
        self.gateway.unlink()
        self.env["machine.gateway"]._cron_watch()
        self.env["machine.gateway"]._cron_clean()
        self.assertEqual((self.machine.run_share, self.machine.good_today, self.machine.state_text), (0, 0, False))
