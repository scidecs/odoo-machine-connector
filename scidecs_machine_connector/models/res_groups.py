# -*- coding: utf-8 -*-
from odoo import api, models


class ResGroups(models.Model):
    _inherit = "res.groups"

    @api.model
    def _machine_setup_groups(self):
        """Show the two groups as one drop-down on the user form.

        Odoo 18 groups them by application category, Odoo 19 and 20 by privilege.
        """
        groups = self.browse()
        for name in ("user", "manager"):
            groups |= self.env.ref("scidecs_machine_connector.group_machine_%s" % name)
        category = self.env.ref("scidecs_machine_connector.module_category_machine")
        if "privilege_id" not in self._fields:
            groups.write({"category_id": category.id})
        else:
            privilege = self.env.ref("scidecs_machine_connector.privilege_machine", raise_if_not_found=False)
            if not privilege:
                privilege = self.env["res.groups.privilege"].create({"name": "Machines", "category_id": category.id})
                self.env["ir.model.data"].create({
                    "module": "scidecs_machine_connector", "name": "privilege_machine", "model": "res.groups.privilege",
                    "res_id": privilege.id, "noupdate": True})
            groups.write({"privilege_id": privilege.id})
