#!/usr/bin/env python3
"""Tiny local, read-only web app: charger state + charging history.

    python3 app.py            # then open http://127.0.0.1:8765

Credentials stay in this process; the browser only talks to localhost.
"""
import io
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import zaptec
from zaptec import CHARGERS, Zaptec, ZaptecError

HOST = os.environ.get("APP_HOST", "127.0.0.1")
PORT = int(os.environ.get("APP_PORT", "8765"))
STATUS_CACHE_S = 15
SESSION_CACHE_S = 300
INDEX = Path(__file__).resolve().parent / "index.html"

client = Zaptec()
_cache = {}


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def get_status():
    out = []
    for cid, name in CHARGERS.values():
        try:
            out.append(client.status(cid))
        except ZaptecError as e:
            out.append({"id": cid, "name": name, "error": str(e)})
    return out


def get_sessions(alias, start, end):
    ids = zaptec.resolve(alias) if alias else [cid for cid, _ in CHARGERS.values()]
    ids = [i for i in ids if i in zaptec.NAME_BY_ID]  # only your chargers
    res = []
    for cid in ids:
        res += client.sessions(cid, start, end)
    res.sort(key=lambda s: s["start"] or "", reverse=True)
    return res


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, payload):
        self._send(code, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/status":
                ttl = 0 if "force" in q else STATUS_CACHE_S
                return self._json(200, cached("status", ttl, get_status))
            if u.path in ("/api/sessions", "/api/sessions.csv"):
                start = zaptec._parse_dt(q.get("from", "2019-01-01") + "T00:00:00")
                end = (zaptec._parse_dt(q["to"] + "T00:00:00") + timedelta(days=1)) if q.get("to") \
                    else datetime.now(timezone.utc) + timedelta(minutes=1)
                alias = q.get("charger") or None
                key = ("sessions", alias, start.isoformat(), end.date().isoformat())
                ttl = 0 if "force" in q else SESSION_CACHE_S
                data = cached(key, ttl, lambda: get_sessions(alias, start, end))
                if u.path.endswith(".csv"):
                    buf = io.StringIO()
                    import csv
                    w = csv.DictWriter(buf, fieldnames=zaptec.CSV_FIELDS, extrasaction="ignore", delimiter=";")
                    w.writeheader()
                    w.writerows(data)
                    return self._send(200, ("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8",
                                      {"Content-Disposition": 'attachment; filename="ladesessions.csv"'})
                return self._json(200, data)
            self._json(404, {"error": "not found"})
        except ZaptecError as e:
            self._json(502, {"error": str(e)})
        except ValueError as e:
            self._json(400, {"error": "Ungültiges Datum: {}".format(e)})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))


if __name__ == "__main__":
    print("Zaptec app on http://{}:{}".format(HOST, PORT))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
