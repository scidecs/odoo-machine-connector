# -*- coding: utf-8 -*-
"""Sign-in for the test broker: only the user odoo with the password right."""
from amqtt.plugins.base import BaseAuthPlugin


class OnlyOdoo(BaseAuthPlugin):
    async def authenticate(self, *, session):
        return (session.username, session.password) == ("odoo", "right")
