#!/usr/bin/env python3
"""Deploy tendril_agent.py to the Pico over the REPL, verify by sha256."""
import base64
import hashlib
import sys
import time

import serial

SRC = "/mnt/nvme-fast/cloud-stack/AI_OS_LINUX/tendril/tendril_agent.py"
DST = "/code.py"
PORT = "/dev/ttyACM0"

data = open(SRC, "rb").read()
want = hashlib.sha256(data).hexdigest()
print("src bytes=%d sha256=%s" % (len(data), want))

s = serial.Serial(PORT, 115200, timeout=0.3)
time.sleep(0.3)
s.write(b"\x03")
time.sleep(0.6)
s.reset_input_buffer()


def cmd(line, wait=0.25):
    s.write((line + "\r\n").encode())
    time.sleep(wait)


def drain():
    time.sleep(0.4)
    return s.read(65536).decode("utf-8", "replace")


# back up existing code.py
cmd("import os")
cmd("os.rename('/code.py','/code.py.bak')" if True else "")
print("backup:", drain()[-200:])

cmd("import binascii")
cmd("f=open('%s','w')" % DST)
drain()

b64 = base64.b64encode(data).decode()
CH = 120
n = 0
for i in range(0, len(b64), CH):
    cmd("f.write(binascii.a2b_base64('%s'))" % b64[i:i + CH], wait=0.06)
    n += 1
print("chunks sent:", n)

cmd("f.close()", wait=0.5)
drain()

cmd("import hashlib")
cmd("print('SHA:'+hashlib.sha256(open('%s','rb').read()).hexdigest())" % DST, wait=1.0)
out = drain()
print("device says:", [l for l in out.splitlines() if "SHA:" in l])

got = None
for l in out.splitlines():
    if "SHA:" in l:
        got = l.split("SHA:")[1].strip()
print("MATCH" if got == want else "MISMATCH got=%s want=%s" % (got, want))

if got != want:
    print("restoring backup")
    cmd("os.rename('/code.py.bak','/code.py')", wait=0.5)
    drain()
    s.close()
    sys.exit(1)

print("deployed; soft-reloading")
s.write(b"\x04")
time.sleep(3)
print(drain()[-1500:])
s.close()
