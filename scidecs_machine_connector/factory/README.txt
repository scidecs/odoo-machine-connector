SCIDECS MACHINE CONNECTOR - FACTORY PROGRAM

What it is
  A small program for one PC in the factory. It reads PLCs, meters and SCADA systems and sends the readings to Odoo.
  It only reads. It has no code that writes to a machine, and it opens no port on this PC.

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
  1. python3 -m pip install -r requirements.txt   (not needed if you only use Modbus TCP)
  2. python3 machine_program.py setup
  3. python3 machine_program.py
  4. To start it with the computer, see scidecs-machine.service.

Useful commands
  python machine_program.py check        read every connection once and show the values
  python machine_program.py password 4   save the OPC UA password of connection 4 on this PC only
  python machine_program.py setup        new Odoo address or access key

Files it makes
  config.json (address and access key), passwords.json, readings.db (waiting readings), machine_program.log.
  Keep config.json and passwords.json private.

Safety
  Keep PLCs off the internet. Give this PC the network access it needs and nothing more. Emergency stops, guards and
  interlocks belong in the PLC or safety relay, never in Odoo.

Help: hello@scidecs.com, WhatsApp +91 80951 95951
