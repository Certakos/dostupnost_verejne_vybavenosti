# -*- coding: utf-8 -*-
import os
import csv
import datetime
import io
import re
import shutil
import tempfile
import time
import zipfile
import requests
import arcpy
from config import (
    TARGET_SR_WKID, BUFFER_DISTANCE,
    CUZK_KU_BASE_URL, CUZK_RUIAN_REST_URL,
    CSU_DATASTAT_API_URL, NKOD_DATASET_API_URL, CSU_RSO_DATASET_ID,
    GTFS_FEEDS_JSON_URL
)

# Přesná adresa otevřených dat RSO (ČSÚ) – hosted FeatureServer vrstva 2
RSO_GEOJSON_ZIP_URL = "https://geodata.csu.gov.cz/as/data/distribuce/Hosted/Open_data_RSO/FeatureServer/2/geojson.zip"
# True = budovy RSO se nestahují (analýza je nutně nepotřebuje); vlastní vrstvu budov lze stále zadat v nástroji
SKIP_RSO_DOWNLOAD = True

CSU_POP_OPENDATA_CSV_URL = "https://data.csu.gov.cz/opendata/sady/OBY02A/distribuce/csv"  # Počet obyvatel (vč. obcí, k 1.1.)

def _get(url, retries=4, **kw):
    """requests.get s opakováním při timeoutu / výpadku spojení (servery ČÚZK bývají přetížené). Timeout min. 60 s."""
    t = kw.get("timeout")
    if isinstance(t, (int, float)) and t < 60:
        kw["timeout"] = 60
    last = None
    for attempt in range(1, retries + 1):
        try:
            return requests.get(url, **kw)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as ex:
            last = ex
            if attempt < retries:
                arcpy.AddWarning(f"Server neodpovídá ({type(ex).__name__}), pokus {attempt}/{retries} – čekám {5 * attempt} s...")
                time.sleep(5 * attempt)
    raise last


def _get_layer_field_names(layer_id: int) -> list:
    """Načte skutečné názvy atributových polí dané vrstvy ze služby ČÚZK RÚIAN."""
    try:
        info = _get(f"{CUZK_RUIAN_REST_URL}/{layer_id}?f=json", timeout=30).json()
        return [f["name"] for f in info.get("fields", []) if f.get("type") != "esriFieldTypeGeometry"]
    except Exception:
        return []

def _pick_field(fields: list, candidates: list) -> str:
    """Vybere první existující pole ze seznamu kandidátů (bez ohledu na velikost písmen)."""
    lower_map = {f.lower(): f for f in fields}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None

def resolve_obce_from_ruian(obec_codes: list, obec_names: list) -> dict:
    """
    Ověří a doplní 6místné RÚIAN kódy obcí a přesné názvy obcí z ČÚZK RÚIAN (vrstva 12:Obec a 7:KatastralniUzemi).
    """
    resolved = {}
    obec_layer_id = 12
    ku_layer_id = 7

    obec_fields = _get_layer_field_names(obec_layer_id)
    ku_fields = _get_layer_field_names(ku_layer_id)

    ob_kod_fld = _pick_field(obec_fields, ["KOD", "KOD_OBEC", "KOD_OBCE", "OBEC_KOD"]) or "KOD"
    ob_naz_fld = _pick_field(obec_fields, ["NAZEV", "NAZEV_OBCE", "OBEC_NAZEV"]) or "NAZEV"

    ku_kod_fld = _pick_field(ku_fields, ["KOD", "KOD_KU"]) or "KOD"
    ku_ob_kod_fld = _pick_field(ku_fields, ["OBEC_KOD", "KOD_OBEC", "KOD_OBCE"]) or "OBEC_KOD"
    ku_ob_naz_fld = _pick_field(ku_fields, ["OBEC_NAZEV", "NAZEV_OBCE", "NAZEV"]) or "NAZEV"

    obec_query_url = f"{CUZK_RUIAN_REST_URL}/{obec_layer_id}/query"
    ku_query_url = f"{CUZK_RUIAN_REST_URL}/{ku_layer_id}/query"

    # 1. Číselné kódy (kód obce nebo kód KÚ)
    for c in (obec_codes or []):
        code_int = int(c)
        resp = _get(obec_query_url, params={
            "where": f"{ob_kod_fld} = {code_int}",
            "outFields": f"{ob_kod_fld},{ob_naz_fld}",
            "returnGeometry": "false",
            "f": "json"
        }, timeout=30).json()
        feats = resp.get("features", [])
        if feats:
            attrs = feats[0].get("attributes", {})
            resolved[str(attrs[ob_kod_fld])] = str(attrs.get(ob_naz_fld, c))
            continue

        # Záložně jako kód KÚ ve vrstvě 7:KatastralniUzemi
        ku_resp = _get(ku_query_url, params={
            "where": f"{ku_kod_fld} = {code_int} OR {ku_ob_kod_fld} = {code_int}",
            "outFields": "*",
            "returnGeometry": "false",
            "f": "json"
        }, timeout=30).json()
        for feat in ku_resp.get("features", []):
            attrs = feat.get("attributes", {})
            k_val = attrs.get(ku_ob_kod_fld)
            n_val = attrs.get(ku_ob_naz_fld) or str(k_val)
            if k_val:
                resolved[str(k_val)] = str(n_val)

    # 2. Textové názvy obcí
    for n in (obec_names or []):
        clean_n = n.strip()
        variants = list(dict.fromkeys([clean_n, clean_n.capitalize(), clean_n.title()]))
        matched = False

        for var in variants:
            safe_v = var.replace("'", "''")
            resp = _get(obec_query_url, params={
                "where": f"{ob_naz_fld} = '{safe_v}'",
                "outFields": f"{ob_kod_fld},{ob_naz_fld}",
                "returnGeometry": "false",
                "f": "json"
            }, timeout=30).json()
            feats_n = [f.get("attributes", {}) for f in resp.get("features", []) if f.get("attributes", {}).get(ob_kod_fld)]
            if len({str(a[ob_kod_fld]) for a in feats_n}) > 1:
                kody = ", ".join(sorted({str(a[ob_kod_fld]) for a in feats_n}))
                raise ValueError(
                    f"Název '{var}' odpovídá více obcím (kódy obcí: {kody}). "
                    f"Zadejte konkrétní kód obce (např. v ČÚZK/RÚIAN dohledejte okres)."
                )
            for attrs in feats_n:
                resolved[str(attrs[ob_kod_fld])] = str(attrs.get(ob_naz_fld, var))
                matched = True
            if matched:
                break

        # Záložně ArcGIS REST /find s explicitním searchFields
        if not matched:
            find_resp = _get(f"{CUZK_RUIAN_REST_URL}/find", params={
                "searchText": clean_n,
                "contains": "false",
                "layers": f"{obec_layer_id},{ku_layer_id}",
                "searchFields": f"{ob_naz_fld},NAZEV,NAZEV_OBCE",
                "returnGeometry": "false",
                "f": "json"
            }, timeout=30).json()
            for res in find_resp.get("results", []):
                attrs = res.get("attributes", {})
                k_val = attrs.get(ob_kod_fld) or attrs.get(ku_ob_kod_fld) or attrs.get("KOD") or attrs.get("Kód")
                n_val = attrs.get(ob_naz_fld) or attrs.get(ku_ob_naz_fld) or attrs.get("NAZEV") or attrs.get("Název") or clean_n
                if k_val:
                    resolved[str(k_val)] = str(n_val)
                    matched = True

    if not resolved:
        raise ValueError(
            f"V RÚIAN nebyla nalezena žádná obec odpovídající zadání: codes={obec_codes}, names={obec_names}. "
            f"(Pole vrstvy Obec: {obec_fields})"
        )

    for k, v in resolved.items():
        arcpy.AddMessage(f"Ověřena obec v RÚIAN: {v} (kód obce: {k})")

    return resolved

def _digits(txt) -> int:
    m = re.findall(r"\d+", str(txt))
    return int("".join(m)) if m else -1

