# -*- coding: utf-8 -*-
"""Addresses for the factory program. It always calls Odoo; Odoo never calls the factory.

Every call carries the access key in ``X-Machine-Key``. A key gives access to its own factory program only, and only to
its settings and readings.
"""
import io
import json
import pathlib
import zipfile

from odoo import SUPERUSER_ID, http
from odoo.http import request

from ..models.compat import check_write

MAX_BYTES = 2 * 1024 * 1024
FACTORY = pathlib.Path(__file__).resolve().parent.parent / "factory"
FILES = ("machine_program.py", "drivers.py", "addressing.py", "simulator.py", "my_drivers/example.py", "requirements.txt",
         "start.bat", "install_windows.bat", "scidecs-machine.service", "README.txt")


def text(value, size):
    return str(value or "")[:size].replace("\x00", "")


class MachineProgram(http.Controller):

    def _open(self):
        """(gateway, data) or (None, error answer)"""
        web = request.httprequest
        gateway = request.env["machine.gateway"]._by_key(web.headers.get("X-Machine-Key"))
        if not gateway:
            return None, request.make_json_response({"error": "unknown key"}, status=401)
        if (web.content_length or 0) > MAX_BYTES:
            return None, request.make_json_response({"error": "too large"}, status=413)
        try:
            data = json.loads(web.get_data() or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return None, request.make_json_response({"error": "not readable"}, status=400)
        return gateway.with_user(SUPERUSER_ID).with_company(gateway.company_id), data

    @http.route("/scidecs_machine/v1/config", type="http", auth="public", methods=["POST"], csrf=False, save_session=False)
    def config(self, **kw):
        gateway, data = self._open()
        return request.make_json_response(gateway._program_settings()) if gateway else data

    @http.route("/scidecs_machine/v1/push", type="http", auth="public", methods=["POST"], csrf=False, save_session=False)
    def push(self, **kw):
        gateway, data = self._open()
        return request.make_json_response(gateway._receive(data)) if gateway else data

    @http.route("/scidecs_machine/v1/found", type="http", auth="public", methods=["POST"], csrf=False, save_session=False)
    def found(self, **kw):
        gateway, data = self._open()
        if not gateway:
            return data
        connection = gateway.connection_ids.filtered(lambda c: c.id == data.get("connection"))
        rows = data.get("signals")
        if connection:
            connection._take_found(rows if isinstance(rows, list) else [], text(data.get("error"), 250))
        return request.make_json_response({"ok": bool(connection)})

    @http.route("/scidecs_machine/program/<int:gateway_id>", type="http", auth="user", methods=["GET"])
    def program(self, gateway_id, **kw):
        """The factory program as a zip, with this Odoo's address filled in. The access key is never in the file."""
        gateway = request.env["machine.gateway"].browse(gateway_id).exists()
        if not gateway or not request.env.user.has_group("scidecs_machine_connector.group_machine_manager"):
            raise request.not_found()
        check_write(gateway)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as pack:
            for name in FILES:
                data = (FACTORY / name).read_bytes()
                if name.endswith((".bat", ".txt")):
                    data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                pack.writestr("ScidecsMachine/" + name, data)
            # Not named config.json: unpacking an update over the old folder must not remove the saved access key
            pack.writestr("ScidecsMachine/odoo_address.json", json.dumps({"url": gateway.get_base_url(), "database": request.db}, indent=2))
        return request.make_response(out.getvalue(), headers=[
            ("Content-Type", "application/zip"), ("Content-Disposition", 'attachment; filename="ScidecsMachine.zip"')])
