#!/usr/bin/env python3
"""Read-only Zaptec API client + CLI (Python 3.8+, standard library only).

Credentials come from environment variables or a `.env` file next to this script:
    ZAPTEC_USERNAME=you@example.com
    ZAPTEC_PASSWORD=...

Usage:
    python3 zaptec.py status                          # online/offline + charging state
    python3 zaptec.py sessions [--charger obfelden|zorten] [--from 2025-01-01] [--to 2026-01-01]
                               [--csv sessions.csv] [--json sessions.json]
"""
import argparse
import csv
import json
import re
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://api.zaptec.com"
USER_AGENT = "PasciZaptecApp/1.3"
HERE = Path(__file__).resolve().parent
TOKEN_CACHE = HERE / ".token.json"

# alias -> (charger ID, display name)
CHARGERS = {
    "obfelden": ("4ca8bcf1-838a-4338-b110-a00909f86f62", "Obfelden"),
    "zorten": ("3369e1a1-5c46-4c0e-9f3d-4b40ecbac524", "Zorten"),
}
NAME_BY_ID = {cid: name for cid, name in CHARGERS.values()}
ALIAS_BY_ID = {cid: alias for alias, (cid, _) in CHARGERS.items()}

OPERATION_MODES = {
    "0": "Unbekannt",
    "1": "Kein Fahrzeug verbunden",
    "2": "Fahrzeug verbunden – wartet",
    "3": "Lädt",
    "5": "Fahrzeug verbunden – beendet/pausiert",
}

SESSION_WINDOW_DAYS = 31  # query history month by month


class ZaptecError(Exception):
    pass


def _load_dotenv():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _parse_dt(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:  # trim fractional seconds to 6 digits for Python 3.9
        head, rest = s.split(".", 1)
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        frac, tz = rest[:i], rest[i:]
        s = head + "." + frac[:6].ljust(6, "0") + tz
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Zaptec:
    def __init__(self, username=None, password=None):
        _load_dotenv()
        self.username = username or os.environ.get("ZAPTEC_USERNAME")
        self.password = password or os.environ.get("ZAPTEC_PASSWORD")
        if not self.username or not self.password:
            raise ZaptecError("Set ZAPTEC_USERNAME and ZAPTEC_PASSWORD (env or .env file).")
        self._token = None
        self._expires = 0.0
        self._load_cached_token()

    # ---- auth -------------------------------------------------------------
    def _load_cached_token(self):
        try:
            data = json.loads(TOKEN_CACHE.read_text())
            if data.get("user") == self.username and data["expires"] > time.time() + 60:
                self._token, self._expires = data["token"], data["expires"]
        except (OSError, ValueError, KeyError):
            pass

    def _authenticate(self):
        body = urllib.parse.urlencode({
            "grant_type": "password", "username": self.username,
            "password": self.password, "scope": "openid",
        }).encode()
        req = urllib.request.Request(
            API + "/oauth/token", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT})
        data = self._send(req, auth=False)
        self._token = data["access_token"]
        self._expires = time.time() + int(data.get("expires_in", 3600))
        try:
            TOKEN_CACHE.write_text(json.dumps(
                {"user": self.username, "token": self._token, "expires": self._expires}))
            os.chmod(TOKEN_CACHE, 0o600)
        except OSError:
            pass

    # ---- http -------------------------------------------------------------
    def _send(self, req, auth=True, retries=3):
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries:
                    time.sleep(float(e.headers.get("Retry-After", 1)) * (attempt + 1))
                    continue
                if e.code == 401 and auth and attempt == 0:
                    self._authenticate()
                    req.headers["Authorization"] = "Bearer " + self._token
                    continue
                detail = e.read().decode(errors="replace")[:300]
                raise ZaptecError("HTTP {} on {}: {}".format(e.code, req.full_url.split("?")[0], detail))
            except urllib.error.URLError as e:
                raise ZaptecError("Network error: {}".format(e.reason))

    def get(self, path, params=None):
        if not self._token or time.time() > self._expires - 60:
            self._authenticate()
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self._token,
            "Accept": "application/json", "User-Agent": USER_AGENT})
        return self._send(req)

    # ---- state ------------------------------------------------------------
    def status(self, charger_id, users=None):
        """users: optional {user_id: {"name":..., "email":..., "card":...}} to resolve who is charging."""
        info = self.get("/api/chargers/" + charger_id) or {}
        rows = self.get("/api/chargers/{}/state".format(charger_id)) or []
        s = {r["StateId"]: r.get("ValueAsString") for r in rows}
        ts = {r["StateId"]: r.get("Timestamp") for r in rows}

        def num(sid):
            try:
                return float(s.get(sid))
            except (TypeError, ValueError):
                return None

        mode = str(s.get(710) or info.get("OperatingMode") or "0")
        online = (s.get(-2) == "1") if -2 in s else bool(info.get("IsOnline"))
        # who is charging: state 722 = authentication code of the current session, e.g. "ble-<user-id>"
        auth = s.get(722) if mode in ("2", "3", "5") else None
        user, via = None, None
        if auth:
            kind, _, ident = str(auth).partition("-") if re.match(r"^[a-z]+-", str(auth)) else ("", "", str(auth))
            via = {"ble": "App (Bluetooth)", "app": "App", "nfc": "Ladekarte", "rfid": "Ladekarte"}.get(kind.lower(), kind or None)
            hit = (users or {}).get(ident.lower()) or (users or {}).get(str(auth).lower())
            if hit:
                user = hit.get("name")
                if hit.get("card") and kind.lower() in ("nfc", "rfid"):
                    via = "Ladekarte " + hit["card"]
        return {
            "user": user,
            "auth_via": via,
            "auth_known": bool(user),
            "id": charger_id,
            "name": NAME_BY_ID.get(charger_id) or info.get("Name") or charger_id,
            "portal_name": info.get("Name"),
            "online": online,
            "online_since": ts.get(-2),
            "mode": mode,
            "mode_text": OPERATION_MODES.get(mode, "Modus " + mode),
            "mode_since": ts.get(710),
            "power_kw": round((num(513) or 0) / 1000, 2),
            "session_kwh": num(553),
            "current_a": [num(507), num(508), num(509)],
            "charge_current_set_a": num(708),
            "signal": num(809),
            "firmware": s.get(911),
        }

    # ---- sessions ---------------------------------------------------------
    def sessions(self, charger_id, start, end):
        """All archived sessions for a charger whose end time is in [start, end)."""
        out, win_start = [], start
        while win_start < end:
            win_end = min(win_start + timedelta(days=SESSION_WINDOW_DAYS), end)
            cursor = None
            while True:
                params = {"ChargerId": charger_id, "From": _iso(win_start), "To": _iso(win_end),
                          "PageSize": 200, "Order": 0}
                if cursor:
                    params["Cursor"] = cursor
                page = self.get("/api/sessions/archived", params) or {}
                out.extend(page.get("sessions") or [])
                cursor = page.get("cursor")
                if not (page.get("hasMore") and cursor):
                    break
            win_start = win_end
        import costs
        return [costs.apply(enrich(s), ALIAS_BY_ID.get(charger_id), _parse_dt) for s in out]