def get_csu_populations(ruian_obce: dict) -> dict:
    """
    Počet obyvatel z ČSÚ pro každou obec zvlášť: {kód obce: počet}. Obec, kterou se nepodařilo zjistit, ve výsledku chybí.
    Výsledek se na 7 dní ukládá do dočasné složky (CSV je velké a server někdy zpomaluje); 2 pokusy.
    """
    import json
    cache_fp = os.path.join(tempfile.gettempdir(), "dostupnost_csu_obyvatele.json")
    try:
        with open(cache_fp, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    result, todo = {}, {}
    for kod, nazev in ruian_obce.items():
        kod = str(int(kod))
        hit = cache.get(kod)
        if hit and time.time() - hit.get("ts", 0) < 7 * 86400:
            arcpy.AddMessage(f"Počet obyvatel {nazev} (ČSÚ OBY02A, uloženo {datetime.datetime.fromtimestamp(hit['ts']):%d.%m.%Y}): {hit['val']}")
            result[kod] = hit["val"]
        else:
            todo[kod] = nazev
    for attempt in (1, 2):
        if not todo:
            break
        if attempt == 2:
            arcpy.AddWarning("Zkouším načíst počet obyvatel z ČSÚ znovu...")
        for kod, val in _get_csu_population_once(todo).items():
            result[kod] = val
            cache[kod] = {"val": val, "ts": time.time()}
            todo.pop(kod, None)
    try:
        with open(cache_fp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass
    return result

def get_csu_current_population(ruian_obce: dict) -> int:
    """Součet obyvatel zadaných obcí (None, pokud některou nelze zjistit)."""
    pops = get_csu_populations(ruian_obce)
    return sum(pops.values()) if len(pops) == len(ruian_obce) else None

def get_ruian_town_codes(obec_codes: list) -> set:
    """
    Kódy obcí, které jsou městem (status 3 město, 4 statutární město, 5 hlavní město; 2 obec, 6 městys).
    Metodika řadí do kategorie C města už od 1 000 obyvatel. Při chybě varuje a vrací prázdnou množinu.
    """
    try:
        fields = _get_layer_field_names(12)
        kod_fld = _pick_field(fields, ["KOD", "KOD_OBEC", "KOD_OBCE", "OBEC_KOD"]) or "kod"
        st_fld = _pick_field(fields, ["STATUSKOD", "STATUS_KOD", "STATUS"]) or "statuskod"
        resp = _get(f"{CUZK_RUIAN_REST_URL}/12/query", params={
            "where": f"{kod_fld} IN ({','.join(str(int(c)) for c in obec_codes)})",
            "outFields": f"{kod_fld},{st_fld}", "returnGeometry": "false", "f": "json"}, timeout=60).json()
        if resp.get("error") or not resp.get("features"):
            raise RuntimeError(resp.get("error") or "prázdná odpověď")
        towns = set()
        for ft in resp["features"]:
            attrs = ft.get("attributes", {})
            if int(attrs.get(st_fld) or 0) in (3, 4, 5):
                towns.add(str(attrs[kod_fld]))
        return towns
    except Exception as ex:
        arcpy.AddWarning(f"Status obce (město / obec) se nepodařilo zjistit ({ex}). Je-li obec městem s 1 000–1 999 obyvateli, "
                         "patří podle metodiky do kategorie C – zadejte ji ručně.")
        return set()

def _get_csu_population_once(ruian_obce: dict) -> dict:
    """
    Zjistí aktuální počet obyvatel obcí z oficiálního CSV ČSÚ (sada OBY02A, obce k 1. 1.).
    CSV je velké (všechna území a roky), proto se čte po řádcích (stream) a ukládá se jen to, co patří zadaným obcím.
    Vrací {kód obce: počet}; při jakékoli chybě prázdný slovník.
    """
    arcpy.AddMessage("Zjišťuji aktuální počet obyvatel v obcích z ČSÚ (OBY02A) – čtu velké CSV, může to chvíli trvat...")
    targets = {str(int(k)) for k in ruian_obce.keys()}
    try:
        resp = requests.get(CSU_POP_OPENDATA_CSV_URL, stream=True, timeout=(20, 30), headers={"User-Agent": "DostupnostVerejneVybavenosti/1.0", "Accept": "text/csv,*/*"})
        resp.raise_for_status()
        lines = (ln.decode("utf-8-sig", errors="replace") for ln in resp.iter_lines() if ln)
        reader = csv.reader(lines)
        header = [h.strip() for h in next(reader)]
        idx = {h: i for i, h in enumerate(header)}

        # skutečné CSV má jediný sloupec s kódem území (např. 'UZ01234596C'); pro jistotu bereme všechny sloupce 'UZ*'
        code_cols = [i for h, i in idx.items() if h.lower().startswith("uz")]
        i_ukaz = idx.get("Ukazatel")
        i_pohl = idx.get("Pohlaví")
        i_pohl_k = idx.get("POHL2")
        i_roky = idx.get("Roky")
        i_casr = idx.get("CasR")
        i_val = idx.get("Hodnota")
        if not code_cols or i_val is None:
            arcpy.AddWarning(f"CSV ČSÚ má nečekané sloupce: {header[:12]}...")
            return {}

        found = []
        deadline = time.time() + 240          # celkový limit čtení (timeout requests hlídá jen jednotlivé čekání)
        for n_row, row in enumerate(reader):
            if n_row % 20000 == 0 and time.time() > deadline:
                raise TimeoutError("čtení CSV ČSÚ trvá déle než 4 minuty")
            if len(row) <= i_val:
                continue
            code = None
            for ci in code_cols:
                if ci < len(row) and row[ci].strip():
                    c = row[ci].strip()
                    if c.lstrip("0") in targets or c in targets:
                        code = str(int(c)) if c.isdigit() else c
                        break
            if code is None:
                continue
            found.append({
                "obec": code,
                "ukaz": row[i_ukaz].strip() if i_ukaz is not None else "",
                "pohl": row[i_pohl].strip() if i_pohl is not None else "",
                "pohl_k": row[i_pohl_k].strip() if i_pohl_k is not None else "",
                "roky": row[i_roky].strip() if i_roky is not None else "",
                "casr": row[i_casr].strip() if i_casr is not None else "",
                "val": row[i_val].strip(),
            })

        if not found:
            arcpy.AddWarning("V CSV ČSÚ (OBY02A) nebyl nalezen žádný řádek pro zadané obce.")
            return {}

        combos = sorted({(r["ukaz"], r["roky"], r["pohl"]) for r in found})
        arcpy.AddMessage(f"  CSV ČSÚ: nalezeno {len(found)} řádků, kombinací (ukazatel / rok / pohlaví): {len(combos)}")

        result = {}
        for obec in sorted({r["obec"] for r in found}):
            rows = [r for r in found if r["obec"] == obec]
            # celkem = bez rozlišení pohlaví (ne muži / ženy)
            both = [r for r in rows if not any(k in r["pohl"].lower() for k in ("muž", "muz", "žen", "zen"))]
            rows = both or rows
            # stav k 1. 1. (ne 1. 7. / 31. 12.)
            jan = [r for r in rows if re.search(r"1\.\s?1\.", r["ukaz"] + " " + r["roky"])]
            rows = jan or rows
            latest = max(rows, key=lambda r: (_digits(r["casr"] or r["roky"]), _digits(r["roky"])))
            same = [r for r in rows if (r["casr"], r["roky"]) == (latest["casr"], latest["roky"])]
            val = int(float(same[0]["val"].replace(" ", "").replace("\xa0", "").replace(",", ".")))
            arcpy.AddMessage(f"  -> {ruian_obce.get(obec, obec)}: {val} obyvatel (ČSÚ: {same[0]['ukaz']} | {same[0]['roky']} | {same[0]['pohl'] or 'celkem'})")
            result[obec] = val
        return result
    except Exception as ex:
        arcpy.AddWarning(f"Načtení počtu obyvatel z ČSÚ selhalo ({ex}).")
        return {}

def find_ku_codes_for_obce(obec_codes: list) -> list:
    """Automaticky zjistí všechna katastrální území (KOD_KU) spadající pod zadané obce přes RÚIAN (vrstva 7)."""
    arcpy.AddMessage(f"Vyhledávám katastrální území pro obce: {obec_codes}...")
    ku_codes = set()
    ku_layer_id = 7
    ku_fields = _get_layer_field_names(ku_layer_id)
    ku_kod_fld = _pick_field(ku_fields, ["KOD", "KOD_KU"]) or "KOD"
    ku_naz_fld = _pick_field(ku_fields, ["NAZEV", "NAZEV_KU"]) or "NAZEV"
    ku_ob_kod_fld = _pick_field(ku_fields, ["OBEC_KOD", "KOD_OBEC", "KOD_OBCE"]) or "OBEC_KOD"

    query_url = f"{CUZK_RUIAN_REST_URL}/{ku_layer_id}/query"
    for obec_kod in obec_codes:
        params = {
            "where": f"{ku_ob_kod_fld} = {int(obec_kod)}",
            "outFields": f"{ku_kod_fld},{ku_naz_fld},{ku_ob_kod_fld}",
            "returnGeometry": "false",
            "f": "json"
        }
        resp = _get(query_url, params=params, timeout=30)
        resp.raise_for_status()
        features = resp.json().get("features", [])
        for feat in features:
            attrs = feat.get("attributes", {})
            k_kod = attrs.get(ku_kod_fld)
            k_naz = attrs.get(ku_naz_fld, "")
            if k_kod:
                ku_codes.add(str(k_kod))
                arcpy.AddMessage(f"  -> Nalezeno KÚ: {k_naz} ({k_kod}) pro obec {obec_kod}")

    if not ku_codes:
        raise RuntimeError(f"Nepodařilo se automaticky dohledat žádné KÚ pro obce: {obec_codes}")

    return sorted(list(ku_codes))

def _download_obec_polygons_from_ruian(obec_codes: list, output_fc: str) -> str:
    """Stáhne hranici obce (vrstva 12:Obec) přímo z RÚIAN v EPSG:5514 – bez nutnosti hledat KÚ."""
    layer_id = 12
    fields = _get_layer_field_names(layer_id)
    kod_fld = _pick_field(fields, ["KOD", "KOD_OBEC", "KOD_OBCE", "OBEC_KOD"]) or "KOD"
    query_url = f"{CUZK_RUIAN_REST_URL}/{layer_id}/query"
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)

    tmp_fc = os.path.join("memory", "ruian_obce_tmp")
    if arcpy.Exists(tmp_fc):
        arcpy.management.Delete(tmp_fc)
    arcpy.management.CreateFeatureclass("memory", "ruian_obce_tmp", "POLYGON", spatial_reference=sr_5514)

    n = 0
    with arcpy.da.InsertCursor(tmp_fc, ["SHAPE@"]) as cursor:
        for c in obec_codes:
            resp = _get(query_url, params={
                "where": f"{kod_fld} = {int(c)}",
                "outFields": kod_fld,
                "returnGeometry": "true",
                "outSR": str(TARGET_SR_WKID),
                "f": "json"
            }, timeout=120).json()
            for feat in resp.get("features", []):
                geom = feat.get("geometry")
                if not geom or not geom.get("rings"):
                    continue
                geom = dict(geom)
                geom["spatialReference"] = {"wkid": TARGET_SR_WKID}
                cursor.insertRow([arcpy.AsShape(geom, True)])
                n += 1

    if n == 0:
        arcpy.management.Delete(tmp_fc)
        raise RuntimeError("RÚIAN nevrátil geometrii obce (vrstva 12).")

    arcpy.management.Dissolve(tmp_fc, output_fc)
    arcpy.management.Delete(tmp_fc)
    arcpy.AddMessage(f"Hranice obce stažena přímo z RÚIAN (počet polygonů: {n}).")
    return output_fc

def download_cuzk_obec_polygons_by_obce(obec_codes: list, work_dir: str, output_fc: str) -> str:
    """Podle kódů obcí dohledá KÚ, stáhne ZIPy z ČÚZK, vytáhne OBEC_P.shp a sloučí je v EPSG:5514."""
    try:
        return _download_obec_polygons_from_ruian(obec_codes, output_fc)
    except Exception as ex:
        arcpy.AddWarning(f"Přímé stažení hranice obce z RÚIAN selhalo ({ex}) – zkouším cestu přes katastrální území.")

    ku_codes = find_ku_codes_for_obce(obec_codes)
    extracted_shps = []
    temp_dir = os.path.join(work_dir, "cuzk_temp")
    os.makedirs(temp_dir, exist_ok=True)

    for ku_str in ku_codes:
        url = f"{CUZK_KU_BASE_URL}/{ku_str}.zip"
        zip_path = os.path.join(temp_dir, f"{ku_str}.zip")
        extract_sub = os.path.join(temp_dir, ku_str)

        arcpy.AddMessage(f"Stahuji polygon obce z ČÚZK: {url}")
        resp = _get(url, timeout=60)
        if resp.status_code != 200:
            arcpy.AddWarning(f"Archiv {ku_str}.zip není dostupný (HTTP {resp.status_code}), přeskakuji.")
            continue

        with open(zip_path, "wb") as f:
            f.write(resp.content)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_sub)

        obec_shp = os.path.join(extract_sub, "OBEC_P.shp")
        if os.path.exists(obec_shp):
            extracted_shps.append(obec_shp)

    if not extracted_shps:
        raise FileNotFoundError("Nepodařilo se získat žádný OBEC_P.shp z ČÚZK.")

    merged_fc = os.path.join("memory", "temp_merged_obce")
    arcpy.management.Merge(extracted_shps, merged_fc)

    fields = [f.name.upper() for f in arcpy.ListFields(merged_fc)]
    kod_field = next((f for f in fields if f in ("KOD_OBEC", "KOD", "OBEC_KOD")), None)
    lyr = "obce_filter_lyr"
    arcpy.management.MakeFeatureLayer(merged_fc, lyr)
    if kod_field:
        codes_sql = ",".join(str(int(c)) for c in obec_codes)
        arcpy.management.SelectLayerByAttribute(lyr, "NEW_SELECTION", f"{kod_field} IN ({codes_sql})")

    arcpy.management.Dissolve(lyr, output_fc)
    arcpy.management.Delete(merged_fc)
    return output_fc

