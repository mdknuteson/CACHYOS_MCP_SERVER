#!/usr/bin/env python3
"""NanoKVM client: login, grab frame, send HID input."""
import base64, hashlib, os, sys, json, time, urllib.parse, urllib.request, http.cookiejar
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HOST = "http://192.168.8.175"
USER, PW = "aicockpit", "Kitty!glitter"
KEY = "nanokvm-sipeed-2024"


def _evp(pw, salt, klen=32, ivlen=16):
    d = b""; prev = b""
    while len(d) < klen + ivlen:
        prev = hashlib.md5(prev + pw + salt).digest(); d += prev
    return d[:klen], d[klen:klen + ivlen]


def _enc(pt, pp):
    salt = os.urandom(8); key, iv = _evp(pp.encode(), salt)
    pad = 16 - (len(pt.encode()) % 16)
    data = pt.encode() + bytes([pad]) * pad
    c = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(b"Salted__" + salt + c.update(data) + c.finalize()).decode()


class KVM:
    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        body = json.dumps({"username": USER,
                           "password": urllib.parse.quote(_enc(PW, KEY), safe="")}).encode()
        self.op.open(urllib.request.Request(HOST + "/api/auth/login", data=body,
                     headers={"Content-Type": "application/json"}), timeout=10).read()

    def get(self, path, timeout=10):
        return self.op.open(HOST + path, timeout=timeout)

    def post(self, path, obj=None, timeout=10):
        body = json.dumps(obj or {}).encode()
        return self.op.open(urllib.request.Request(HOST + path, data=body,
                            headers={"Content-Type": "application/json"}), timeout=timeout)

    def frame(self, out, timeout=20):
        r = self.get("/api/stream/mjpeg", timeout=timeout)
        buf = b""
        while True:
            ch = r.read(1)
            if not ch:
                break
            buf += ch
            if buf.endswith(b"\xff\xd9"):
                i = buf.rfind(b"\xff\xd8")
                if i >= 0:
                    open(out, "wb").write(buf[i:])
                    r.close()
                    return len(buf) - i
        r.close()
        return 0

    def key(self, seq):
        for k in seq:
            self.post("/api/hid/events/send_key", {"key": k})
            time.sleep(0.08)

    def type_text(self, text):
        self.post("/api/hid/events/send_text", {"text": text})
        time.sleep(0.1)


if __name__ == "__main__":
    cmd = sys.argv[1]
    k = KVM()
    if cmd == "frame":
        print("bytes:", k.frame(sys.argv[2]))
    elif cmd == "keys":
        k.key(sys.argv[2:])
        print("sent", sys.argv[2:])
    elif cmd == "text":
        k.type_text(sys.argv[2])
        print("typed")
    elif cmd == "info":
        print(k.get("/api/vm/info").read().decode())
