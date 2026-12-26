# -*- coding: utf-8 -*-
{
    "name": "PLC Machine Connector",
    "summary": "Read PLCs, meters and SCADA into Odoo over Modbus, OPC UA, Siemens S7, Allen-Bradley and MQTT",
    "description": """
PLC Machine Connector
=====================
Read PLCs, meters and SCADA into Odoo over Modbus, OPC UA, Siemens S7, Allen-Bradley and MQTT. Free, for Odoo 17, 18, 19 and 20, Community and Enterprise.
""",
    "version": "17.0.3.0.1",
    "category": "Manufacturing",
    "author": "Scidecs",
    "maintainer": "Scidecs",
    "website": "https://www.scidecs.com/contact?source=odoo-store-machine-connector",
    "support": "hello@scidecs.com",
    "license": "LGPL-3",
    "depends": ["base", "mail", "mrp", "maintenance"],
    "data": [
        "security/machine_groups.xml",
        "security/ir.model.access.csv",
        "security/ir_rule_data.xml",
        "data/machine_data.xml",
        "views/machine_machine_views.xml",
        "views/machine_setup_views.xml",
        "views/machine_history_views.xml",
        "views/menus.xml",
        "data/scidecs_usage_data.xml",
    ],
    "images": ["static/description/cover.png"],
    "application": True,
    "installable": True,
    "auto_install": False,
}