def _download_buildings_from_ruian_fallback(study_area_fc: str, output_buildings_fc: str) -> dict:
    """
    Záložní stažení definičních bodů stavebních objektů přímo z ČÚZK RÚIAN (vrstva 2: StavebnihoObjektuDefinicniBod),
    pokud je portál geodata.csu.gov.cz nedostupný (HTTP 503).
    """
    arcpy.AddWarning("Portál ČSÚ Geodata je momentálně nedostupný (HTTP 503). Stahuji stavební objekty jako zálohu z ČÚZK RÚIAN...")
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    desc = arcpy.Describe(study_area_fc)
    ext = desc.extent

    layer_id = 2  # StavebnihoObjektuDefinicniBod
    query_url = f"{CUZK_RUIAN_REST_URL}/{layer_id}/query"

    out_ws, out_name = os.path.split(output_buildings_fc)
    if arcpy.Exists(output_buildings_fc):
        arcpy.management.Delete(output_buildings_fc)

    temp_fc = os.path.join("memory", "ruian_so_pts")
    arcpy.management.CreateFeatureclass("memory", "ruian_so_pts", "POINT", spatial_reference=sr_5514)
    arcpy.management.AddField(temp_fc, "kod_so", "LONG")
    arcpy.management.AddField(temp_fc, "budobyev", "LONG")

    offset = 0
    batch_size = 1000
    total_fetched = 0

    with arcpy.da.InsertCursor(temp_fc, ["SHAPE@", "kod_so", "budobyev"]) as cursor:
        while True:
            params = {
                "geometry": f"{ext.XMin},{ext.YMin},{ext.XMax},{ext.YMax}",
                "geometryType": "esriGeometryEnvelope",
                "inSR": str(TARGET_SR_WKID),
                "spatialRel": "esriSpatialRelIntersects",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "true",
                "outSR": str(TARGET_SR_WKID),
                "resultOffset": offset,
                "resultRecordCount": batch_size,
                "f": "json"
            }
            resp = _get(query_url, params=params, timeout=60).json()
            feats = resp.get("features", [])
            if not feats:
                break

            for feat in feats:
                geom = feat.get("geometry")
                attrs = feat.get("attributes", {})
                if not geom or "x" not in geom or "y" not in geom:
                    continue
                # Odhad obyvatel na budovu z počtu bytů (pokud není RSO k dispozici)
                byty = attrs.get("POCET_BYTU") or attrs.get("pocet_bytu") or 0
                est_pop = int(round(float(byty) * 2.1)) if byty else 1
                kod = attrs.get("KOD") or attrs.get("KOD_SO") or 0
                pt = arcpy.PointGeometry(arcpy.Point(geom["x"], geom["y"]), sr_5514)
                cursor.insertRow([pt, int(kod), est_pop])
                total_fetched += 1

            if len(feats) < batch_size and not resp.get("exceededTransferLimit"):
                break
            offset += batch_size

    arcpy.analysis.Clip(temp_fc, study_area_fc, output_buildings_fc)
    arcpy.management.Delete(temp_fc)

    sum_est = 0
    with arcpy.da.SearchCursor(output_buildings_fc, ["budobyev"]) as cur:
        for r in cur:
            if r[0] is not None:
                sum_est += int(r[0])

    arcpy.AddMessage(f"Záložní vrstva stavebních objektů RÚIAN vytvořena (odhad obyvatel v 'budobyev': {sum_est}).")
    return {"fc": output_buildings_fc, "sum_budobyev": sum_est}

