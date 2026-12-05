"""Session cost calculation based on public electricity tariffs (tariffs.json + ElCom open data)."""
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")
except Exception:  # pragma: no cover
    TZ = timezone(timedelta(hours=1))

HERE = Path(__file__).resolve().parent
TARIFFS_FILE = HERE / "tariffs.json"
ELCOM_CACHE = HERE / ".elcom_cache.json"
LINDAS = "https://cached.lindas.admin.ch/query"
SLICE = timedelta(minutes=1)

_tariffs = None
_elcom = None


def tariffs():
    global _tariffs
    if _tariffs is None:
        _tariffs = json.loads(TARIFFS_FILE.read_text(encoding="utf-8"))
    return _tariffs


def reload():
    global _tariffs
    _tariffs = None


# ---- ElCom (public, per municipality & year) ------------------------------
def _fetch_elcom(bfs_list):
    values = " ".join("<https://ld.admin.ch/municipality/{}>".format(b) for b in bfs_list)
    query = """
PREFIX cube: <https://cube.link/>
PREFIX strom: <https://energy.ld.admin.ch/elcom/electricityprice/dimension/>
SELECT ?municipality ?period ?total WHERE {
  <https://energy.ld.admin.ch/elcom/electricityprice> cube:observationSet/cube:observation ?o .
  ?o strom:period ?period ; strom:municipality ?municipality ; strom:category ?cat ;
     strom:product <https://energy.ld.admin.ch/elcom/electricityprice/product/standard> ; strom:total ?total .
  VALUES ?municipality { %s }
  FILTER(?cat = <https://energy.ld.admin.ch/elcom/electricityprice/category/H4>)
}""" % values
    req = urllib.request.Request(LINDAS, data=urllib.parse.urlencode({"query": query}).encode(),
                                 headers={"Accept": "application/sparql-results+json",
                                          "User-Agent": "PasciZaptecApp/1.2"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.loads(r.read())["results"]["bindings"]
    out = {}
    for row in rows:
        bfs = row["municipality"]["value"].rsplit("/", 1)[-1]
        out.setdefault(bfs, {})[str(row["period"]["value"])[:4]] = float(row["total"]["value"])
    return out


def elcom():
    """{bfs: {year: Rp/kWh excl. VAT}} — live (cached 7 days) with offline fallback."""
    global _elcom
    if _elcom is not None:
        return _elcom
    data = {k: dict(v) for k, v in tariffs()["elcom_fallback"].items() if not k.startswith("_")}
    try:
        cache = json.loads(ELCOM_CACHE.read_text())
        if time.time() - cache["t"] < 7 * 86400:
            for k, v in cache["data"].items():
                data.setdefault(k, {}).update(v)
            _elcom = data
            return data
    except (OSError, ValueError, KeyError):
        pass
    try:
        bfs = [str(c["bfs"]) for c in tariffs()["chargers"].values()]
        live = _fetch_elcom(bfs)
        for k, v in live.items():
            data.setdefault(k, {}).update(v)
        ELCOM_CACHE.write_text(json.dumps({"t": time.time(), "data": live}))
    except Exception:
        pass  # offline -> embedded fallback values
    _elcom = data
    return data


# ---- rate lookup ------------------------------------------------------------
def _hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _match(rule, local):
    if "months" in rule and local.month not in rule["months"]:
        return False
    if "days" in rule and local.weekday() not in rule["days"]:
        return False
    if "from" in rule:
        mins = local.hour * 60 + local.minute
        if not (_hm(rule["from"]) <= mins < _hm(rule.get("to", "24:00"))):
            return False
    return True


def vat(year):
    v = tariffs()["vat_percent"]
    return v.get(str(year), v["default"]) / 100.0


def rate_at(alias, when_utc):
    """(rate Rp/kWh excl. VAT, label, source) for a charger at a given time."""
    cfg = tariffs()["chargers"][alias]
    local = when_utc.astimezone(TZ)
    year = str(local.year)
    y = cfg["years"].get(year)
    if y:
        for rule in y["rules"]:
            if _match(rule, local):
                return rule["rate"], rule.get("label", ""), y["source"]
    ec = elcom().get(str(cfg["bfs"]), {})
    if year in ec:
        return ec[year], "Ø", "ElCom {} {} (H4-Durchschnitt)".format(cfg["municipality"], year)
    known = sorted(cfg["years"])
    if known and year > known[-1]:  # future year: reuse newest official tariff structure
        y = cfg["years"][known[-1]]
        for rule in y["rules"]:
            if _match(rule, local):
                return rule["rate"], rule.get("label", ""), "Schätzung {} = {}".format(year, y["source"])
    if ec:  # newest known ElCom year as last resort
        last = max(ec)
        return ec[last], "Ø", "ElCom {} {} (Schätzung, kein Tarif für {})".format(cfg["municipality"], last, year)
    return None, "", "kein Tarif"


# ---- tariff overview & check for newly published price lists -------------------
PUBLISHED_URLS = {
    "obfelden": "https://www.ekz.ch/dam/ekz/angebote/strom/tarife/tarife-{y}/ekz-tarife-privatkunden-{y}.pdf",
    "zorten": "https://www.vazobervaz.ch/assets/Uploads/Gemeinde-Vazobervaz-Werke-Strompreisliste-{y}.pdf",
}


def overview():
    """Rows (alias, year, label, rate excl. VAT, rate incl. VAT, source)."""
    rows = []
    for alias, cfg in tariffs()["chargers"].items():
        ec = elcom().get(str(cfg["bfs"]), {})
        years = sorted(set(cfg["years"]) | set(ec))
        for y in years:
            if y in cfg["years"]:
                for r in cfg["years"][y]["rules"]:
                    rows.append((alias, y, r.get("label", ""), r["rate"], round(r["rate"] * (1 + vat(y)), 2),
                                 cfg["years"][y]["source"]))
            else:
                rows.append((alias, y, "Ø", ec[y], round(ec[y] * (1 + vat(y)), 2), "ElCom H4-Durchschnitt"))
    return rows


def _pdf_valid_year(data):
    """Year the price list is valid for, read from the PDF text (needs pypdf; None if unknown)."""
    try:
        import io, re
        import pypdf
        text = " ".join((pg.extract_text() or "") for pg in pypdf.PdfReader(io.BytesIO(data)).pages[:3])
        m = re.search(r"(?:Gültig ab|tritt am) 1\. Januar (\d{4})", text)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def check_published(years_ahead=2):
    """Which next-year price lists are online but not yet in tariffs.json?"""
    out = []
    this_year = datetime.now().year
    for alias, tmpl in PUBLISHED_URLS.items():
        have = tariffs()["chargers"][alias]["years"]
        for y in range(this_year, this_year + years_ahead + 1):
            url = tmpl.format(y=y)
            online, valid_year = False, None
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "PasciZaptecApp/1.2"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
                online = data.startswith(b"%PDF")
                if online:
                    valid_year = _pdf_valid_year(data)
            except Exception:
                pass
            out.append({"charger": alias, "year": y, "online": online, "valid_year": valid_year,
                        "in_tariffs": str(y) in have, "url": url})
    return out


# ---- session cost ------------------------------------------------------------
def _even_slices(start, end, total):
    if not end or end <= start:
        return [(start, total)]
    n = max(1, int((end - start) / SLICE + 0.999))
    step = (end - start) / n
    return [(start + step * (i + 0.5), total / n) for i in range(n)]


def _model():
    m = tariffs().get("charging_model", {})
    return m.get("method", "measured"), float(m.get("power_kw", 11))


def _fixed_window(session, parse_dt):
    start, plug_end = parse_dt(session.get("start")), parse_dt(session.get("end"))
    if not start:
        return None
    _, kw = _model()
    end = start + timedelta(hours=(session.get("energy_kwh") or 0.0) / kw)
    if plug_end and end > plug_end:  # cannot charge longer than plugged in
        end = plug_end
    return [(start, end, session.get("energy_kwh") or 0.0)]


def _measured_intervals(session, parse_dt):
    """[(t0, t1, kWh)] actual charging slots from the charger's readings.
    Readings are (mostly) hourly energy amounts; within each reading interval the energy is
    placed from the interval start at the session's peak power (the car charges flat out,
    then stops), so a partly-used hour does not smear energy over the whole hour."""
    iv = [(parse_dt(x["t0"]), parse_dt(x["t1"]), x["kwh"]) for x in session.get("intervals") or []]
    if not iv:
        return None
    _, kw = _model()
    peak = max(session.get("peak_kw") or 0, 1.0)
    out = []
    for t0, t1, e in iv:
        dur = timedelta(hours=e / peak)
        out.append((t0, min(t1, t0 + dur), e))
    measured = sum(x[2] for x in out)
    total = session.get("energy_kwh") or measured
    k = total / measured if measured else 1.0  # scale to the official session total
    return [(a, b, e * k) for a, b, e in out]


def intervals(session, parse_dt):
    """Charging intervals + model description."""
    method, kw = _model()
    if method != "fixed_power":
        iv = _measured_intervals(session, parse_dt)
        if iv:
            return iv, "gemessen (stündliche Zählerstände)"
    return _fixed_window(session, parse_dt) or [], "geschätzt: {:g} kW ab Einstecken (keine Messwerte)".format(kw)


def _energy_slices(session, parse_dt):
    out = []
    for a, b, e in intervals(session, parse_dt)[0]:
        out += _even_slices(a, b, e)
    return out


def apply(session, alias, parse_dt):
    """Adds cost fields to an enriched session dict (in place) and returns it."""
    if alias not in tariffs()["chargers"]:
        return session
    net, gross, split, sources = 0.0, 0.0, {}, []
    missing = False
    for t, kwh in _energy_slices(session, parse_dt):
        rate, label, src = rate_at(alias, t)
        if rate is None:
            missing = True
            continue
        n = kwh * rate / 100.0
        net += n
        gross += n * (1 + vat(t.astimezone(TZ).year))
        split[label] = split.get(label, 0.0) + kwh
        if src not in sources:
            sources.append(src)
    e = session.get("energy_kwh") or 0.0
    session["cost_chf"] = round(gross, 2) if not missing or gross else None
    session["cost_chf_excl_vat"] = round(net, 2) if not missing or net else None
    session["price_rp_kwh"] = round(gross / e * 100, 2) if e and gross else None
    session["tariff_split"] = ", ".join("{} {:.1f} kWh".format(k, v) for k, v in split.items() if k)
    session["tariff_kwh"] = {k: round(v, 3) for k, v in split.items()}
    iv, model = intervals(session, parse_dt)
    if iv:
        # main charging window: ignore small trailing top-ups (< 3 % of the session energy)
        tot, rest, last = sum(x[2] for x in iv), 0.0, len(iv) - 1
        while last > 0 and rest + iv[last][2] < 0.03 * tot:
            rest += iv[last][2]
            last -= 1
        cs, ce = iv[0][0], iv[last][1]
        session["charge_start_calc"] = cs.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        session["charge_end_calc"] = ce.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        session["charge_h_calc"] = round(sum((b - a).total_seconds() for a, b, _ in iv) / 3600, 3)
        session["avg_kw"] = round(tot / session["charge_h_calc"], 2) if session["charge_h_calc"] else None
    else:
        session["charge_start_calc"] = session["charge_end_calc"] = session["charge_h_calc"] = None
    session["charge_model"] = model
    session["charge_measured"] = model.startswith("gemessen")
    session["tariff_source"] = " | ".join(sources)
    return session
