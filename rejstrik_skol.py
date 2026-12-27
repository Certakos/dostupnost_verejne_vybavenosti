# -*- coding: utf-8 -*-
"""
Rejstřík škol a školských zařízení (MŠMT, otevřená data RSSZ-cela-CR.jsonld) jako zdroj poloh škol.
Soubor nemá souřadnice, jen kód adresního místa RÚIAN (adresa.kodRUIAN, mistaVyuky[].adresa.kodRUIAN);
souřadnice se dohledají v RÚIAN (ČÚZK ArcGIS REST, vrstva Adresní místo) a ukládají do cache,
takže se příště dotazují jen nové kódy. Bez závislosti na arcpy.

fetch_rssz(bbox, cache_dir) -> [{id,name,lat,lon,classes}], classes ∈ ms | zs_1 | zs_neurceno | ss | zus
"""
import datetime
import glob
import json
import os
import re
import time

import requests

RSSZ_URL = "https://lkod-ftp.msmt.gov.cz/00022985/88a7c12b-6084-4e47-8b50-46097c6e683f/RSSZ-cela-CR.jsonld"
RUIAN_REST = "https://ags.cuzk.gov.cz/arcgis/rest/services/RUIAN/Vyhledavaci_sluzba_nad_daty_RUIAN/MapServer"
RSSZ_CACHE = "rssz_cela_cr.json"
GEO_CACHE = "rssz_geokody.json"
CACHE_MAX_AGE_H = 24 * 7
BATCH = 150
GEO_RETRIES = 2              # pokusů na jednu dávku kódů
GEO_MAX_FAILED = 2           # po tolika neúspěšných dávkách za sebou se dotazování ukončí (RÚIAN nejspíš neběží)

RSSZ_MANUAL = "RSSZ*.json*"   # ručně stažený rejstřík v pracovní složce (název, pod kterým ho nabízí MŠMT)
DOWNLOAD_RETRIES = 2
SOURCE_INFO = {"text": "", "warn": False}      # odkud se rejstřík při posledním volání vzal (vypisuje osm_downloader)

# Kódy, na které RÚIAN při posledním volání neodpověděl (neukládají se, příští běh se na ně zeptá znovu)
FAILED_CODES = set()

_SS_OBOR_RE = re.compile(r"^\d\d-\d\d-[KMLHEJ]/")            # kód oboru středního vzdělávání (maturitní, výuční list…)
_ZS_1_RE = re.compile(r"(1\.\s*stupe[nň]|malotřídní|1\.\s*[-–]\s*5\.)", re.I)


# Zařízení, která nejsou školou, i když mají v názvu její jméno (použije se jen u záznamů bez kódu druhu)
_NOT_SCHOOL_RE = re.compile(r"jídeln|výdejn|vývařovn|internát|domov mládeže|družin|školní klub|středisko volného času|dům dětí|poraden", re.I)
SKIPPED_UNITS = {"n": 0}      # kolik zařízení se jménem školy (jídelny, internáty…) a VOŠ se při posledním načtení vyřadilo (celá ČR)


def _classify_by_name(name: str, obory: list) -> list:
    """Třída podle názvu a oborů – pro záznamy bez kódu druhu a pro zjištění, co se podle kódu vyřadilo."""
    from osm_classes import classify_school
    cls = classify_school({"amenity": "school", "name": name})
    if "zus" in cls:
        return ["zus"]
    if "ss" in cls or any(_SS_OBOR_RE.match(o.get("kod") or "") for o in obory):
        return ["ss"]
    return []


def classify_unit(unit: dict) -> list:
    """
    Třída školy z jednotky 'skolyAZarizeni' podle kódu druhu (číselník MŠMT AKDT):
    A00 MŠ, B00 ZŠ, C00 střední škola, D00 konzervatoř, F10 ZUŠ. Ostatní vrací []: E00 VOŠ, F2x jazykové školy,
    G zájmové vzdělávání (družina, klub, DDM), H ubytování, L stravování (jídelny) atd.
    """
    druh = (unit.get("druh") or "").strip().upper()
    name = unit.get("uplnyNazev") or ""
    if druh == "A00":
        return ["ms"]
    if druh == "B00":
        # základní škola, i když má v názvu gymnázium nebo střední školu (ta má v rejstříku vlastní záznam)
        return ["zs_1"] if _ZS_1_RE.search(name) else ["zs_neurceno"]
    if druh in ("C00", "D00"):
        return ["ss"]
    if druh == "F10":
        return ["zus"]
    if druh or _NOT_SCHOOL_RE.search(name):
        return []
    return _classify_by_name(name, unit.get("obory") or [])


