# -*- coding: utf-8 -*-
"""Pattern for reading another kind of hardware. Copy this file, for example to my_drivers/scale.py, and change it.

In Odoo, choose the connection type "Own driver" and enter the file name without .py. The options typed there arrive in
``self.connection["options"]``, and each signal's address in ``signal["address"]``. Nothing in Odoo needs changing.

This example reads a device that sends one line such as "12.50" over the network each time it is asked for a name.
"""
import socket

import drivers


class Driver(drivers.Driver):
    sock = None

    def open(self):
        host, port = self.connection["options"].get("host", ""), int(self.connection["options"].get("port", 4001))
        try:
            self.sock = socket.create_connection((host, port), self.timeout)
        except OSError as error:
            raise drivers.DriverError("No connection to %s port %d: %s" % (host, port, error)) from error

    def read(self, signals):
        if not self.sock:
            self.open()
        out = {}
        try:
            for signal in signals:
                self.sock.sendall(signal["address"].encode() + b"\n")
                text = self.sock.recv(100).decode(errors="replace").strip()
                try:
                    out[signal["id"]] = float(text)
                except ValueError:
                    out[signal["id"]] = drivers.DriverError("The device answered %r, not a number." % text[:40])
        except OSError as error:
            self.close()
            raise drivers.DriverError("The device stopped answering: %s" % error) from error
        return out

    def close(self):
        if self.sock:
            self.sock.close()
        self.sock = None
