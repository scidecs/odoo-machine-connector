SCIDECS MACHINE CONNECTOR - FACTORY PROGRAM

What it is
  A small program for one PC in the factory. It reads PLCs, meters and SCADA systems and sends the readings to Odoo.
  It only reads. It never sends a write command to a machine, and it opens no port on this PC.

What it needs
  Windows 10 or later, or Linux, with Python 3.9 or later. The PC must reach the machines and your Odoo address.
  Leave the PC on. While Odoo can't be reached, readings are kept on this PC and sent later.

Windows
  1. Install Python from python.org and tick "Add python.exe to PATH".
  2. Unpack this folder, for example to C:\ScidecsMachine.
  3. Double-click start.bat. The first time it asks for the access key from Odoo
     (Machines > Configuration > Factory Programs > New Access Key).
  4. When it works, right-click install_windows.bat and choose Run as administrator.
     The program then starts with Windows.

Linux
  1. python3 -m pip install -r requirements.txt   (not needed if you only use Modbus TCP or Siemens S7)
  2. python3 machine_program.py setup
  3. python3 machine_program.py
  4. To start it with the computer, see scidecs-machine.service.

Update
  1. Stop the program. If it starts with Windows: schtasks /end /tn "Scidecs Machine Connector"
  2. Download it again from Odoo and unpack it over this folder. Your access key, passwords and waiting readings stay.
  3. Windows: double-click start.bat once, which also installs new packages. Linux: python3 -m pip install -r requirements.txt
  4. Restart the PC, or start the program as before.

Siemens S7
  S7-300, 400, 1200 and 1500 over the network. On an S7-1200 or S7-1500, two settings in TIA Portal are needed:
  allow PUT/GET access under Protection, and turn off Optimized block access for each data block you want to read.
  PUT/GET has no password. Anyone in the same network can then use it, so keep the PLC in its own network.

Allen-Bradley
  ControlLogix, CompactLogix and Micro800 by tag name. A tag can be read if its External Access is Read/Write or Read Only.
  SLC 500 and MicroLogix by data file address, such as N7:0. They need a model with its own Ethernet port.
  The program only reads. EtherNet/IP has no password, so keep the controller in its own network.

MQTT
  The program only listens. If your broker uses its own certificate, save the CA as broker_ca.pem in this folder.

Useful commands
  python machine_program.py check        read every connection once and show the values
  python machine_program.py password 4   save the password of connection 4 on this PC only (OPC UA, MQTT)
  python machine_program.py setup        new Odoo address or access key

Files it makes
  config.json (address and access key), passwords.json, readings.db (waiting readings), machine_program.log.
  Keep config.json and passwords.json private.

Safety
  Keep PLCs off the internet. Give this PC the network access it needs and nothing more. Emergency stops, guards and
  interlocks belong in the PLC or safety relay, never in Odoo.

Help: hello@scidecs.com, WhatsApp +91 80951 95951
