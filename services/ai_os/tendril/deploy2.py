#!/usr/bin/env python3
"""Robust deploy: prompt-synced chunked write, CRC32 verify, atomic rename."""
import base64
import binascii
import sys
import time

import serial

SRC = "/mnt/nvme-fast/cloud-stack/AI_OS_LINUX/tendril/tendril_agent.py"
TMP = "/agent.tmp"
DST = "/code.py"
PORT = "/dev/ttyACM0"

data = open(SRC, "rb").read()
want = "%08x" % (binascii.crc32(data) & 0xFFFFFFFF)
print("src bytes=%d crc32=%s" % (len(data), want), flush=True)

s = serial.Serial(PORT, 115200, timeout=0.1)
time.sleep(0.3)
s.write(b"\x03")
time.sleep(0.8)
s.reset_input_buffer()


def sync(line, timeout=6.0):
    """Send a line and wait for the next >>> prompt."""
    s.write((line + "\r\n").encode())
    dl = time.monotonic() + timeout
    buf = b""
    while time.monotonic() < dl:
        buf += s.read(256)
        if buf.rstrip().endswith(b">>>"):
            return buf.decode("utf-8", "replace")
    return buf.decode("utf-8", "replace")


sync("import os, binascii")
sync("f=open('%s','wb')" % TMP)

b64 = base64.b64encode(data).decode()
CH = 96
n = 0
for i in range(0, len(b64), CH):
    sync("f.write(binascii.a2b_base64('%s'))" % b64[i:i + CH])
    n += 1
print("chunks:", n, flush=True)

sync("f.close()")
sync("del f")

out = sync("print('CRC:'+'%08x' % (binascii.crc32(open('%s','rb').read()) & 0xFFFFFFFF))" % TMP, timeout=8)
got = None
for l in out.splitlines():
    if "CRC:" in l:
        got = l.split("CRC:")[1].strip()[:8]
print("device crc=%s want=%s -> %s" % (got, want, "MATCH" if got == want else "MISMATCH"), flush=True)

if got != want:
    print("FAILED, leaving original code.py intact", flush=True)
    s.close()
    sys.exit(1)

sync("os.rename('%s','%s')" % (TMP, DST))
print("renamed into place", flush=True)
sync("import supervisor")
s.write(b"supervisor.reload()\r\n")
time.sleep(4)
print(s.read(65536).decode("utf-8", "replace")[-1200:], flush=True)
s.close()
print("DEPLOY_OK", flush=True)