def enrich(s):
    """Flatten an archived session and add derived values."""
    start, endt = _parse_dt(s.get("startDateTime")), _parse_dt(s.get("endDateTime"))
    dur_h = (endt - start).total_seconds() / 3600 if start and endt else None
    energy = s.get("energy") or 0.0

    # Energy readings: each value is the energy charged in the interval ENDING at its timestamp
    # (from the previous reading). Their sum equals the session total.
    pts = sorted(((_parse_dt(p["timestamp"]), p.get("energy") or 0.0)
                  for p in (s.get("energyDetails") or []) if p.get("timestamp")),
                 key=lambda x: x[0])
    intervals = []
    for (t0, _), (t1, e1) in zip(pts, pts[1:]):
        if t1 > t0 and e1 > 0.0005:
            intervals.append({"t0": _iso(t0), "t1": _iso(t1), "kwh": round(e1, 4),
                              "kw": round(e1 / ((t1 - t0).total_seconds() / 3600), 2)})
    # peak power: prefer intervals >= 15 min (very short intervals give noisy kW values); max 22 kW (Zaptec Pro/Go)
    long_iv = [x["kw"] for x in intervals if (_parse_dt(x["t1"]) - _parse_dt(x["t0"])).total_seconds() >= 900]
    peak_kw = min(22.0, max(long_iv or [x["kw"] for x in intervals], default=0)) or None
    user = s.get("authorizedUser") or {}
    flags = [k for k in ("aborted", "offline", "voided", "stoppedByRfid", "signed",
                         "ocppNative", "externallyAbandoned") if s.get(k)]
    return {
        "id": s.get("id"),
        "charger": NAME_BY_ID.get(s.get("chargerId"), s.get("deviceName")),
        "chargerId": s.get("chargerId"),
        "deviceId": s.get("deviceId"),
        "deviceName": s.get("deviceName"),
        "installationName": s.get("installationName"),
        "start": s.get("startDateTime"),
        "end": s.get("endDateTime"),
        "recognized": s.get("recognizedDateTime"),
        "duration_h": round(dur_h, 3) if dur_h is not None else None,
        "energy_kwh": round(energy, 3),
        "avg_kw": round(energy / dur_h, 2) if dur_h else None,
        "peak_kw": peak_kw,
        "user": user.get("fullName"),
        "userId": user.get("id"),
        "userEmail": user.get("email"),
        "tokenName": s.get("tokenName"),
        "externalId": s.get("externalId"),
        "firmware": s.get("chargerFirmwareVersion"),
        "flags": ",".join(flags),
        "reliableClock": s.get("reliableClock"),
        "replacedBySessionId": s.get("replacedBySessionId"),
        "energy_points": len(pts),
        "energyDetails": [{"t": _iso(t), "kwh": e} for t, e in pts],
        "intervals": intervals,
        "sessionSignature": s.get("sessionSignature"),
    }


