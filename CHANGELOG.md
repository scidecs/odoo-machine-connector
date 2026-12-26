# Changelog

## 3.0.1 (December 2026)

- New app icon. The factory program is unchanged and stays at 3.0.0, so nothing has to be updated on the factory PC.

## 3.0.0 (December 2026)

- Allen-Bradley ControlLogix, CompactLogix and Micro800 by tag name, with a list of the tags for ControlLogix and CompactLogix.
- Allen-Bradley SLC 500 and MicroLogix by data file address.
- Both are read only.

## 2.0.0 (December 2026)

- Siemens S7-300, 400, 1200 and 1500: data blocks, markers, inputs and outputs. Read only.
- MQTT: plain values and values inside JSON, encryption, a list of the topics on the broker, and a limit for old values.
- Unpacking a new factory program over the old folder keeps its access key and installs new packages.
- Odoo says when a factory program is too old for a connection.

## 1.0.0 (December 2026)

First release for Odoo 17, 18, 19 and 20.

- Factory program for Windows and Linux: Modbus TCP, Modbus RTU, OPC UA, own drivers and a simulator. Read only.
- Machine status, stops with reasons, production counts, reading history, alarms and maintenance requests.