def _project_to(src_fc: str, out_fc: str, target_sr, extent_fc: str = None) -> str:
    """Projekce do cílového SR s geografickou transformací (pokud je potřeba)."""
    in_sr = arcpy.Describe(src_fc).spatialReference
    transform = None
    try:
        ext = arcpy.Describe(extent_fc).extent if extent_fc else None
        tlist = arcpy.ListTransformations(in_sr, target_sr, ext) if ext else arcpy.ListTransformations(in_sr, target_sr)
        if tlist:
            transform = tlist[0]
    except Exception:
        transform = None
    if transform:
        arcpy.management.Project(src_fc, out_fc, target_sr, transform)
    else:
        arcpy.management.Project(src_fc, out_fc, target_sr)
    return out_fc

def _project_to_5514(src_fc: str, out_fc: str, extent_fc: str = None) -> str:
    return _project_to(src_fc, out_fc, arcpy.SpatialReference(TARGET_SR_WKID), extent_fc)

def _sniff_geojson_wkid(json_path: str) -> int:
    """Zjistí EPSG GeoJSONu: z členu 'crs', jinak podle prvních souřadnic (stupně = 4326, jinak 5514)."""
    with open(json_path, "r", encoding="utf-8", errors="ignore") as f:
        head = f.read(200000)
    m = re.search(r'"crs".{0,200}?EPSG(?:::|:)(\d{4,6})', head, re.S)
    if m:
        return int(m.group(1))
    m = re.search(r'"coordinates"\s*:\s*\[+\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)', head)
    if m:
        x, y = float(m.group(1)), float(m.group(2))
        if abs(x) <= 180 and abs(y) <= 90:
            return 4326
        return TARGET_SR_WKID
    return 4326

def _json_to_fc(json_path: str, out_fc: str) -> str:
    """Převede JSON/GeoJSON na feature class (zkouší automatický typ geometrie, pak POLYGON a POINT) a doplní SR."""
    last_err = None
    for gtype in (None, "POLYGON", "POINT"):
        try:
            if arcpy.Exists(out_fc):
                arcpy.management.Delete(out_fc)
            if gtype:
                arcpy.conversion.JSONToFeatures(json_path, out_fc, gtype)
            else:
                arcpy.conversion.JSONToFeatures(json_path, out_fc)
            break
        except Exception as ex:
            last_err = ex
    else:
        raise last_err

    sr = arcpy.Describe(out_fc).spatialReference
    if not sr or sr.name in ("", "Unknown"):
        wkid = _sniff_geojson_wkid(json_path)
        arcpy.AddMessage(f"  Vstupní data nemají definovaný souřadnicový systém -> nastavuji EPSG:{wkid}.")
        arcpy.management.DefineProjection(out_fc, arcpy.SpatialReference(wkid))
    return out_fc

