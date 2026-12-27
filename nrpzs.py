# -*- coding: utf-8 -*-
"""
Zdravotnictví z NRPZS (ÚZIS, otevřená data NR-01-06 – místa poskytování zdravotních služeb).
Bez závislosti na arcpy. fetch_nrpzs(bbox, cache_dir) -> [{id,name,lat,lon,classes}]
Třídy shodné s osm_classes.classify_health. Mapování oborů na skupiny 1–5 je NÁVRH k ověření podle metodiky.
"""
import csv
import io
import math
import os
import re
import time

import requests

NRPZS_URL = ("https://datanzis.uzis.gov.cz/data/NR-01-NRPZS/NR-01-06/"
             "Otevrena-data-NR-01-06-nrpzs-mista-poskytovani-zdravotnich-sluzeb.csv")
CACHE_NAME = "nrpzs_mista.csv"
CACHE_MAX_AGE_H = 24 * 7

# kódy druhu zařízení (ZZ_druh_kod)
DRUH_PRAKTIK, DRUH_ZUBAR, DRUH_SPECIALISTA, DRUH_LEKARNA = "320", "322", "324", "510"
# 321 = PL pro děti a dorost, 323 = ordinace PL – gynekolog (dle číselníku; ověřit podle dat)
DRUH_PLDD, DRUH_GYN = "321", "323"
DRUHY_AMBULANCE = {"301", "302"}      # poskytovatel ambulantních služeb – třída podle oboru
DRUH_NEMOCNICE = {"101", "102", "103", "104", "105", "106", "107", "108", "109", "110", "111", "112", "113", "114", "115"}

_OBOR_RULES = [  # (třída, regex nad textem ZZ_obor_pece) – od nejvyšší skupiny
    ("amb_sk5", r"dětská gynekolog|foniatr|audiolog|radiační onkolog|nukleární|kardiochirurg|neurochirurg|cévní chirurg|infekční|genetik|plastick|geriatr|sexuolog"),
    ("amb_sk4", r"alergolog|imunolog|angiolog|endokrinolog|nefrolog|onkolog|dětská chirurg|dětská psychiatr|dětská neurolog|ortodoncie"),
    ("amb_sk3", r"gastroenterolog|kardiolog|pneumolog|tuberkul|hematolog|revmatolog|dialýz|psychiatr|psycholog|klinická logoped|dermatovenerolog|kožní"),
    ("amb_sk2", r"diabetolog|chirurgie|urolog|oftalmolog|oční|otorinolaryngolog|ortoped|radiolog|rehabilita|fyziatr|vnitřní lékařství|neurolog|zubní lékařství - urgent"),
]
_RES = [(c, re.compile(r, re.I)) for c, r in _OBOR_RULES]


def classify_nrpzs(druh_kod: str, obor: str, druh_nazev: str = "") -> list:
    """Druh zařízení se určuje podle textu ZZ_druh_nazev; kód (ZZ_druh_kod) je jen záloha, když text chybí."""
    druh_kod = (druh_kod or "").strip()
    obor = obor or ""
    dn = (druh_nazev or "").lower()
    if dn:
        if "lékárn" in dn:
            return ["lekarna"]
        if "stomatolog" in dn or "zubní" in dn:
            return ["zubar"]
        if "pro děti" in dn or "dorost" in dn or re.search(r"\bpld\b", dn):
            return ["pld"]
        if "gynekolog" in dn:
            return ["gynekologie"]
        if "všeob" in dn and "prakt" in dn:
            return ["prakticky_lekar"]
        if re.search(r"nemocnic|léčebn|lázeňsk|ústavní", dn):
            return ["nemocnice"]
        if not re.search(r"specialist|amb\. služeb|ambulantní|poliklinik|zdravotnické zařízení", dn):
            return []         # fyzioterapie, domácí péče, odběrové místnosti, optiky… do metodiky nepatří
        druh_kod = DRUH_SPECIALISTA
    elif druh_kod == DRUH_LEKARNA:
        return ["lekarna"]
    elif druh_kod == DRUH_ZUBAR:
        return ["zubar"]
    elif druh_kod == DRUH_PRAKTIK:
        return ["prakticky_lekar"]
    elif druh_kod == DRUH_PLDD:
        return ["pld"]
    elif druh_kod == DRUH_GYN:
        return ["gynekologie"]
    elif druh_kod in DRUH_NEMOCNICE:
        return ["nemocnice"]
    if druh_kod == DRUH_SPECIALISTA or druh_kod in DRUHY_AMBULANCE:
        if re.search(r"všeobecné praktické", obor, re.I):
            return ["prakticky_lekar"]
        if re.search(r"praktické lékařství pro děti|dětské lékařství|pediatr", obor, re.I):
            return ["pld"]
        if re.search(r"gynekologie a porodnictví", obor, re.I):
            return ["gynekologie"]
        if re.search(r"zubní lékařství|stomatolog", obor, re.I):
            return ["zubar"]
        for cls, rx in _RES:
            if rx.search(obor):
                return [cls]
        return ["lekar_neurceno"]
    return []     # fyzioterapie, domácí péče, odběrové místnosti, optiky… do metodiky nepatří