def _related_files(cache_dir, pattern) -> list:
    """Soubory v pracovní složce a v sousedních složkách (výstupy dřívějších běhů), od nejnovějšího."""
    if not cache_dir:
        return []
    base = os.path.abspath(cache_dir)
    parent = os.path.dirname(base)
    found = {}
    for folder in (glob.escape(base), glob.escape(parent), os.path.join(glob.escape(parent), "*")):
        for p in glob.glob(os.path.join(folder, pattern)):
            try:
                found[os.path.normcase(p)] = (os.path.getmtime(p), p)
            except OSError:
                pass
    return [p for _t, p in sorted(found.values(), reverse=True)]


def _load_register(path):
    """Načte uložený rejstřík; None, když soubor nejde přečíst nebo to není úplný rejstřík."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("list") else None
    except (OSError, ValueError):
        return None


def _export_date(data, path=None) -> str:
    """Datum výstupu rejstříku uvedené v datech, jinak datum souboru."""
    d = str(data.get("datumVystupu") or "")[:10]
    try:
        return f"{datetime.date.fromisoformat(d):%d.%m.%Y}"
    except ValueError:
        return f"{datetime.date.fromtimestamp(os.path.getmtime(path)):%d.%m.%Y}" if path else (d or "neznámé datum")


def _download(cache_dir):
    """
    Rejstřík škol: 1) soubor mladší než 7 dní z pracovní nebo sousední složky, 2) stažení z MŠMT,
    3) když server neodpovídá, nejnovější uložený soubor bez ohledu na stáří (uložený nástrojem i stažený ručně).
    """
    SOURCE_INFO.update(text="", warn=False)
    local = _related_files(cache_dir, RSSZ_CACHE) + (glob.glob(os.path.join(glob.escape(cache_dir), RSSZ_MANUAL)) if cache_dir else [])
    local = sorted(dict.fromkeys(local), key=os.path.getmtime, reverse=True)
    bad = set()
    for p in local:
        if time.time() - os.path.getmtime(p) >= CACHE_MAX_AGE_H * 3600:
            break
        data = _load_register(p)
        if data:
            SOURCE_INFO["text"] = f"Rejstřík škol: použit uložený soubor {p} (stav k {_export_date(data, p)})."
            return data
        bad.add(p)

    last = None
    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        try:
            r = requests.get(RSSZ_URL, timeout=(20, 180))
            r.raise_for_status()
            data = r.json()
            if not (isinstance(data, dict) and data.get("list")):
                raise RuntimeError("stažený soubor neobsahuje seznam škol")
            if cache_dir:
                os.makedirs(cache_dir, exist_ok=True)
                path = os.path.join(cache_dir, RSSZ_CACHE)
                with open(path + ".part", "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(path + ".part", path)
            SOURCE_INFO["text"] = f"Rejstřík škol: stažen z MŠMT (stav k {_export_date(data)})."
            return data
        except Exception as ex:
            last = ex
            if attempt < DOWNLOAD_RETRIES:
                time.sleep(3)

    for p in local:
        data = None if p in bad else _load_register(p)
        if data:
            SOURCE_INFO.update(warn=True, text=f"Server MŠMT neodpovídá – rejstřík škol se bere z uloženého souboru {p} (stav k {_export_date(data, p)}).")
            return data
    raise RuntimeError(f"server MŠMT neodpovídá ({type(last).__name__}) a v pracovní ani sousedních složkách není uložený rejstřík. "
                       f"Stáhněte ho v prohlížeči z {RSSZ_URL} a soubor uložte do pracovní složky {cache_dir}")


def _units(data) -> list:
    """Rozbalí rejstřík na místa výuky: [{id, name, kod, classes}]."""
    out = []
    SKIPPED_UNITS["n"] = 0
    for sk in data.get("list", []):
        for u in sk.get("skolyAZarizeni", []) or []:
            classes = classify_unit(u)
            if not classes:
                if _classify_by_name(u.get("uplnyNazev") or "", u.get("obory") or []):
                    SKIPPED_UNITS["n"] += 1
                continue
            kods = {str(m.get("adresa", {}).get("kodRUIAN")) for m in (u.get("mistaVyuky") or []) if m.get("adresa", {}).get("kodRUIAN")}
            if not kods and sk.get("adresa", {}).get("kodRUIAN"):
                kods = {str(sk["adresa"]["kodRUIAN"])}
            for k in kods:
                out.append({"id": f"rssz_{u.get('izo')}_{k}", "name": u.get("uplnyNazev") or sk.get("uplnyNazev") or "Bez názvu",
                            "kod": k, "classes": classes})
    return out


def _rest_json(method, url, **kw):
    """Odpověď ArcGIS REST jako JSON. Služba hlásí chyby i s HTTP 200 v těle ('error') -> vyhodí výjimku. Opakuje pokusy."""
    last = None
    for attempt in range(1, GEO_RETRIES + 1):
        try:
            r = method(url, **kw)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict) or data.get("error"):
                raise RuntimeError(f"RÚIAN vrátil chybu: {data.get('error') if isinstance(data, dict) else data}")
            return data
        except Exception as ex:
            last = ex
            if attempt < GEO_RETRIES:
                time.sleep(3 * attempt)
    raise last


def _address_layer_id():
    info = _rest_json(requests.get, RUIAN_REST, params={"f": "json"}, timeout=60)
    for lyr in (info.get("layers") or []) + (info.get("tables") or []):
        if re.search(r"adresn[ií]\s*m[ií]st", lyr.get("name", ""), re.I):
            return lyr["id"]
    raise RuntimeError("V RÚIAN službě nebyla nalezena vrstva adresních míst.")


def _save_geo(path, cache):
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


def geocode_ruian_codes(codes, cache_dir=None) -> dict:
    """
    kód AM -> (lat, lon) z RÚIAN; výsledky se kumulují v cache (rssz_geokody.json) a ukládají po každé dávce.
    Hodnoty v cache: [lat, lon] = nalezeno; [] = RÚIAN odpověděl, že kód nezná; null = zápis z verze v35 a starší,
    kde se tak ukládaly i chyby serveru -> takové kódy se ověří znovu. Kódy z neúspěšných dávek jsou ve FAILED_CODES.
    """
    FAILED_CODES.clear()
    path = os.path.join(cache_dir, GEO_CACHE) if cache_dir else None
    cache = {}
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cache = json.load(f)
        except ValueError:
            cache = {}          # poškozený soubor -> načte se znovu
    if any(cache.get(c) is None for c in codes):
        # Souřadnice nalezené v dřívějších bězích (sousední složky) – ušetří dlouhé dotazování RÚIAN
        n_before = len(cache)
        for other in _related_files(cache_dir, GEO_CACHE):
            if path and os.path.normcase(os.path.abspath(other)) == os.path.normcase(os.path.abspath(path)):
                continue
            try:
                with open(other, encoding="utf-8") as f:
                    known = json.load(f)
                for c, v in known.items():
                    if v and not cache.get(c):
                        cache[c] = v
            except (OSError, ValueError, AttributeError):
                continue
        if path and len(cache) != n_before:
            os.makedirs(cache_dir, exist_ok=True)
            _save_geo(path, cache)
    todo = sorted(c for c in set(codes) if cache.get(c) is None)
    if todo:
        if path:
            os.makedirs(cache_dir, exist_ok=True)
        try:
            layer = _address_layer_id()
        except Exception:
            if not any(cache.get(c) for c in codes):
                raise
            FAILED_CODES.update(todo)
            todo = []
        failed_in_row = 0
        for i in range(0, len(todo), BATCH):
            part = todo[i:i + BATCH]
            try:
                data = _rest_json(requests.post, f"{RUIAN_REST}/{layer}/query", data={
                    "where": "kod IN (" + ",".join(part) + ")", "outFields": "kod", "returnGeometry": "true",
                    "outSR": 4326, "f": "json"}, timeout=60)
                if "features" not in data:
                    raise RuntimeError("odpověď RÚIAN neobsahuje 'features'")
            except Exception:
                FAILED_CODES.update(part)
                failed_in_row += 1
                if failed_in_row >= GEO_MAX_FAILED:
                    FAILED_CODES.update(todo[i:])
                    break
                continue
            failed_in_row = 0
            for ft in data["features"]:
                a = {k.lower(): v for k, v in ft.get("attributes", {}).items()}
                g = ft.get("geometry") or {}
                if "x" in g and "y" in g and a.get("kod") is not None:
                    cache[str(a["kod"])] = [g["y"], g["x"]]
            missing = [c for c in part if not cache.get(c)]
            if data.get("exceededTransferLimit"):
                FAILED_CODES.update(missing)      # neúplná odpověď -> o chybějících kódech nic nevíme
            else:
                for c in missing:
                    cache[c] = []                 # RÚIAN odpověděl a kód nezná -> znovu se nedotazuje
            if path:
                _save_geo(path, cache)
    return {c: tuple(cache[c]) for c in codes if cache.get(c)}


def fetch_rssz(bbox: tuple, cache_dir: str = None) -> list:
    """Školy z rejstříku v bboxu (south, west, north, east); geokódují se jen místa výuky mimo cache."""
    s, w, n, e = bbox
    units = _units(_download(cache_dir))
    geo = geocode_ruian_codes([u["kod"] for u in units], cache_dir)
    out = []
    for u in units:
        ll = geo.get(u["kod"])
        if ll and s <= ll[0] <= n and w <= ll[1] <= e:
            out.append({"id": u["id"], "name": u["name"], "lat": ll[0], "lon": ll[1], "classes": u["classes"]})
    return out
