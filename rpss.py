# -*- coding: utf-8 -*-
"""
Registr poskytovatelů sociálních služeb (MPSV, otevřená data RPSS) jako zdroj poloh sociálních služeb.
Soubor nemá souřadnice, jen kódy adresních míst (zarizeni[].adresa.kodAdresnihoMista) – geokódují se v RÚIAN
stejně jako u rejstříku škol (rejstrik_skol.geocode_ruian_codes). Bez závislosti na arcpy.
Struktura souboru je převzatá ze schématu rpss.schema.json; cesty se čtou tolerantně.

fetch_rpss(bbox, cache_dir) -> [{id,name,lat,lon,classes}]
"""
import datetime as _dt
import json
import os
import re
import time

import requests

import rejstrik_skol

RPSS_URL = "https://data.mpsv.cz/od/soubory/rpss/rpss.json"
RPSS_CACHE = "rpss.json"
CACHE_MAX_AGE_H = 24 * 7

# kód druhu sociální služby (číselník druhy-socialni-sluzby) -> třída (shodná s osm_classes.classify_social)
DRUH_TO_CLASS = {
    9: "denni_sluzby",       # centra denních služeb
    10: "denni_sluzby",      # denní stacionáře
    24: "nizkoprahove",      # nízkoprahová denní centra
    25: "nizkoprahove",      # nízkoprahová zařízení pro děti a mládež
    26: "nocleharna",        # noclehárny
    20: "azylovy_dum",       # azylové domy
    23: "azylovy_dum",       # krizová pomoc
    21: "dum_pul_cesty",     # domy na půl cesty
    13: "domov_seniori",     # domovy pro seniory
    12: "domov_zp",          # domovy pro osoby se zdravotním postižením
    15: "domov_zp",          # chráněné bydlení
}


def _download(cache_dir):
    """Stáhne rpss.json (~100 MB) po částech do souboru; při přerušení spojení naváže (HTTP Range) a zkusí až 8×."""
    import tempfile
    folder = cache_dir or tempfile.gettempdir()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, RPSS_CACHE)
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_MAX_AGE_H * 3600:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    part = path + ".part"
    if os.path.exists(part):
        os.remove(part)
    last = None
    for _attempt in range(8):
        try:
            done = os.path.getsize(part) if os.path.exists(part) else 0
            hdr = {"Range": f"bytes={done}-"} if done else {}
            with requests.get(RPSS_URL, stream=True, timeout=(30, 60), headers=hdr) as r:
                if done and r.status_code == 200:      # server Range nepodporuje -> od začátku
                    done = 0
                r.raise_for_status()
                with open(part, "ab" if done else "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            break
        except (requests.exceptions.RequestException, OSError) as ex:
            last = ex
            time.sleep(3)
    else:
        raise RuntimeError(f"stažení RPSS se nepodařilo: {last}")
    with open(part, encoding="utf-8") as f:
        data = json.load(f)
    os.replace(part, path)
    return data


def _records(data) -> list:
    if isinstance(data, list):
        return data
    for k in ("polozky", "list", "data", "sluzby"):
        if isinstance(data.get(k), list):
            return data[k]
    for v in data.values():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v
    return []


def _druh_kod(v):
    """Číselný kód druhu z hodnoty typu {'id': 'DruhSocialniSluzby/10'} / 'DruhSocialniSluzby/10' / 10."""
    if isinstance(v, dict):
        v = v.get("kod") or v.get("id")
    m = re.search(r"(\d+)\s*$", str(v or ""))
    return int(m.group(1)) if m else None


def _active(rec) -> bool:
    do = rec.get("datumPoskytovaniDo")
    if not do:
        return True
    try:
        return _dt.date.fromisoformat(str(do)[:10]) >= _dt.date.today()
    except ValueError:
        return True


def _places(data) -> list:
    """[{id, name, kod, cls}] – jedno místo poskytování služby (zařízení) a jeho třída."""
    out = []
    for rec in _records(data):
        cls = DRUH_TO_CLASS.get(_druh_kod(rec.get("druhSocialniSluzby")))
        if not cls or not _active(rec):
            continue
        for z in rec.get("zarizeni") or []:
            if z.get("utajenaAdresa"):
                continue
            kod = (z.get("adresa") or {}).get("kodAdresnihoMista")
            if not kod:
                continue
            out.append({"id": f"rpss_{rec.get('identifikator') or rec.get('id')}_{kod}",
                        "name": z.get("nazev") or (rec.get("poskytovatel") or {}).get("nazev") or "Bez názvu",
                        "kod": str(kod), "cls": cls})
    return out


def fetch_rpss(bbox: tuple, cache_dir: str = None) -> list:
    s, w, n, e = bbox
    places = _places(_download(cache_dir))
    geo = rejstrik_skol.geocode_ruian_codes([p["kod"] for p in places], cache_dir)
    out = []
    for p in places:
        ll = geo.get(p["kod"])
        if ll and s <= ll[0] <= n and w <= ll[1] <= e:
            out.append({"id": p["id"], "name": p["name"], "lat": ll[0], "lon": ll[1], "classes": [p["cls"]]})
    return out
