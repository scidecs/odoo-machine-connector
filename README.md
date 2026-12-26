# PLC Machine Connector

Read PLCs, meters and SCADA into Odoo over Modbus, OPC UA, Siemens S7, Allen-Bradley EtherNet/IP and MQTT. Free, LGPL-3, for Odoo 17, 18, 19 and 20, Community and Enterprise.
Published by [Scidecs](https://www.scidecs.com).

It has two parts: this Odoo module, and a small **factory program** for one PC near the machines. The program reads the
machines and calls Odoo. Odoo never calls the factory, so no port has to be opened there. Nothing is ever written to a machine.

## What it does

| | |
|---|---|
| Hardware | Modbus TCP, Modbus RTU (serial, RS-485), OPC UA, Siemens S7 (300, 400, 1200, 1500), Allen-Bradley (ControlLogix, CompactLogix, Micro800, SLC 500, MicroLogix), MQTT, your own driver, and a simulator |
| Machine status | Running, stopped, fault or no contact, from bits, status words or limits |
| Stops | Start, end and duration by themselves. A person adds the reason, which becomes a time loss of the Odoo work center |
| Production counts | Good and rejected pieces per day and work order, sent to the manufacturing order when a person confirms |
| History | Average, lowest, highest and last value for every few minutes, as list, chart or pivot |
| Alarms | Above, below or equal to a limit for some minutes, with a to-do and a maintenance request if you want one |
| Service by use | Every so many running hours, cycles or kWh |
| Lost connection | The program keeps readings on its PC and sends them later, once and in order |

Try it without hardware: *Machines > Configuration > Add Sample Machines*.

## Start

1. *Machines > Configuration > Factory Programs*: create one, press **Download Program** and **New Access Key**.
2. Unpack it on a Windows or Linux PC with Python 3.9 or later. Run `start.bat`, or `python3 machine_program.py setup`.
3. Add connections and signals in Odoo. For OPC UA, ControlLogix, CompactLogix and MQTT, **Get Signal List** shows what the server or broker offers.
4. Say what each signal is used as: running, fault, good pieces, rejected pieces or measurement.

Addresses are typed as in the manual (`40001`, `30010.3`) or as `holding:0`. OPC UA uses node IDs such as `ns=2;s=Line1.Speed`.
Siemens S7 uses `DB10.DBW4`, `DB10.DBX0.3`, `M10.2` or `IW64`; for 64-bit values type the first byte, `DB10.DBB8`. MQTT uses the
topic, `plant/line1/speed`, and `plant/line1/state#motor.speed` for a value inside a JSON message.

Allen-Bradley uses tag names, `Line1_Speed`, `Counts[3]`, `Motor.Current`, `Status.5` or `Program:MainProgram.Speed`. SLC 500 and
MicroLogix use data files, `N7:0`, `F8:2`, `B3:1/4`, `T4:0.ACC` or `I:1/3`, and need a model with its own Ethernet port.

**S7-1200 and S7-1500** need PUT/GET access allowed under Protection, and *Optimized block access* turned off for each data block
you read. PUT/GET has no password, so keep the PLC in its own network.

**MQTT** brokers keep the last message of a machine that is off. After 10 minutes without a new one, a value counts as not
readable. Change the time at the connection, or enter 0 for devices that only send changes.

## Update

Update the app in Odoo, download the factory program again and unpack it over the old folder. The access key, passwords and
waiting readings stay. An older program goes on working, but can't read the types that are new.

## Add your own hardware

Copy `my_drivers/example.py`, implement `read()`, and choose the connection type *Own driver* in Odoo. The Odoo module
doesn't change.

## Rules worth knowing

- **Counters.** The first value is only a starting point. A counter that jumps back was reset, or started again at its
  highest value if you entered one. Pieces made while the program was off are included in the next reading.
- **Orders.** Pieces belong to the one work order in progress at the machine's work center. With two in progress, a person
  chooses. Confirming fills the quantity produced; it doesn't close the order. Products with serial numbers are refused.
- **Stops and work orders.** A stop with a reason counts as lost time of the work center. It doesn't pause the timer of a
  running work order.
- **Silence.** After a while without contact, a machine shows "No contact". If the program had kept its readings, the gap
  is filled in when they arrive.

## Security

Each program has its own access key. Odoo stores only a fingerprint of it. A key reaches the settings and readings of that
program and nothing else. Odoo addresses must use https, except on a private network. OPC UA and MQTT passwords stay on the factory
PC, and a changed OPC UA server certificate is refused. Keep PLCs off the internet, and keep emergency stops and interlocks in
the PLC or safety relay.

## Limits

Read only. No LOGO!, S7-200, PLC-5 or Sparkplug B, no other EtherNet/IP devices, and no controllers behind a second rack or network.
Readings arrive in seconds, not milliseconds. Tested against independent Modbus, OPC UA, S7 (Snap7), Allen-Bradley (ab_server, cpppo) and MQTT (Mosquitto, aMQTT) software, **not yet with
a real PLC**, and not on Enterprise.

## Roles

- **User**: sees machines, gives reasons for stops, acknowledges alarms. Confirming counts also needs Odoo's *Manufacturing* right.
- **Manager**: also sets up programs, connections, machines, signals and rules.

## Development

The source is in Odoo 19 form. `python3 scripts/make_series.py <17|18|19|20> <folder>` writes the module for one version.
Version differences are in `models/compat.py`. Keep `security/ir.access.csv` (Odoo 20) in step with
`ir.model.access.csv` and `ir_rule_data.xml`. Tests of the factory program: `pip install asyncua pymodbus pyserial paho-mqtt amqtt "python-snap7==2.0.2" pylogix pycomm3 cpppo`, then
`factory_tests/run.sh`.

## Usage reporting and update alerts

The app checks once a day for updates and critical fixes and shows them in *Machines > Updates & Alerts*. The daily report
contains an install ID, the Odoo address, company names and country, Odoo and app versions, user counts,
record counts for this app and an alert contact if you entered one. Never machine names, addresses, readings, production counts or access keys.
Turn it off on the same screen.
After an install or upgrade from Apps, an administrator is asked once for an email or phone number for update alerts and set-up help. *Skip* sends no contact details and you are not asked again. The daily usage report is separate: see it, or turn it off, in Updates & Alerts.
Each administrator gets one to-do per new version, removed after the upgrade.