def _fetch_rso_from_csu(study_area_fc: str, work_dir: str):
    """
    Stáhne celoplošné budovy RSO z ČSÚ (geojson.zip z přesné adresy), převede na feature class
    v pracovní GDB a hned vybere jen budovy kolem řešeného území (aby se neprojektovala celá ČR).
    Už stažené ZIP se při dalším běhu znovu nestahuje.
    """
    try:
        rso_dir = os.path.join(work_dir, "csu_rso_temp")
        os.makedirs(rso_dir, exist_ok=True)
        zip_path = os.path.join(rso_dir, "RSO_geojson.zip")

        if os.path.exists(zip_path) and os.path.getsize(zip_path) > 1024 * 1024:
            arcpy.AddMessage(f"Používám už stažený archiv RSO: {zip_path}")
        else:
            arcpy.AddMessage(f"Stahuji {RSO_GEOJSON_ZIP_URL} (celoplošný soubor, může trvat několik minut)...")
            r = requests.get(RSO_GEOJSON_ZIP_URL, stream=True, timeout=(30, 300))
            r.raise_for_status()
            with open(zip_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

        def _find_geojson():
            for root, _, files in os.walk(rso_dir):
                for fn in files:
                    if fn.lower().endswith((".geojson", ".json")):
                        return os.path.join(root, fn)
            return None

        gj = _find_geojson()
        if not gj:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(rso_dir)
            gj = _find_geojson()
        if not gj:
            raise FileNotFoundError("V geojson.zip nebyl nalezen .geojson soubor.")

        gdb = os.path.dirname(study_area_fc)
        raw_fc = os.path.join(gdb, "rso_raw_all")
        arcpy.AddMessage("Převádím GeoJSON na feature class (celé ČR, může to chvíli trvat)...")
        _json_to_fc(gj, raw_fc)

        # GeoJSON nemá definovaný souřadnicový systém -> dle specifikace WGS84 (pokud nejsou souřadnice v metrech)
        desc = arcpy.Describe(raw_fc)
        if desc.spatialReference.name in ("Unknown", "", None):
            if abs(desc.extent.XMin) <= 180 and abs(desc.extent.YMax) <= 90:
                arcpy.management.DefineProjection(raw_fc, arcpy.SpatialReference(4326))
            else:
                arcpy.management.DefineProjection(raw_fc, arcpy.SpatialReference(TARGET_SR_WKID))

        total = int(arcpy.management.GetCount(raw_fc)[0])
        arcpy.AddMessage(f"  -> celkem budov v souboru: {total}")

        lyr = "rso_raw_lyr"
        arcpy.management.MakeFeatureLayer(raw_fc, lyr)
        arcpy.management.SelectLayerByLocation(lyr, "WITHIN_A_DISTANCE", study_area_fc, "300 Meters", "NEW_SELECTION")
        subset_fc = os.path.join(gdb, "rso_subset")
        arcpy.management.CopyFeatures(lyr, subset_fc)
        arcpy.management.Delete(lyr)
        arcpy.management.Delete(raw_fc)
        n = int(arcpy.management.GetCount(subset_fc)[0])
        arcpy.AddMessage(f"  -> budov v okolí řešeného území: {n}")
        if n == 0:
            raise RuntimeError("V okolí řešeného území nebyla nalezena žádná budova RSO.")
        return subset_fc
    except Exception as ex:
        arcpy.AddWarning(f"Stažení/zpracování RSO z ČSÚ (geojson.zip) selhalo ({ex}).")
        return None

def download_and_prepare_buildings_rso(study_area_fc: str, work_dir: str, output_buildings_fc: str, custom_rso_fc: str = None) -> dict:
    """
    Stáhne vrstvu budov s obyvateli (budobyev) z ČSÚ Geodata / NKOD a ořízne ji na řešené území.
    Pokud servery ČSÚ vrací chybu (např. 503), automaticky použije záložní vrstvu z ČÚZK RÚIAN.
    """
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    source_fc = custom_rso_fc

    if not source_fc and SKIP_RSO_DOWNLOAD:
        arcpy.AddMessage("Stahování budov RSO je vypnuté (SKIP_RSO_DOWNLOAD) – pokračuji bez budov.")
        return {"fc": None, "sum_budobyev": 0}

    if not source_fc:
        source_fc = _fetch_rso_from_csu(study_area_fc, work_dir)

    if not source_fc:
        arcpy.AddMessage("Stahuji aktuální vrstvu budov RSO (budobyev) z ČSÚ Geodata / NKOD...")
        rso_dir = os.path.join(work_dir, "csu_rso_temp")
        os.makedirs(rso_dir, exist_ok=True)

        candidate_urls = [
            f"https://geodata.csu.gov.cz/data/dp-gis/{CSU_RSO_DATASET_ID}/SHP.zip",
            f"https://geodata.csu.gov.cz/data/dp-gis/{CSU_RSO_DATASET_ID}/GPKG.zip",
        ]

        # Zkusíme získat odkaz také z metadat ČSÚ a NKOD
        for meta_url in (
            f"https://geodata.csu.gov.cz/as/dp-gis/api/datasets/{CSU_RSO_DATASET_ID}",
            f"{NKOD_DATASET_API_URL}?text=Budovy+s+obyvateli+RSO&limit=5"
        ):
            try:
                m_resp = _get(meta_url, timeout=20)
                if m_resp.status_code == 200:
                    m_json = m_resp.json()
                    for dist in m_json.get("distributions", []):
                        u = dist.get("accessURL") or dist.get("downloadURL")
                        if u and u not in candidate_urls:
                            candidate_urls.insert(0, u)
                    for ds in m_json.get("data", []):
                        for dist in ds.get("distribuce", []):
                            u = dist.get("přístupové_url") or dist.get("soubor_ke_stažení")
                            if u and any(ext in str(u).lower() for ext in (".zip", ".shp", ".gpkg")) and u not in candidate_urls:
                                candidate_urls.insert(0, u)
            except Exception:
                pass

        zip_path = os.path.join(rso_dir, "CSU_Budovy_RSO.zip")
        downloaded = False

        for url in candidate_urls:
            try:
                arcpy.AddMessage(f"Zkouším stáhnout archiv budov z: {url}")
                r = requests.get(url, stream=True, timeout=60)
                if r.status_code == 200:
                    with open(zip_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)
                    downloaded = True
                    break
                else:
                    arcpy.AddWarning(f"  -> URL vrátilo HTTP {r.status_code}.")
            except Exception as ex:
                arcpy.AddWarning(f"  -> Stažení z {url} selhalo: {ex}")

        if not downloaded:
            return _download_buildings_from_ruian_fallback(study_area_fc, output_buildings_fc)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(rso_dir)

        for root, _, files in os.walk(rso_dir):
            for fn in files:
                if fn.lower().endswith(".shp"):
                    source_fc = os.path.join(root, fn)
                    break
            if source_fc:
                break

        if not source_fc:
            return _download_buildings_from_ruian_fallback(study_area_fc, output_buildings_fc)

    desc = arcpy.Describe(source_fc)
    temp_proj = source_fc
    if desc.spatialReference.factoryCode != TARGET_SR_WKID:
        # Nejdřív ořežeme v původním SR (malá hranice obce se promítne do SR dat), až potom projektujeme malý výřez
        study_in_src = os.path.join("memory", "study_area_src_sr")
        clipped_src = os.path.join("memory", "buildings_clip_src")
        _project_to(study_area_fc, study_in_src, desc.spatialReference, study_area_fc)
        arcpy.analysis.Clip(source_fc, study_in_src, clipped_src)
        temp_proj = os.path.join("memory", "buildings_5514")
        _project_to_5514(clipped_src, temp_proj, study_area_fc)

    arcpy.analysis.Clip(temp_proj, study_area_fc, output_buildings_fc)

    field_names = {f.name.lower(): f.name for f in arcpy.ListFields(output_buildings_fc)}
    if "budobyev" not in field_names:
        arcpy.AddWarning("Vrstva budov neobsahuje atribut 'budobyev'!")
        return {"fc": output_buildings_fc, "sum_budobyev": 0}

    pop_field = field_names["budobyev"]
    sum_rso = 0
    with arcpy.da.SearchCursor(output_buildings_fc, [pop_field]) as cursor:
        for row in cursor:
            if row[0] is not None:
                sum_rso += int(row[0])

    arcpy.AddMessage(f"Budovy RSO připraveny (atribut '{pop_field}' zachován, součet obyvatel v budovách: {sum_rso}).")
    return {"fc": output_buildings_fc, "sum_budobyev": sum_rso}

# Celostátní sloučené GTFS (Spojenka.cz; aktualizace denně, jen nekomerční užití)
NATIONAL_GTFS_URLS = [
    ("Spojenka (celostátní)", "https://www.spojenka.cz/jrdata/jizdnirady-gtfs.zip"),
]
# Další známé české feedy (bbox = jižní šířka, západní délka, severní šířka, východní délka; None = celá ČR).
# Převzato ze skriptu czech_gtfs_collector.py. Feed se stahuje jen když jeho bbox zasahuje do řešeného území.
KNOWN_CZ_FEEDS = [
    ("IDS JMK (Brno a Jihomoravský kraj)", "https://kordis-jmk.cz/gtfs/gtfs.zip", (48.5, 16.0, 49.8, 17.6)),
    ("Celostátní autobusy (z JDF)", "https://owncloud.cesnet.cz/index.php/s/IMvVXZIHOuORDrB/download", None),
    ("DP města Olomouce", "https://www.dpmo.cz/doc/dpmo-olomouc-cz.zip", (49.4, 17.0, 49.8, 17.5)),
    ("DP měst Liberce a Jablonce nad Nisou", "https://www.dpmlj.cz/gtfs.zip", (50.6, 14.8, 50.9, 15.4)),
]
MDB_CATALOG_URL = "https://storage.googleapis.com/storage/v1/b/mdb-csv/o/sources.csv?alt=media"
NATIONAL_GTFS_URLS_AS_FEEDS = [(l, u, None) for l, u in NATIONAL_GTFS_URLS]
PID_GTFS_URL = "https://data.pid.cz/PID_GTFS.zip"
PID_REGION_BBOX = (49.4, 13.3, 50.7, 15.7)   # Praha + Středočeský kraj (south, west, north, east)   # Pražská integrovaná doprava (celý Středočeský kraj v okolí Prahy)

def _gtfs_has_local_stops(extract_dir: str, bbox_wgs: tuple) -> bool:
    south, west, north, east = bbox_wgs
    stops_file = os.path.join(extract_dir, "stops.txt")
    if not os.path.exists(stops_file):
        return False
    with open(stops_file, "r", encoding="utf-8-sig", errors="ignore") as sf:
        for s_row in csv.DictReader(sf):
            try:
                slat = float(s_row.get("stop_lat", 0))
                slon = float(s_row.get("stop_lon", 0))
            except (TypeError, ValueError):
                continue
            if south <= slat <= north and west <= slon <= east:
                return True
    return False

def _gtfs_manual_folders(work_dir: str, gtfs_root: str, bbox_wgs: tuple = None) -> list:
    """Ručně dodané GTFS: ZIP soubory nebo složky se stops.txt v <pracovní složka>/gtfs_manual."""
    manual_dir = os.path.join(work_dir, "gtfs_manual")
    folders = []
    if not os.path.isdir(manual_dir):
        return folders
    for item in sorted(os.listdir(manual_dir)):
        full = os.path.join(manual_dir, item)
        if item.lower().endswith(".zip"):
            ext_dir = os.path.join(gtfs_root, "manual_" + os.path.splitext(item)[0])
            if os.path.getsize(full) > 80 * 1024 * 1024 and bbox_wgs:
                if _crop_gtfs_zip_to_bbox(full, bbox_wgs, ext_dir):   # velký celostátní ZIP -> ořez na území
                    folders.append(ext_dir)
                continue
            with zipfile.ZipFile(full, "r") as zf:
                zf.extractall(ext_dir)
            folders.append(ext_dir)
        elif os.path.isdir(full) and os.path.exists(os.path.join(full, "stops.txt")):
            folders.append(full)
    return folders

def _download_pid_gtfs(bbox_wgs: tuple, gtfs_root: str):
    """Záložní zdroj: oficiální GTFS PID (data.pid.cz). Vrací složku, nebo None."""
    try:
        zip_path = os.path.join(gtfs_root, "PID_GTFS.zip")
        extract_dir = os.path.join(gtfs_root, "PID_GTFS")
        arcpy.AddMessage(f"Zkouším GTFS z PID: {PID_GTFS_URL}")
        r = requests.get(PID_GTFS_URL, stream=True, timeout=(30, 300), headers={"User-Agent": "DostupnostVerejneVybavenosti/1.0"})
        r.raise_for_status()
        with open(zip_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        if _gtfs_has_local_stops(extract_dir, bbox_wgs):
            arcpy.AddMessage("  -> GTFS z PID obsahuje zastávky v řešeném území -> ZAŘAZENO.")
            return extract_dir
        arcpy.AddWarning("GTFS z PID nemá zastávky v řešeném území.")
    except Exception as ex:
        arcpy.AddWarning(f"Stažení GTFS z PID selhalo: {ex}")
    return None

def _gtfs_valid_range(gtfs_folders: list):
    """Zjistí rozsah platnosti GTFS (nejdřívější start, nejpozdější konec) z calendar.txt / calendar_dates.txt."""
    starts, ends = [], []
    for folder in gtfs_folders:
        cal = os.path.join(folder, "calendar.txt")
        if os.path.exists(cal):
            with open(cal, "r", encoding="utf-8-sig", errors="ignore") as f:
                for row in csv.DictReader(f):
                    try:
                        starts.append(datetime.datetime.strptime(row["start_date"].strip(), "%Y%m%d").date())
                        ends.append(datetime.datetime.strptime(row["end_date"].strip(), "%Y%m%d").date())
                    except Exception:
                        continue
        cd = os.path.join(folder, "calendar_dates.txt")
        if os.path.exists(cd):
            with open(cd, "r", encoding="utf-8-sig", errors="ignore") as f:
                for row in csv.DictReader(f):
                    if str(row.get("exception_type", "")).strip() != "1":
                        continue
                    try:
                        d = datetime.datetime.strptime(row["date"].strip(), "%Y%m%d").date()
                        starts.append(d)
                        ends.append(d)
                    except Exception:
                        continue
    if not starts or not ends:
        return None
    return min(starts), max(ends)

def pick_gtfs_travel_datetime(requested: str, gtfs_folders: list) -> str:
    """
    Ověří, že zadané datum leží v platnosti GTFS. Pokud ne, zvolí nejbližší vhodný pracovní den (po–pá)
    ve stejný čas a nahlásí to varováním (jinak by se MHD v analýze vůbec nepoužila).
    """
    try:
        req = datetime.datetime.strptime(requested.strip(), "%Y-%m-%d %H:%M:%S")
    except Exception:
        req = datetime.datetime.combine(datetime.date.today() + datetime.timedelta(days=1), datetime.time(7, 30))
    rng = _gtfs_valid_range(gtfs_folders)
    if not rng:
        arcpy.AddWarning("Nepodařilo se zjistit platnost GTFS (calendar.txt) – datum nelze ověřit.")
        return req.strftime("%Y-%m-%d %H:%M:%S")
    d_min, d_max = rng
    arcpy.AddMessage(f"Platnost GTFS: {d_min} až {d_max}")
    if d_max < datetime.date.today():
        arcpy.AddWarning(f"GTFS je ZASTARALÉ (platnost skončila {d_max}) – MHD v analýze nebude odpovídat současnosti.")
    if d_min <= req.date() <= d_max:
        return req.strftime("%Y-%m-%d %H:%M:%S")

    cand = max(d_min, datetime.date.today() + datetime.timedelta(days=1))
    while cand <= d_max and cand.weekday() > 4:
        cand += datetime.timedelta(days=1)
    if cand > d_max:
        cand = d_min
    new_dt = datetime.datetime.combine(cand, req.time())
    arcpy.AddWarning(
        f"Zadané datum {req:%Y-%m-%d} leží mimo platnost GTFS ({d_min} až {d_max}) – "
        f"použiji {new_dt:%Y-%m-%d %H:%M:%S} (pracovní den, stejný čas)."
    )
    return new_dt.strftime("%Y-%m-%d %H:%M:%S")

def _download_catalog_gtfs(bbox_wgs: tuple, gtfs_root: str) -> list:
    """Stáhne GTFS feedy z katalogu motis.obehy.cz/get-feeds/feeds.json pokrývající řešené území (vždy čerstvě)."""
    south, west, north, east = bbox_wgs

    arcpy.AddMessage(f"Načítám katalog GTFS feedů z {GTFS_FEEDS_JSON_URL}...")
    try:
        resp = _get(GTFS_FEEDS_JSON_URL, timeout=60)
        resp.raise_for_status()
        feeds_data = resp.json()
        feeds_list = feeds_data if isinstance(feeds_data, list) else feeds_data.get("feeds", list(feeds_data.values()))
    except Exception as ex:
        arcpy.AddWarning(f"Katalog GTFS feedů není dostupný ({ex}).")
        feeds_list = []

    extracted_folders = []

    for idx, feed in enumerate(feeds_list):
        if not isinstance(feed, dict):
            continue

        url = feed.get("url") or feed.get("download_url") or feed.get("gtfs_url")
        if not url or not str(url).startswith("http"):
            continue

        fbbox = feed.get("bbox") or feed.get("bounding_box")
        if isinstance(fbbox, (list, tuple)) and len(fbbox) == 4:
            f_west, f_south, f_east, f_north = fbbox
            if f_east < west or f_west > east or f_north < south or f_south > north:
                continue

        feed_id = str(feed.get("id") or feed.get("name") or f"feed_{idx}")
        safe_name = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in feed_id)[:40]
        zip_path = os.path.join(gtfs_root, f"{safe_name}.zip")
        extract_dir = os.path.join(gtfs_root, safe_name)

        try:
            arcpy.AddMessage(f"Stahuji GTFS feed '{feed_id}' z {url}...")
            r = requests.get(url, stream=True, timeout=120)
            if r.status_code != 200:
                arcpy.AddWarning(f"  -> Feed {feed_id} vrátil HTTP {r.status_code}, přeskakuji.")
                continue

            with open(zip_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=512 * 1024):
                    if chunk:
                        f.write(chunk)

            shutil.rmtree(extract_dir, ignore_errors=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(extract_dir)

            stops_file = os.path.join(extract_dir, "stops.txt")
            if not os.path.exists(stops_file):
                continue

            has_local_stops = False
            with open(stops_file, "r", encoding="utf-8-sig", errors="ignore") as sf:
                s_reader = csv.DictReader(sf)
                for s_row in s_reader:
                    try:
                        slat = float(s_row.get("stop_lat", 0))
                        slon = float(s_row.get("stop_lon", 0))
                        if south <= slat <= north and west <= slon <= east:
                            has_local_stops = True
                            break
                    except ValueError:
                        continue

            if has_local_stops:
                extracted_folders.append(extract_dir)
                arcpy.AddMessage(f"  -> GTFS feed '{feed_id}' obsahuje zastávky v řešeném území -> ZAŘAZENO.")
            else:
                arcpy.AddMessage(f"  -> GTFS feed '{feed_id}' nemá zastávky v 4km okolí -> přeskočeno.")

        except Exception as ex:
            arcpy.AddWarning(f"  -> Chyba při zpracování feedu '{feed_id}': {ex}")

    return extracted_folders

def _crop_gtfs_zip_to_bbox(zip_path: str, bbox_wgs: tuple, out_dir: str, margin_deg: float = 0.02) -> bool:
    """
    Z velkého (celostátního) GTFS vyřízne jen zastávky v řešeném území + okolí a spoje, které jimi projíždějí
    (min. 2 zastávky v území). Časy odjezdů zůstávají beze změny, takže doby jízdy mezi zastávkami jsou správné.
    Výstup je zároveň očištěný, aby ho přijal import Esri (GTFS To Public Transit Data Model):
      - zastávkové časy: chybí-li příjezd nebo odjezd, doplní se druhým; řádky bez obou časů se vypustí,
      - spoje bez existující linky nebo kalendáře (služby) se vypustí,
      - chybí-li agency.txt, vytvoří se výchozí.
    Vrací True, pokud v území existují zastávky a spoje.
    """
    south, west, north, east = bbox_wgs
    s0, s1, w0, w1 = south - margin_deg, north + margin_deg, west - margin_deg, east + margin_deg
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)

    def _open(zf, name):
        return io.TextIOWrapper(zf.open(name), encoding="utf-8-sig", errors="ignore", newline="")

    def _write(path, fields, rows):
        with open(path, "w", encoding="utf-8", newline="") as out:
            w = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = {os.path.basename(n): n for n in zf.namelist()}
        for req in ("stops.txt", "stop_times.txt", "trips.txt", "routes.txt"):
            if req not in names:
                return False
        if "calendar.txt" not in names and "calendar_dates.txt" not in names:
            return False

        # 1) zastávky v území
        local_stops = {}
        stop_fields = None
        with _open(zf, names["stops.txt"]) as f:
            rd = csv.DictReader(f)
            stop_fields = [c for c in rd.fieldnames if c not in ("parent_station",)]
            for row in rd:
                try:
                    lat, lon = float(row.get("stop_lat") or 0), float(row.get("stop_lon") or 0)
                except ValueError:
                    continue
                if lat and lon and s0 <= lat <= s1 and w0 <= lon <= w1:
                    local_stops[row["stop_id"]] = row
        if not local_stops:
            return False

        # 2) stop_times jen pro tyto zastávky (s doplněním/vypuštěním prázdných časů)
        kept_rows, counts = [], {}
        with _open(zf, names["stop_times.txt"]) as f:
            reader = csv.reader(f)
            header = next(reader)
            i_trip, i_stop = header.index("trip_id"), header.index("stop_id")
            i_arr = header.index("arrival_time") if "arrival_time" in header else None
            i_dep = header.index("departure_time") if "departure_time" in header else None
            need = max(i for i in (i_trip, i_stop, i_arr, i_dep) if i is not None)
            for row in reader:
                if len(row) <= need or row[i_stop] not in local_stops:
                    continue
                if i_arr is not None and i_dep is not None:
                    a, d = row[i_arr].strip(), row[i_dep].strip()
                    if not a and not d:
                        continue
                    row[i_arr], row[i_dep] = a or d, d or a
                kept_rows.append(row)
                counts[row[i_trip]] = counts.get(row[i_trip], 0) + 1
        cand_trips = {t for t, n in counts.items() if n >= 2}
        if not cand_trips:
            return False

        # 3) platné linky a služby (kalendáře)
        known_routes = set()
        with _open(zf, names["routes.txt"]) as f:
            for row in csv.DictReader(f):
                known_routes.add(row.get("route_id"))
        known_services = set()
        for cal in ("calendar.txt", "calendar_dates.txt"):
            if cal in names:
                with _open(zf, names[cal]) as f:
                    for row in csv.DictReader(f):
                        known_services.add(row.get("service_id"))

        # 4) trips: jen ty s existující linkou i službou
        trip_rows, trip_fields = [], None
        with _open(zf, names["trips.txt"]) as f:
            rd = csv.DictReader(f)
            trip_fields = [c for c in rd.fieldnames if c != "shape_id"]
            for row in rd:
                if row["trip_id"] in cand_trips and row.get("route_id") in known_routes and row.get("service_id") in known_services:
                    trip_rows.append(row)
        valid_trips = {r["trip_id"] for r in trip_rows}
        kept_rows = [r for r in kept_rows if r[i_trip] in valid_trips]
        counts = {}
        for r in kept_rows:
            counts[r[i_trip]] = counts.get(r[i_trip], 0) + 1
        valid_trips = {t for t, n in counts.items() if n >= 2}
        if not valid_trips:
            return False
        kept_rows = [r for r in kept_rows if r[i_trip] in valid_trips]
        trip_rows = [r for r in trip_rows if r["trip_id"] in valid_trips]
        used_stops = {r[i_stop] for r in kept_rows}
        route_ids = {r["route_id"] for r in trip_rows}
        service_ids = {r["service_id"] for r in trip_rows}

        with open(os.path.join(out_dir, "stop_times.txt"), "w", encoding="utf-8", newline="") as out:
            w = csv.writer(out)
            w.writerow(header)
            w.writerows(kept_rows)
        del kept_rows
        _write(os.path.join(out_dir, "trips.txt"), trip_fields, trip_rows)
        _write(os.path.join(out_dir, "stops.txt"), stop_fields, [local_stops[i] for i in used_stops])

        def _filter(name, key, allowed):
            """Zkopíruje řádky souboru, jejichž sloupec `key` je v `allowed` (None = všechny); vrací zkopírované řádky."""
            if name not in names:
                return None
            kept = []
            with _open(zf, names[name]) as f:
                rd = csv.DictReader(f)
                fields = list(rd.fieldnames)
                for row in rd:
                    if allowed is None or row.get(key) in allowed:
                        kept.append(row)
            _write(os.path.join(out_dir, name), fields, kept)
            return kept

        routes = _filter("routes.txt", "route_id", route_ids)
        _filter("calendar.txt", "service_id", service_ids)
        _filter("calendar_dates.txt", "service_id", service_ids)
        _filter("frequencies.txt", "trip_id", valid_trips)

        agency_ids = {r.get("agency_id") for r in (routes or []) if r.get("agency_id")}
        agencies = _filter("agency.txt", "agency_id", agency_ids if agency_ids else None)
        if not agencies:
            _write(os.path.join(out_dir, "agency.txt"),
                   ["agency_id", "agency_name", "agency_url", "agency_timezone"],
                   [{"agency_id": "", "agency_name": "Neznámý dopravce", "agency_url": "https://example.org", "agency_timezone": "Europe/Prague"}])
    arcpy.AddMessage(f"  Ořez GTFS na řešené území: {len(used_stops)} zastávek, {len(valid_trips)} spojů.")
    return True

def _crop_gtfs_any(zip_path: str, bbox_wgs: tuple, out_dir: str) -> bool:
    """Ořízne GTFS ZIP; pokud je to balík ZIPů (např. release se sloučeným a regionálním feedem), zkusí vnořené ZIPy."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        base = {os.path.basename(n) for n in zf.namelist()}
        nested = [n for n in zf.namelist() if n.lower().endswith(".zip")]
    if "stops.txt" in base:
        return _crop_gtfs_zip_to_bbox(zip_path, bbox_wgs, out_dir)
    nested.sort(key=lambda n: (0 if re.search("merged|all|cz|cel", n, re.I) else 1, n))
    for n in nested:
        tmp = zip_path + ".nested.zip"
        try:
            with zipfile.ZipFile(zip_path, "r") as zf, zf.open(n) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if _crop_gtfs_zip_to_bbox(tmp, bbox_wgs, out_dir):
                return True
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return False

def _tangero_latest_feed():
    """Nejnovější týdenní release agregovaného GTFS celé ČR (CIS JŘ, CC BY 4.0, github.com/tangero/jizdni-rady-czech-republic)."""
    try:
        r = _get("https://api.github.com/repos/tangero/jizdni-rady-czech-republic/releases/latest",
                         timeout=60, headers={"User-Agent": "DostupnostVerejneVybavenosti/1.0"})
        r.raise_for_status()
        zips = [a for a in r.json().get("assets", []) if str(a.get("name", "")).lower().endswith(".zip")]
        if not zips:
            return []
        zips.sort(key=lambda a: (0 if re.search("merged|all|cz|cel", a["name"], re.I) else 1, -int(a.get("size", 0))))
        return [(f"CIS JŘ celá ČR ({zips[0]['name']})", zips[0]["browser_download_url"], None)]
    except Exception as ex:
        arcpy.AddWarning(f"Release agregovaného GTFS (tangero) není dostupný ({ex}).")
        return []

def _bbox_overlap(a: tuple, b: tuple, pad: float = 0.05) -> bool:
    """a, b = (south, west, north, east)."""
    return not (a[3] + pad < b[1] or a[1] - pad > b[3] or a[2] + pad < b[0] or a[0] - pad > b[2])

def _mdb_cz_feeds(bbox_wgs: tuple) -> list:
    """České GTFS feedy z katalogu Mobility Database, jejichž území zasahuje do řešeného území (url přímo od poskytovatele)."""
    feeds = []
    try:
        r = _get(MDB_CATALOG_URL, timeout=60, headers={"User-Agent": "DostupnostVerejneVybavenosti/1.0"})
        r.raise_for_status()
        for row in csv.DictReader(io.StringIO(r.content.decode("utf-8-sig", errors="ignore"))):
            if row.get("location.country_code") != "CZ" or row.get("data_type") != "gtfs":
                continue
            if (row.get("status") or "").strip() == "deprecated":
                continue
            url = (row.get("urls.direct_download") or "").strip()
            if not url.startswith("http"):
                continue
            try:
                fb = (float(row["location.bounding_box.minimum_latitude"]), float(row["location.bounding_box.minimum_longitude"]),
                      float(row["location.bounding_box.maximum_latitude"]), float(row["location.bounding_box.maximum_longitude"]))
                if not _bbox_overlap(bbox_wgs, fb):
                    continue
            except (KeyError, TypeError, ValueError):
                pass   # bbox feedu neznámý -> necháme rozhodnout ořez podle zastávek
            feeds.append(((row.get("provider") or url).strip(), url, None))
    except Exception as ex:
        arcpy.AddWarning(f"Katalog Mobility Database není dostupný ({ex}).")
    return feeds

GTFS_CACHE_MAX_AGE_H = 24   # velký celostátní ZIP se znovu stáhne nejdřív po 24 h (zdroje se stejně aktualizují denně/týdně)

def _download_cropped_feed(label: str, url: str, bbox_wgs: tuple, gtfs_root: str, idx: int, cache_dir: str = None):
    """Stáhne jeden feed od poskytovatele, ořízne na území; vrací složku nebo None. Surový ZIP se drží v cache (<24 h)."""
    import hashlib, time
    cache_dir = cache_dir or gtfs_root
    os.makedirs(cache_dir, exist_ok=True)
    zip_path = os.path.join(cache_dir, "raw_" + hashlib.sha1(url.encode()).hexdigest()[:12] + ".zip")
    out_dir = os.path.join(gtfs_root, f"feed_{idx}_cropped")
    try:
        fresh = os.path.exists(zip_path) and (time.time() - os.path.getmtime(zip_path)) < GTFS_CACHE_MAX_AGE_H * 3600
        if fresh:
            arcpy.AddMessage(f"GTFS: {label} – použit stažený soubor mladší než {GTFS_CACHE_MAX_AGE_H} h")
        else:
            arcpy.AddMessage(f"Stahuji GTFS: {label} ({url}) – velký soubor, může to trvat několik minut...")
            tmp = zip_path + ".part"
            with requests.get(url, stream=True, timeout=(30, 900), headers={"User-Agent": "DostupnostVerejneVybavenosti/1.0"}) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=2 * 1024 * 1024):
                        if chunk:
                            f.write(chunk)
            os.replace(tmp, zip_path)
        if _crop_gtfs_any(zip_path, bbox_wgs, out_dir):
            arcpy.AddMessage(f"  -> {label}: spoje v řešeném území nalezeny -> ZAŘAZENO.")
            return out_dir
        arcpy.AddMessage(f"  -> {label}: v řešeném území nejsou žádné spoje -> přeskočeno.")
    except Exception as ex:
        arcpy.AddWarning(f"  -> {label}: {ex}")
    return None

def _download_national_gtfs(bbox_wgs: tuple, gtfs_root: str, cache_dir: str = None) -> list:
    """
    Regionální a celostátní feedy (Mobility Database + známé feedy + Spojenka), každý ořezaný na řešené území.
    Použijí se všechny, které mají v území spoje (duplicity nevadí – počítá se nejrychlejší spojení).
    """
    candidates = []
    seen = set()
    for label, url, fb in (NATIONAL_GTFS_URLS_AS_FEEDS + _tangero_latest_feed() + _mdb_cz_feeds(bbox_wgs) + KNOWN_CZ_FEEDS):
        if url in seen or url == PID_GTFS_URL:
            continue
        if fb and not _bbox_overlap(bbox_wgs, fb):
            continue
        seen.add(url)
        candidates.append((label, url))
    folders = []
    for i, (label, url) in enumerate(candidates):
        d = _download_cropped_feed(label, url, bbox_wgs, gtfs_root, i, cache_dir)
        if d:
            folders.append(d)
    return folders

def download_gtfs_feeds_for_bbox(bbox_wgs: tuple, work_dir: str) -> list:
    """
    Vždy stáhne AKTUÁLNÍ GTFS (nepoužívá nic ze starší cache):
      1) oficiální GTFS PID (data.pid.cz, aktualizuje se denně),
      2) celostátní a regionální feedy (Spojenka, CIS JŘ release, Mobility Database, známé feedy),
         každý ořezaný na řešené území – funguje pro celou ČR; surové ZIPy se drží v cache max. 24 h,
      3) až jako poslední možnost ručně dodané ZIPy ve složce <pracovní složka>/gtfs_manual
         (u těch se jen varuje a ověřuje platnost podle data).
    """
    gtfs_root = os.path.join(work_dir, "gtfs_feeds")
    shutil.rmtree(gtfs_root, ignore_errors=True)   # smaže staré stažené GTFS z předchozích běhů
    os.makedirs(gtfs_root, exist_ok=True)

    # PID pokrývá jen Prahu a Středočeský kraj -> mimo něj se vůbec nezkouší (žádné slepé stahování)
    pb = PID_REGION_BBOX
    inside_pid = pb[0] <= bbox_wgs[0] and bbox_wgs[2] <= pb[2] and pb[1] <= bbox_wgs[1] and bbox_wgs[3] <= pb[3]
    overlaps_pid = _bbox_overlap(bbox_wgs, pb, pad=0)
    pid_folders = []
    if overlaps_pid:
        pid_dir = _download_pid_gtfs(bbox_wgs, gtfs_root)
        if pid_dir:
            pid_folders = [pid_dir]
            if inside_pid:
                return pid_folders
            arcpy.AddMessage("Území zasahuje i mimo oblast PID -> doplním o celostátní zdroje.")
    else:
        arcpy.AddMessage("Území leží mimo oblast PID (Praha a Středočeský kraj) -> PID se nepoužije, beru celostátní zdroje.")

    folders = pid_folders + _download_national_gtfs(bbox_wgs, gtfs_root, os.path.join(work_dir, "gtfs_cache"))
    if folders:
        return folders

    manual = _gtfs_manual_folders(work_dir, gtfs_root, bbox_wgs)
    if manual:
        arcpy.AddWarning(
            f"Aktuální GTFS se nepodařilo stáhnout – používám ručně dodané ({len(manual)} zdrojů ze složky gtfs_manual). "
            "Může být zastaralé, zkontrolujte platnost v následující hlášce."
        )
        return manual

    raise RuntimeError(
        "Nepodařilo se stáhnout aktuální GTFS pro řešené území! Stáhněte GTFS ručně "
        f"(např. {PID_GTFS_URL}) a uložte ZIP do složky: {os.path.join(work_dir, 'gtfs_manual')}, pak spusťte znovu."
    )

def create_buffer_zone(study_area_fc: str, output_buffer_fc: str, distance_m: float = None) -> str:
    """Vytvoří obalovou zónu kolem řešeného území (výchozí 4 km)."""
    arcpy.analysis.Buffer(
        in_features=study_area_fc,
        out_feature_class=output_buffer_fc,
        buffer_distance_or_field=f"{distance_m:.0f} Meters" if distance_m else BUFFER_DISTANCE,
        dissolve_option="ALL"
    )
    return output_buffer_fc

def keep_within_distance(points_fc: str, study_area_fc: str, distance_m: float) -> int:
    """Smaže body dál než distance_m od řešeného území (vzdušně); vrací počet zbylých bodů."""
    geoms = [g for (g,) in arcpy.da.SearchCursor(study_area_fc, ["SHAPE@"]) if g]
    kept = 0
    with arcpy.da.UpdateCursor(points_fc, ["SHAPE@"]) as cur:
        for (pt,) in cur:
            if pt is None or min(g.distanceTo(pt) for g in geoms) > distance_m:
                cur.deleteRow()
            else:
                kept += 1
    return kept

def prepare_custom_pois(custom_pois_dict: dict, buffer_fc: str, output_gdb: str) -> dict:
    """Převede uživatelské vrstvy POI do EPSG:5514 a ořízne je na okolí řešeného území."""
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    prepared = {}
    for key, src_fc in custom_pois_dict.items():
        if not src_fc or not arcpy.Exists(src_fc):
            raise FileNotFoundError(f"Chybí vstupní vrstva POI pro kategorii '{key}': {src_fc}")
        out_fc = os.path.join(output_gdb, f"poi_{key}")
        temp_proj = os.path.join("memory", f"proj_poi_{key}")
        arcpy.management.Project(src_fc, temp_proj, sr_5514)
        arcpy.analysis.Clip(temp_proj, buffer_fc, out_fc)
        arcpy.management.Delete(temp_proj)
        prepared[key] = out_fc
    return prepared
