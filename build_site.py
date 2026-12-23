#!/usr/bin/env python3
"""Build the static, password-encrypted site for GitHub Pages.

Env: ZAPTEC_USERNAME, ZAPTEC_PASSWORD (Zaptec login), SITE_PASSWORD (page password).
Output: site/index.html + site/data.enc.json (AES-256-GCM, key = PBKDF2-SHA256(SITE_PASSWORD)).
"""
import base64
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

import zaptec
from zaptec import CHARGERS, Zaptec, ZaptecError

HERE = Path(__file__).resolve().parent
OUT = HERE / "site"
ITERATIONS = 310_000
DROP = {"energyDetails", "sessionSignature"}  # not needed by the page, keeps the file small


def encrypt(payload: bytes, password: str) -> dict:
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=SHA256(), length=32, salt=salt, iterations=ITERATIONS).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, payload, None)  # ciphertext || 16-byte tag (WebCrypto format)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"v": 1, "alg": "AES-256-GCM", "kdf": "PBKDF2-SHA256", "iter": ITERATIONS,
            "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


def main():
    password = os.environ.get("SITE_PASSWORD")
    if not password:
        sys.exit("SITE_PASSWORD fehlt")
    z = Zaptec()

    start = datetime(2019, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    sessions = []
    for cid, _ in CHARGERS.values():
        sessions += z.sessions(cid, start, end)
    sessions.sort(key=lambda s: s["start"] or "", reverse=True)

    # known users (newest first) to resolve who is charging right now
    users = {}
    for s in sessions:
        uid = (s.get("userId") or "").lower()
        if uid and uid not in users:
            users[uid] = {"name": s.get("user"), "card": s.get("tokenName")}

    status = []
    for cid, name in CHARGERS.values():
        try:
            status.append(z.status(cid, users))
        except ZaptecError as e:
            status.append({"id": cid, "name": name, "error": str(e)})

    sessions = [{k: v for k, v in s.items() if k not in DROP | {"userId"}} for s in sessions]

    paid_file = HERE / "paid.json"
    paid = {k: v for k, v in json.loads(paid_file.read_text(encoding="utf-8")).items()
            if not k.startswith("_")} if paid_file.exists() else {}
    payload = json.dumps({"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "status": status, "sessions": sessions, "paid": paid}, ensure_ascii=False).encode()

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    (OUT / "data.enc.json").write_text(json.dumps(encrypt(payload, password)))
    html = (HERE / "index.html").read_text(encoding="utf-8")
    html = html.replace("<script>\nconst $ =", "<script>window.ZAPTEC_STATIC = true;</script>\n<script>\nconst $ =", 1)
    (OUT / "index.html").write_text(html, encoding="utf-8")
    (OUT / ".nojekyll").write_text("")
    if (HERE / "icons").exists():
        shutil.copytree(HERE / "icons", OUT / "icons")
    print("Site gebaut: {} Sitzungen, {} kB verschlüsselt".format(
        len(sessions), (OUT / "data.enc.json").stat().st_size // 1024))


if __name__ == "__main__":
    main()