CSV_FIELDS = ["charger", "start", "end", "duration_h", "energy_kwh", "cost_chf", "cost_chf_excl_vat",
              "price_rp_kwh", "tariff_split", "tariff_source", "charge_start_calc", "charge_end_calc",
              "charge_h_calc", "avg_kw", "peak_kw", "user",
              "userEmail", "tokenName", "flags", "reliableClock", "firmware", "deviceName",
              "installationName", "externalId", "energy_points", "id", "chargerId",
              "replacedBySessionId", "recognized"]


def write_csv(sessions, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM -> opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore", delimiter=";")
        w.writeheader()
        w.writerows(sessions)


def resolve(alias):
    if alias is None:
        return [cid for cid, _ in CHARGERS.values()]
    a = alias.lower()
    return [CHARGERS[a][0]] if a in CHARGERS else [alias]


def main(argv):
    p = argparse.ArgumentParser(description="Zaptec status & charging history (read-only)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("tariffs", help="show tariffs per station and year")
    sub.add_parser("check-tariffs", help="look for newly published price lists")
    sp = sub.add_parser("sessions")
    sp.add_argument("--charger", help="obfelden, zorten or a charger ID (default: both)")
    sp.add_argument("--from", dest="start", default="2019-01-01", help="YYYY-MM-DD (default 2019-01-01)")
    sp.add_argument("--to", dest="end", help="YYYY-MM-DD, exclusive (default: now)")
    sp.add_argument("--csv", help="write CSV (semicolon-separated, Excel-friendly)")
    sp.add_argument("--json", help="write full JSON incl. energy readings")
    a = p.parse_args(argv[1:])

    if a.cmd in ("tariffs", "check-tariffs"):
        import costs
        if a.cmd == "tariffs":
            print("{:<9} {:<5} {:<7} {:>9} {:>9}  {}".format("Station", "Jahr", "Zeit", "exkl.MWST", "inkl.MWST", "Quelle"))
            for al, y, lab, ex, inc, src in costs.overview():
                print("{:<9} {:<5} {:<7} {:>9.2f} {:>9.2f}  {}".format(al, y, lab, ex, inc, src))
        else:
            for r in costs.check_published():
                if r["in_tariffs"]:
                    state = "eingetragen"
                elif not r["online"]:
                    state = "noch nicht publiziert"
                elif r["valid_year"] and r["valid_year"] != r["year"]:
                    state = "Datei online, enthält aber Tarife {} (noch nicht neu)".format(r["valid_year"])
                elif r["valid_year"] == r["year"]:
                    state = "NEU – bitte in tariffs.json eintragen"
                else:
                    state = "Datei online – bitte prüfen"
                print("{:<9} {}  {:<38} {}".format(r["charger"], r["year"], state, r["url"] if r["online"] else ""))
        return 0
    z = Zaptec()
    if a.cmd == "status":
        for _, (cid, _) in CHARGERS.items():
            st = z.status(cid)
            print("{:<10} {:<8} {:<38} {:>6} kW".format(
                st["name"], "online" if st["online"] else "OFFLINE", st["mode_text"], st["power_kw"]))
        return 0

    start = _parse_dt(a.start + "T00:00:00")
    end = _parse_dt(a.end + "T00:00:00") if a.end else datetime.now(timezone.utc) + timedelta(minutes=1)
    allsess = []
    for cid in resolve(a.charger):
        allsess += z.sessions(cid, start, end)
    allsess.sort(key=lambda s: s["start"] or "")
    for s in allsess:
        print("{:<9} {}  {:>6.2f} h  {:>7.2f} kWh  CHF {:>7}  peak {:>5} kW  {} {}".format(
            s["charger"] or "", (s["start"] or "")[:16].replace("T", " "), s["duration_h"] or 0,
            s["energy_kwh"], "{:.2f}".format(s["cost_chf"]) if s.get("cost_chf") is not None else "–",
            s["peak_kw"] if s["peak_kw"] is not None else "–",
            (s["user"] or "") + (" [Karte " + s["tokenName"] + "]" if s["tokenName"] else ""), ("[" + s["flags"] + "]") if s["flags"] else ""))
    print("\n{} sessions, {:.1f} kWh, CHF {:.2f} total (inkl. MWST)".format(
        len(allsess), sum(s["energy_kwh"] for s in allsess), sum(s.get("cost_chf") or 0 for s in allsess)))
    if a.csv:
        write_csv(allsess, a.csv)
        print("CSV written:", a.csv)
    if a.json:
        Path(a.json).write_text(json.dumps(allsess, indent=2, ensure_ascii=False))
        print("JSON written:", a.json)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except ZaptecError as e:
        print("Error:", e, file=sys.stderr)
        sys.exit(1)
