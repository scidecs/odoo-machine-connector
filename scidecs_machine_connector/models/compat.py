# -*- coding: utf-8 -*-
"""Small shims so one code base installs on Odoo 17, 18, 19 and 20."""
from odoo import models, release

ODOO_MAJOR = int(str(release.version_info[0]).split("~")[-1].split(".")[0])

# Odoo 19+ ignores ``_sql_constraints``; ``models.Constraint`` does not exist on
# Odoo 18. Both forms yield the same PostgreSQL constraint name.
HAS_CONSTRAINT = hasattr(models, "Constraint")

# ``type='json'`` is a deprecated alias of ``jsonrpc`` since Odoo 19.
JSON_ROUTE = "jsonrpc" if ODOO_MAJOR >= 19 else "json"


def sql_constraints(namespace, *specs):
    """Declare ``(key, definition, message)`` constraints in a model body."""
    if HAS_CONSTRAINT:
        for key, definition, message in specs:
            namespace["_%s" % key] = models.Constraint(definition, message)
    else:
        namespace["_sql_constraints"] = [tuple(spec) for spec in specs]


def has_field(env, model, field):
    return field in env[model]._fields


def aggregator(value):
    """How lists add a column up: ``aggregator`` was called ``group_operator`` on Odoo 17."""
    return {"aggregator" if ODOO_MAJOR >= 18 else "group_operator": value}


def check_write(records):
    """Raise unless the user may change these records (one call since Odoo 18, two before)."""
    if hasattr(records, "check_access"):
        records.check_access("write")
    else:
        records.check_access_rights("write")
        records.check_access_rule("write")