def _parse_gps(v: str):
    m = re.match(r"\s*POINT\(\s*([-\d.]+)\s+([-\d.]+)\s*\)", v or "")
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))     # v NRPZS je pořadí lat lon
    if not (48 < lat < 52 and 11 < lon < 19.5):          # kontrola prohozených souřadnic
        lat, lon = lon, lat
        if not (48 < lat < 52 and 11 < lon < 19.5):
            return None
    return lat, lon


def _get_csv_text(cache_dir):
    path = os.path.join(cache_dir, CACHE_NAME) if cache_dir else None
    if path and os.path.exists(path) and (time.time() - os.path.getmtime(path)) < CACHE_MAX_AGE_H * 3600:
        with open(path, "rb") as f:
            return f.read().decode("utf-8-sig", errors="replace")
    r = requests.get(NRPZS_URL, timeout=180)
    r.raise_for_status()
    data = r.content
    if path:
        os.makedirs(cache_dir, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    return data.decode("utf-8-sig", errors="replace")


def parse_nrpzs(text: str, bbox: tuple) -> list:
    """bbox = (south, west, north, east). Řádky jsou po oborech – spojí se podle ZZ_ID."""
    s, w, n, e = bbox
    by_id = {}
    for row in csv.DictReader(io.StringIO(text)):
        ll = _parse_gps(row.get("ZZ_GPS"))
        if ll is None or not (s <= ll[0] <= n and w <= ll[1] <= e):
            continue
        classes = classify_nrpzs(row.get("ZZ_druh_kod"), row.get("ZZ_obor_pece"), row.get("ZZ_druh_nazev"))
        if not classes:
            continue
        zid = row.get("ZZ_ID") or row.get("ZZ_kod")
        rec = by_id.setdefault(zid, {"id": f"nrpzs_{zid}", "name": row.get("ZZ_nazev") or "Bez názvu",
                                      "lat": ll[0], "lon": ll[1], "classes": []})
        for c in classes:
            if c not in rec["classes"]:
                rec["classes"].append(c)
    return list(by_id.values())


def fetch_nrpzs(bbox: tuple, cache_dir: str = None) -> list:
    return parse_nrpzs(_get_csv_text(cache_dir), bbox)


def drop_near(osm_points: list, nrpzs_points: list, dist_m: float = 30.0) -> list:
    """Vyřadí z osm_points (dvojice (lat, lon, ...)) body do dist_m od některého bodu NRPZS. Vrací indexy ponechaných."""
    keep = []
    for i, p in enumerate(osm_points):
        lat, lon = p[0], p[1]
        kx = 111320 * math.cos(math.radians(lat))
        dup = any(abs(q["lat"] - lat) * 111320 < dist_m and abs(q["lon"] - lon) * kx < dist_m and
                  math.hypot((q["lat"] - lat) * 111320, (q["lon"] - lon) * kx) < dist_m for q in nrpzs_points)
        if not dup:
            keep.append(i)
    return keep
