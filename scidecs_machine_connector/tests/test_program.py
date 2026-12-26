# -*- coding: utf-8 -*-
"""What the factory program sees, and what a stranger or a broken program can't do."""
import io
import json
import zipfile
from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, tagged

from .common import MachineCase


@tagged("post_install", "-at_install")
class TestReceive(MachineCase):
    def test_the_same_message_twice(self):
        self.gateway._receive(self.message((0, self.good, 100)))
        message = self.message((1, self.good, 110), (2, self.good, 120))
        for _i in range(3):
            self.gateway._receive(message)
        self.assertEqual(sum(self.env["machine.count"].search([]).mapped("good")), 20)
        self.assertEqual(self.gateway.waiting, 0)

    def test_new_program_starts_a_new_queue(self):
        self.gateway._receive(self.message((0, self.good, 100)))
        message = self.message((1, self.good, 110), queue="q2")
        message["readings"][0][0] = 1
        self.gateway._receive(message)
        self.assertEqual(self.good.last_value, 110)

    def test_signal_of_another_program_is_ignored(self):
        other = self.env["machine.gateway"].create({"name": "Other"})
        other._receive(self.message((0, self.heat, 999)))
        self.assertFalse(self.heat.last_time)

    def test_rubbish_changes_nothing(self):
        good = self.message((0, self.heat, 200))
        bad = [None, 5, [], [1], ["a", self.heat.id, 5, 5], [900, self.heat.id, float("nan"), 5], [901, self.heat.id, 1e300, 5], [902, "x", 1.0, 5],
               [903, self.heat.id, None, 5], [904, True, 1.0, 5], [905, 10 ** 12, 1.0, 5]]
        self.gateway._receive(dict(good, readings=bad + good["readings"], connections=[None, {"id": "x"}, {"id": self.connection.id, "signals": 5}], waiting="x"))
        self.assertEqual(self.heat.last_value, 20, "the one good reading is kept")
        self.assertEqual(self.env["machine.reading"].search_count([]), 1)
        for i, key in enumerate(("connections", "waiting", "version", "computer", "queue", "readings", "sent_at")):
            for j, value in enumerate((None, "x", 5, [], {}, [[]])):
                raw = 210 + i * 10 + j  # a new queue each time, so the reading isn't skipped as sent before
                answer = self.gateway._receive(dict(self.message((1 + i * 6 + j, self.heat, raw), queue="z%d%d" % (i, j)), **{key: value}))
                self.assertTrue(answer["ok"])
                if key not in ("readings", "queue", "sent_at"):
                    self.assertAlmostEqual(self.heat.last_value, raw / 10, 3, "%s=%r must not cost a reading" % (key, value))
        self.gateway._receive({})

    def test_infinite_value_is_unreadable(self):
        self.gateway._receive(self.message((0, self.heat, float("inf"))))
        self.assertFalse(self.heat.last_ok)

    def test_wrong_clock_is_corrected(self):
        now = fields.Datetime.now()
        message = self.message((0, self.heat, 200))
        message["sent_at"] -= 3600  # the PC is an hour behind
        self.gateway._receive(message)
        self.assertLess(abs(self.heat.last_time - (self.at(0) + timedelta(hours=1))), timedelta(seconds=10))
        self.assertTrue(self.gateway.clock_note)
        self.gateway._receive(self.message((9999, self.heat, 210)))
        self.assertLessEqual(self.heat.last_time, now + timedelta(minutes=1), "nothing from the future")

    def test_problems_are_shown(self):
        self.gateway._receive(self.message(connections=[{"id": self.connection.id, "error": "", "signals": {str(self.heat.id): "No register"}}]))
        self.assertEqual((self.connection.status, self.heat.error), ("ok", "No register"))
        self.gateway._receive(self.message(connections=[{"id": self.connection.id, "error": "No connection", "signals": {}}]))
        self.assertEqual((self.connection.status, self.connection.error, self.heat.error), ("error", "No connection", False))

    def test_settings_hold_no_secret_and_change_their_mark(self):
        before = self.gateway._program_settings()
        self.assertEqual([s["address"] for s in before["connections"][0]["signals"]], ["00001", "00002", "40001", "40002", "40003"])
        self.heat.deadband = 0.5
        after = self.gateway._program_settings()
        self.assertNotEqual(before["hash"], after["hash"])
        self.assertAlmostEqual(after["connections"][0]["signals"][4]["deadband"], 5, 6)
        self.connection.write({"protocol": "other", "driver": "scale", "options": "host = 10.0.0.5\nport=4001\nnonsense"})
        self.assertEqual(self.gateway._program_settings()["connections"][0]["options"], {"host": "10.0.0.5", "port": "4001"})
        self.machine.active = False
        self.assertFalse(self.gateway._program_settings()["connections"][0]["signals"])

    def test_siemens_s7_and_mqtt_settings(self):
        new = self.env["machine.connection"].create
        plc = new({"name": "S7", "gateway_id": self.gateway.id, "protocol": "s7", "host": "10.0.0.5"})
        broker = new({"name": "Broker", "gateway_id": self.gateway.id, "protocol": "mqtt", "host": "broker", "username": "odoo"})
        self.assertEqual((plc.port, plc.rack, plc.slot, broker.port, self.connection.port), (102, 0, 1, 1883, 502))
        broker.mqtt_tls = True
        self.assertEqual(broker.port, 8883)
        broker.port = 9001
        broker.mqtt_tls = False
        self.assertEqual(broker.port, 9001, "a chosen port stays")
        speed = self.signal("Speed", "DB10.DBD4", "measure", connection_id=plc.id, data_type="float32")
        self.signal("Run", "DB10.DBX0.1", "running", connection_id=plc.id)
        self.signal("Heat", "plant/line1#heat", "measure", connection_id=broker.id)
        by_id = {c["id"]: c for c in self.gateway._program_settings()["connections"]}
        self.assertEqual({k: by_id[plc.id][k] for k in ("host", "port", "rack", "slot")}, {"host": "10.0.0.5", "port": 102, "rack": 0, "slot": 1})
        self.assertEqual([(s["address"], s["type"]) for s in by_id[plc.id]["signals"]], [("DB10.DBD4", "float32"), ("DB10.DBX0.1", "auto")])
        self.assertEqual((by_id[broker.id]["silence"], by_id[broker.id]["tls"], by_id[broker.id]["username"]), (600, False, "odoo"))
        for record, values in ((plc, {"slot": 40}), (plc, {"host": "http://x/"}), (broker, {"mqtt_silence": -1}), (broker, {"mqtt_base": "a/#"}),
                               (speed, {"data_type": "auto"}), (speed, {"address": "40001"}), (speed, {"address": "DB10.DBW4"}), (speed, {"connection_id": broker.id, "address": "a/+"})):
            with self.assertRaises(ValidationError, msg=str(values)), self.cr.savepoint():
                record.write(values)
        self.gateway.program_version = "1.0.0"
        self.assertIn("1.0.0", plc.program_note)
        self.assertFalse(self.connection.program_note)
        self.gateway.program_version = "2.0.0"
        self.assertFalse(plc.program_note)

    def test_allen_bradley_settings(self):
        plc = self.env["machine.connection"].create({"name": "AB", "gateway_id": self.gateway.id, "protocol": "ab", "host": "10.0.0.6"})
        self.assertEqual((plc.port, plc.ab_controller, plc.ab_slot), (44818, "logix", 0))
        speed = self.signal("Speed", "Program:Main.Speed[3]", "measure", connection_id=plc.id)
        row = next(c for c in self.gateway._program_settings()["connections"] if c["id"] == plc.id)
        self.assertEqual({k: row[k] for k in ("host", "port", "controller", "slot")}, {"host": "10.0.0.6", "port": 44818, "controller": "logix", "slot": 0})
        self.assertEqual([(s["address"], s["type"]) for s in row["signals"]], [("Program:Main.Speed[3]", "auto")])
        for record, values in ((plc, {"ab_slot": 32}), (plc, {"host": ""}), (plc, {"ab_controller": "slc"}), (speed, {"address": "N7:0/1"}), (speed, {"address": "40001"})):
            with self.assertRaises(ValidationError, msg=str(values)), self.cr.savepoint():
                record.write(values)
        speed.unlink()
        plc.ab_controller = "slc"
        self.signal("Count", "C5:0.ACC", "good", connection_id=plc.id)
        self.gateway.program_version = "2.0.0"
        self.assertIn("2.0.0", plc.program_note)
        self.gateway.program_version = "3.0.0"
        self.assertFalse(plc.program_note)

    def test_signal_list_of_a_server(self):
        self.signal("x", "40020", "measure")
        server = self.env["machine.connection"].create({"name": "SCADA", "gateway_id": self.gateway.id, "protocol": "opcua", "endpoint": "opc.tcp://10.0.0.9:4840"})
        self.gateway.last_seen = fields.Datetime.now()
        server.action_find()
        self.assertEqual(self.gateway._receive(self.message())["find"], [server.id])
        server._take_found([{"address": "ns=2;s=A", "path": "Line / Speed", "type": "Number", "value": 5.5}, {"address": ""}, "x"], "")
        self.assertFalse(server.find_requested)
        self.assertEqual((server.found_ids.name, server.found_ids.value), ("Line / Speed", "5.5"))
        action = server.found_ids.action_add()
        wizard = self.env["machine.found.add"].with_context(**action["context"]).create({"machine_id": self.machine.id})
        wizard.action_add()
        self.assertEqual((server.signal_ids.name, server.signal_ids.address), ("Speed", "ns=2;s=A"))
        wizard.action_add()
        self.assertEqual(len(server.signal_ids), 1, "not added twice")

    def test_key_is_stored_as_a_fingerprint(self):
        key = self.gateway.action_new_key()["context"]["default_key"]
        self.assertNotIn(key, json.dumps(self.gateway.sudo().read()[0], default=str))
        Gateway = self.env["machine.gateway"]
        self.assertEqual(Gateway._by_key(key), self.gateway)
        for wrong in (None, "", "x", key[:-1], key + "x", False, "%" * 40):
            self.assertFalse(Gateway._by_key(wrong))
        self.gateway.action_new_key()
        self.assertFalse(Gateway._by_key(key), "the old key stops working")


@tagged("post_install", "-at_install")
class TestWeb(HttpCase, MachineCase):
    def call(self, name, data, key):
        return self.url_open("/scidecs_machine/v1/" + name, data=data if isinstance(data, (bytes, str)) else json.dumps(data),
                             headers={"Content-Type": "application/json", "X-Machine-Key": key})

    def test_program_over_http(self):
        key = self.gateway.action_new_key()["context"]["default_key"]
        self.env.flush_all()
        for name in ("config", "push", "found"):
            self.assertEqual(self.call(name, {}, "wrong" * 9).status_code, 401)
        config = self.call("config", {}, key).json()
        self.assertEqual(len(config["connections"][0]["signals"]), 5)
        answer = self.call("push", self.message((0, self.heat, 215)), key).json()
        self.assertEqual((answer["ok"], answer["config"]), (True, config["hash"]))
        self.assertEqual(self.call("push", "not json", key).status_code, 400)
        self.assertEqual(self.call("push", "[1]", key).status_code, 400)
        self.assertEqual(self.call("push", b" " * (2 * 1024 * 1024 + 1), key).status_code, 413)
        self.assertTrue(self.call("found", {"connection": self.connection.id, "signals": [], "error": "None"}, key).json()["ok"])
        self.assertFalse(self.call("found", {"connection": 0}, key).json()["ok"])
        self.env.invalidate_all()
        self.assertEqual(self.heat.last_value, 21.5)

    def test_download(self):
        self.user("manager1", "scidecs_machine_connector.group_machine_manager")
        self.user("operator7")
        self.env.flush_all()
        self.authenticate("manager1", "manager1")
        pack = zipfile.ZipFile(io.BytesIO(self.url_open("/scidecs_machine/program/%d" % self.gateway.id).content))
        names = pack.namelist()
        for name in ("machine_program.py", "drivers.py", "start.bat", "my_drivers/example.py", "odoo_address.json"):
            self.assertIn("ScidecsMachine/" + name, names)
        self.assertNotIn("ScidecsMachine/config.json", names, "an update must not overwrite the saved access key")
        config = json.loads(pack.read("ScidecsMachine/odoo_address.json"))
        self.assertEqual((config.get("key"), config["database"]), (None, self.env.cr.dbname))
        self.authenticate("operator7", "operator7")
        self.assertEqual(self.url_open("/scidecs_machine/program/%d" % self.gateway.id).status_code, 404)
