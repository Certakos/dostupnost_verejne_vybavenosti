# -*- coding: utf-8 -*-
import requests
import time
import json
import re
import arcpy
import os
import urllib.parse
import nrpzs
import rejstrik_skol
import rpss
from osm_classes import classify, classify_school, service_classes, SERVICE_CLASSES
from config import STANDARDS, PRITOMNOST, TARGET_SR_WKID, WGS84_WKID, WALK_SPEED_KMH, OVERPASS_URL, MIN_USEKU_HLAVNI

# Overpass odmítá výchozí User-Agent knihovny requests (HTTP 406) -> posíláme vlastní hlavičky
OVERPASS_HEADERS = {
    "User-Agent": "DostupnostVerejneVybavenosti/1.0 (ArcGIS Pro toolbox; akademicka analyza dostupnosti)",
    "Accept": "*/*",
}
OVERPASS_MIRRORS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    OVERPASS_URL,
    "https://lz4.overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
]

# Volba zdroje OSM dat (parametr nástroje)
OSM_SOURCE_AUTO = "Automaticky (Overpass API, výchozí)"
OSM_SOURCE_TURBO = "Jen ruční soubory z Overpass Turbo (záloha)"

_LAST_GOOD_MIRROR = [None]

def _ordered_mirrors() -> list:
    """Server, který naposledy fungoval, jde první (nečeká se znovu na servery, které už selhaly)."""
    good = _LAST_GOOD_MIRROR[0]
    return ([good] + [u for u in OVERPASS_MIRRORS if u != good]) if good else list(OVERPASS_MIRRORS)

def _overpass_post(query: str, timeout: int, rounds: int = 4):
    """POST na Overpass s vlastním User-Agentem; zkouší více serverů a opakuje s pauzou (servery bývají přetížené)."""
    last = None
    for rnd in range(1, rounds + 1):
        for url in _ordered_mirrors():
            try:
                r = requests.post(url, data={"data": query}, headers=OVERPASS_HEADERS, timeout=min(timeout, 100))
                if r.status_code == 200:
                    try:
                        remark = str(r.json().get("remark") or "")
                        if "error" in remark.lower():      # HTTP 200, ale data jsou neúplná (čas nebo paměť serveru)
                            raise RuntimeError(remark)
                        _LAST_GOOD_MIRROR[0] = url
                        arcpy.AddMessage(f"  Overpass: data stažena ze serveru {url}")
                        return r
                    except Exception as ex:
                        last = f"{url} -> neplatná nebo neúplná odpověď ({str(ex)[:150]})"
                else:
                    last = f"{url} -> HTTP {r.status_code}"
            except Exception as ex:
                last = f"{url} -> {ex}"
            arcpy.AddWarning(f"Overpass (kolo {rnd}/{rounds}) {last}")
        if rnd < rounds:
            wait = 20 * rnd
            arcpy.AddMessage(f"Všechny servery Overpass selhaly, čekám {wait} s a zkouším znovu...")
            time.sleep(wait)
    raise RuntimeError(f"Overpass API nedostupné ({last})")

def _pick_transform(from_sr, to_sr, extent=None):
    """Vybere geografickou transformaci WGS84 <-> S-JTSK (bez ní by data seděla o desítky až stovky metrů vedle)."""
    try:
        lst = arcpy.ListTransformations(from_sr, to_sr, extent) if extent else arcpy.ListTransformations(from_sr, to_sr)
        return lst[0] if lst else None
    except Exception:
        return None

def get_wgs84_bbox(feature_class_5514: str) -> tuple:
    """Získá bounding box (south, west, north, east) ve WGS84 z vrstvy v S-JTSK."""
    desc = arcpy.Describe(feature_class_5514)
    extent = desc.extent
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    sr_wgs = arcpy.SpatialReference(WGS84_WKID)

    array = arcpy.Array([
        arcpy.Point(extent.XMin, extent.YMin),
        arcpy.Point(extent.XMax, extent.YMin),
        arcpy.Point(extent.XMax, extent.YMax),
        arcpy.Point(extent.XMin, extent.YMax)
    ])
    tr = _pick_transform(sr_5514, sr_wgs, extent)
    poly = arcpy.Polygon(array, sr_5514)
    poly = poly.projectAs(sr_wgs, tr) if tr else poly.projectAs(sr_wgs)
    ext_wgs = poly.extent

    return (
        round(ext_wgs.YMin, 5),
        round(ext_wgs.XMin, 5),
        round(ext_wgs.YMax, 5),
        round(ext_wgs.XMax, 5)
    )

# Názvy souborů, které nástroj hledá v pracovní složce (ruční export z Overpass Turbo)
ROADS_BASENAME = "osm_cesty"   # osm_cesty.geojson nebo osm_cesty.json
POI_BASENAME = "osm_poi"       # osm_poi.geojson nebo osm_poi.json

# Verze dotazu: při změně dotazu se stará cache vytvořená nástrojem nepoužije (soubory z Turba bez 'bbox' zůstávají platné)
CACHE_VERSIONS = {"osm_cesty": 4, "osm_poi": 3}

def _cache_is_for_other_area(path: str, bbox: tuple) -> bool:
    """True, pokud soubor (uložený nástrojem, nese 'bbox') patří k jinému území než aktuální bbox."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        saved = data.get("bbox") if isinstance(data, dict) else None
        base = os.path.splitext(os.path.basename(path))[0]
        if saved and data.get("version") != CACHE_VERSIONS.get(base):
            return True
        if saved:
            return any(abs(a - b) > 1e-4 for a, b in zip(saved, bbox))
    except Exception:
        pass
    return False

def _find_manual_file(cache_dir: str, basename: str, bbox: tuple = None, source_mode: str = None):
    """
    Najde soubor s OSM daty (ruční export z Turba i cache nástroje). Cache uložená nástrojem pro jiné území
    se ignoruje (stáhne se znovu).
    """
    if not cache_dir:
        return None
    for ext in (".geojson", ".json"):
        pth = os.path.join(cache_dir, basename + ext)
        if os.path.exists(pth):
            if bbox and _cache_is_for_other_area(pth, bbox):
                arcpy.AddMessage(f"Soubor {os.path.basename(pth)} v pracovní složce je pro jiné území – ignoruji ho.")
                continue
            return pth
    return None

def find_manual_geojson(cache_dir: str) -> bool:
    """True, pokud v pracovní složce leží ručně stažený soubor se zařízeními (osm_poi.geojson)."""
    return bool(cache_dir) and os.path.exists(os.path.join(cache_dir, POI_BASENAME + ".geojson"))

def _roads_query(bbox: tuple) -> str:
    """Stejné tagy jako ve vyzkoušeném ručním dotazu (regex bez ukotvení, tedy vč. *_link), bez filtrů access/foot."""
    south, west, north, east = bbox
    return f"""
    [out:json][timeout:180];
    (
      way["highway"~"footway|path|pedestrian|residential|living_street|service|track|steps|unclassified|tertiary|secondary"]
        ({south},{west},{north},{east});
    );
    out geom;
    """

def _poi_combined_query(bbox: tuple) -> str:
    s, w, n, e = bbox
    return f"""[out:json][timeout:180];
(
  nwr["amenity"~"^(doctors|clinic|hospital|dentist|pharmacy|kindergarten|school|college|music_school|library|post_office|fire_station|community_centre|social_centre|youth_centre|social_facility|nursing_home|theatre|events_venue)$"]({s},{w},{n},{e});
  nwr["healthcare"~"^(doctor|clinic|centre|dentist|pharmacy|hospital)$"]({s},{w},{n},{e});
  nwr["leisure"~"^(playground|pitch|sports_centre|stadium)$"]({s},{w},{n},{e});
);
out center;"""

def _save_cache(cache_dir: str, basename: str, elements: list, bbox: tuple = None):
    """Uloží stažená data do pracovní složky; příští běh pro stejné území je pak okamžitý."""
    if not cache_dir:
        return
    try:
        with open(os.path.join(cache_dir, basename + ".json"), "w", encoding="utf-8") as f:
            json.dump({"bbox": list(bbox) if bbox else None, "version": CACHE_VERSIONS.get(basename), "elements": elements}, f)
    except Exception as ex:
        arcpy.AddWarning(f"Cache OSM dat se nepodařilo uložit: {ex}")

def _turbo_link(query: str) -> str:
    """Odkaz, který v Overpass Turbo otevře dotaz a rovnou ho spustí (&R)."""
    return "https://overpass-turbo.eu/?Q=" + urllib.parse.quote(query.strip(), safe="") + "&R"

def _turbo_instructions(items: list) -> str:
    """items: seznam (popis, dotaz, cesta_bez_pripony). Vrátí návod ke stažení z Overpass Turbo."""
    lines = ["Chybí data z OSM. Stáhněte je z Overpass Turbo (každý soubor cca 10 s):"]
    for k, (what, query, target) in enumerate(items, 1):
        lines += [
            "",
            f"{k}) {what}",
            f"   a) Otevřete odkaz (dotaz se sám spustí): {_turbo_link(query)}",
            "   b) Po dokončení: Export -> Data -> GeoJSON -> 'download'",
            f"   c) Soubor uložte (přejmenujte) jako: {target}.geojson",
        ]
    lines += ["", "Pak nástroj spusťte znovu se stejnou pracovní složkou (nic dalšího se nemění)."]
    return "\n".join(lines)

def _roads_extent_warning(elements: list, bbox: tuple):
    """Upozorní, když soubor s cestami nepokrývá celé území (např. jiná obec/menší výřez)."""
    lats, lons = [], []
    for el in elements:
        for pt in (el.get("geometry") or []):
            if pt:
                lats.append(pt["lat"])
                lons.append(pt["lon"])
    if not lats:
        return
    s, w, n, e = bbox
    tol = 0.004
    if min(lats) > s + tol or max(lats) < n - tol or min(lons) > w + tol or max(lons) < e - tol:
        arcpy.AddWarning(
            "Soubor s cestami nepokrývá celé území včetně potřebného okolí (bbox "
            f"{bbox}; v souboru lat {min(lats):.4f}–{max(lats):.4f}, lon {min(lons):.4f}–{max(lons):.4f}). "
            "Zařízení na okraji mohou být odříznutá od sítě – zvažte nové stažení.")

def check_manual_osm_files(bbox: tuple, cache_dir: str, need_pois: bool = True, poi_bbox: tuple = None, need_roads: bool = True):
    """
    Režim Overpass Turbo: před jakýmkoli zdlouhavým krokem ověří, že soubory existují.
    Když chybí, vypíše odkazy (s předvyplněným dotazem) a nástroj skončí.
    """
    items = []
    poi_bbox = poi_bbox or bbox          # zařízení mohou mít větší okolí než cesty (např. pošta 10 km vzdušně)
    if need_roads and not _find_manual_file(cache_dir, ROADS_BASENAME, bbox):
        items.append(("Cestní síť (soubor osm_cesty)", _roads_query(bbox), os.path.join(cache_dir, ROADS_BASENAME)))
    if need_pois and not _find_manual_file(cache_dir, POI_BASENAME, poi_bbox):
        items.append(("Zařízení / POI (soubor osm_poi)", _poi_combined_query(poi_bbox), os.path.join(cache_dir, POI_BASENAME)))
    if items:
        arcpy.AddError(_turbo_instructions(items))
        raise RuntimeError("Chybí soubory z Overpass Turbo – postup je vypsán výše (odkazy se spustí sami).")

def _element_latlon(el: dict):
    """Vrátí (lat, lon) prvku z Overpass JSON: uzel, 'out center', 'bounds' nebo 'geometry'."""
    if "lat" in el and "lon" in el:
        return el["lat"], el["lon"]
    c = el.get("center")
    if c:
        return c["lat"], c["lon"]
    b = el.get("bounds")
    if b:
        return (b["minlat"] + b["maxlat"]) / 2.0, (b["minlon"] + b["maxlon"]) / 2.0
    g = [pt for pt in (el.get("geometry") or []) if pt]
    if g:
        lats = [pt["lat"] for pt in g]
        lons = [pt["lon"] for pt in g]
        return (min(lats) + max(lats)) / 2.0, (min(lons) + max(lons)) / 2.0
    return None

def _flatten_coords(coords):
    """Rekurzivně vypíše všechny dvojice [lon, lat] z GeoJSON souřadnic."""
    if coords and isinstance(coords[0], (int, float)):
        yield coords
    else:
        for c in coords or []:
            yield from _flatten_coords(c)

def _geojson_to_elements(data: dict, mode: str) -> list:
    """
    Převede GeoJSON FeatureCollection (export z Overpass Turbo, WGS84) na strukturu prvků jako Overpass JSON.
    mode='roads' -> prvky typu way s 'geometry'; mode='poi' -> body (polygony zastoupeny středem jejich obálky).
    """
    elements = []
    for i, feat in enumerate(data.get("features", [])):
        geom = feat.get("geometry") or {}
        gtype, coords = geom.get("type"), geom.get("coordinates")
        if not gtype or not coords:
            continue
        props = feat.get("properties") or {}
        fid = props.get("@id") or props.get("id") or feat.get("id") or str(i)
        if isinstance(props.get("tags"), dict):
            tags = props["tags"]
        else:
            tags = {k: v for k, v in props.items() if not str(k).startswith("@") and k not in ("id", "type", "tainted", "geometry", "meta", "relations")}
        m = re.search(r"\d+", str(fid))
        el_id = int(m.group()) if m else i

        if mode == "roads":
            if gtype == "LineString":
                lines = [coords]
            elif gtype == "MultiLineString":
                lines = coords
            elif gtype == "Polygon":
                lines = [coords[0]]
            elif gtype == "MultiPolygon":
                lines = [poly[0] for poly in coords]
            else:
                continue
            for line in lines:
                if len(line) >= 2:
                    elements.append({"type": "way", "id": el_id, "tags": tags,
                                     "geometry": [{"lat": c[1], "lon": c[0]} for c in line]})
        else:
            if gtype == "Point":
                lon, lat = coords[0], coords[1]
            else:
                pts = list(_flatten_coords(coords))
                if not pts:
                    continue
                lons = [c[0] for c in pts]
                lats = [c[1] for c in pts]
                lon, lat = (min(lons) + max(lons)) / 2.0, (min(lats) + max(lats)) / 2.0
            elements.append({"type": "node", "id": el_id, "lat": lat, "lon": lon, "tags": tags})
    return elements

def _load_manual_json(path: str, bbox: tuple, what: str, mode: str) -> list:
    """Načte ručně stažený soubor z Overpass Turbo (GeoJSON nebo raw JSON) a ověří, že leží v řešeném území."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        elements = _geojson_to_elements(data, mode)
        fmt = "GeoJSON"
    else:
        elements = data.get("elements", [])
        fmt = "Overpass JSON"
    s, w, n, e = bbox
    pad = 0.03
    ok = not elements
    for el in elements[:300]:
        ll = _element_latlon(el)
        if ll and s - pad <= ll[0] <= n + pad and w - pad <= ll[1] <= e + pad:
            ok = True
            break
    if not ok:
        raise ValueError(f"Soubor {path} ({what}) neleží v řešeném území (bbox {bbox}) – stáhli jste data pro jinou obec?")
    arcpy.AddMessage(f"Používám ručně stažená data ({what}, {fmt}) ze souboru {path}: {len(elements)} prvků.")
    return elements

# Třídění školství je v osm_classes.py (classify_school)

def _poi_classes(key: str, tags: dict) -> list:
    """Třídy objektu patřící do dané služby (třídění v osm_classes.py)."""
    return service_classes(key, tags) if key in SERVICE_CLASSES else []

def _poi_match(key: str, tags: dict) -> bool:
    return bool(_poi_classes(key, tags))

def _coord_key(lon: float, lat: float) -> tuple:
    return (round(lon, 7), round(lat, 7))

def _count_coord_usage(elements: list) -> dict:
    """Spočítá, kolikrát se každý vrchol (souřadnice) vyskytuje napříč všemi cestami."""
    cnt = {}
    for el in elements:
        if el.get("type") != "way" or "geometry" not in el:
            continue
        for pt in el["geometry"]:
            k = _coord_key(pt["lon"], pt["lat"])
            cnt[k] = cnt.get(k, 0) + 1
    return cnt

def _split_indices(geom: list, cnt: dict) -> list:
    """
    Indexy (od, do) úseků cesty rozdělené ve vrcholech sdílených s jinou cestou.
    OSM cesty se v křižovatkách neděli na koncích, ale sdílí vrchol -> bez rozdělení se
    při konektivitě 'End Point' vnitřní ulice nepropojí. Mosty (bez sdíleného vrcholu) se nepropojí správně.
    """
    n = len(geom)
    cuts = [0]
    for i in range(1, n - 1):
        if cnt.get(_coord_key(geom[i]["lon"], geom[i]["lat"]), 0) >= 2:
            cuts.append(i)
    cuts.append(n - 1)
    return [(a, b) for a, b in zip(cuts[:-1], cuts[1:]) if b > a]

def download_osm_roads(bbox: tuple, output_fc: str, cache_dir: str = None, source_mode: str = OSM_SOURCE_AUTO) -> str:
    """
    Získá cestní síť z OSM a uloží ji jako Feature Class v EPSG:5514.
    Pokud v cache_dir leží soubor osm_cesty.json (ruční export z Overpass Turbo), použije se ten.
    Jinak se zkusí Overpass API; při selhání se vypíše přesný postup ručního stažení.
    """
    south, west, north, east = bbox
    manual = _find_manual_file(cache_dir, ROADS_BASENAME, bbox)

    elements = None
    if manual:
        try:
            elements = _load_manual_json(manual, bbox, "cesty", "roads")
            _roads_extent_warning(elements, bbox)
        except ValueError:
            if source_mode == OSM_SOURCE_TURBO:
                raise
            arcpy.AddMessage("Uložená data cest jsou pro jiné území – stahuji znovu.")
            manual = None
    if manual:
        pass
    elif source_mode == OSM_SOURCE_TURBO and cache_dir:
        check_manual_osm_files(bbox, cache_dir, need_pois=False)
        elements = []
    else:
        arcpy.AddMessage(f"Stahuji cestní síť z Overpass API pro bbox: {bbox}...")
        try:
            response = _overpass_post(_roads_query(bbox), 320)
        except Exception:
            if cache_dir:
                arcpy.AddError(_turbo_instructions([("Cestní síť (soubor osm_cesty)", _roads_query(bbox), os.path.join(cache_dir, ROADS_BASENAME))]))
            raise
        elements = response.json().get("elements", [])
        _save_cache(cache_dir, ROADS_BASENAME, elements, bbox)
    arcpy.AddMessage(f"Načteno {len(elements)} liniových prvků z OSM.")

    out_workspace, out_name = os.path.split(output_fc)
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    sr_wgs = arcpy.SpatialReference(WGS84_WKID)

    if arcpy.Exists(output_fc):
        arcpy.management.Delete(output_fc)

    arcpy.management.CreateFeatureclass(out_workspace, out_name, "POLYLINE", spatial_reference=sr_5514)
    arcpy.management.AddField(output_fc, "osm_id", "TEXT", field_length=30)
    arcpy.management.AddField(output_fc, "highway", "TEXT", field_length=50)
    arcpy.management.AddField(output_fc, "delka_m", "DOUBLE")
    arcpy.management.AddField(output_fc, "cas_min", "DOUBLE")
    arcpy.management.AddField(output_fc, "hlavni", "SHORT")   # 1 = součást souvislé sítě, 0 = malý odpojený ostrůvek

    speed_m_per_min = (WALK_SPEED_KMH * 1000.0) / 60.0
    fields = ["SHAPE@", "osm_id", "highway", "delka_m", "cas_min", "hlavni"]
    tr = _pick_transform(sr_wgs, sr_5514, arcpy.Extent(west, south, east, north))
    arcpy.AddMessage(f"Transformace WGS84 -> S-JTSK: {tr or 'žádná nalezena (použije se výchozí)'}")

    cnt = _count_coord_usage(elements)
    n_ways = n_segments = 0

    # Diagnostika souvislosti sítě: úseky, které nejsou napojené na hlavní síť, v ní nikdy nebudou dosažitelné
    parent = {}
    def _find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    seg_nodes = []
    for el in elements:
        if el.get("type") != "way" or "geometry" not in el or len(el["geometry"]) < 2:
            continue
        g = el["geometry"]
        for a, b in _split_indices(g, cnt):
            ka, kb = _coord_key(g[a]["lon"], g[a]["lat"]), _coord_key(g[b]["lon"], g[b]["lat"])
            seg_nodes.append(ka)
            parent[_find(ka)] = _find(kb)
    sizes = {}
    for k in seg_nodes:
        r = _find(k)
        sizes[r] = sizes.get(r, 0) + 1
    main_root = max(sizes, key=sizes.get) if sizes else None
    # Hlavní je největší skupina a každá další dost velká (např. druhý břeh řeky, propojený jen silnicí mimo síť)
    main_roots = {r for r, v in sizes.items() if r == main_root or v >= MIN_USEKU_HLAVNI}
    n_off = sum(v for r, v in sizes.items() if r not in main_roots)
    arcpy.AddMessage(f"Souvislost sítě: hlavní síť {sum(sizes[r] for r in main_roots)} úseků ({len(main_roots)} velkých skupin), odpojených {n_off} v {len(sizes) - len(main_roots)} skupinách "
                     f"(pole 'hlavni' = 0 ve vrstvě cest).")
    seg_i = 0

    with arcpy.da.InsertCursor(output_fc, fields) as cursor:
        for el in elements:
            if el.get("type") != "way" or "geometry" not in el:
                continue
            geom = el["geometry"]
            if len(geom) < 2:
                continue
            n_ways += 1
            highway_type = el.get("tags", {}).get("highway", "")
            pts = [arcpy.Point(pt["lon"], pt["lat"]) for pt in geom]

            polyline_wgs = arcpy.Polyline(arcpy.Array(pts), sr_wgs)
            polyline_5514 = polyline_wgs.projectAs(sr_5514, tr) if tr else polyline_wgs.projectAs(sr_5514)

            part = polyline_5514.getPart(0)
            proj_pts = [part.getObject(i) for i in range(part.count)]
            same_vertices = (len(proj_pts) == len(geom))

            for a, b in _split_indices(geom, cnt):
                if same_vertices:
                    seg = arcpy.Polyline(arcpy.Array(proj_pts[a:b + 1]), sr_5514)
                else:
                    seg_wgs = arcpy.Polyline(arcpy.Array(pts[a:b + 1]), sr_wgs)
                    seg = seg_wgs.projectAs(sr_5514, tr) if tr else seg_wgs.projectAs(sr_5514)
                delka_m = seg.length
                is_main = 1 if _find(seg_nodes[seg_i]) in main_roots else 0
                seg_i += 1
                cursor.insertRow([seg, str(el["id"]), highway_type, delka_m, delka_m / speed_m_per_min, is_main])
                n_segments += 1

    arcpy.AddMessage(f"Cesty rozdělené v křižovatkách: {n_ways} cest -> {n_segments} úseků.")

    return output_fc

def _warn_failed_geocodes(what: str):
    """Upozorní na adresy, u kterých RÚIAN neodpověděl (do cache se neukládají, příští běh je zkusí znovu)."""
    n = len(rejstrik_skol.FAILED_CODES)
    if n:
        arcpy.AddWarning(f"RÚIAN neodpověděl na {n} adres {what} (z celé ČR) – některá zařízení mohou ve výsledku chybět. "
                         "Spusťte nástroj později znovu, chybějící adresy se doplní.")

def _presence_dedup(points: list, registers: dict) -> list:
    """
    Vyřadí body OSM, které už pokrývá registr. points: [(vrstva, třída, lat, lon, ...)],
    registers: {vrstva: (body registru, vzdálenost m, jen_stejná_třída)}.
    """
    out = []
    for p in points:
        reg = registers.get(p[0])
        if reg:
            pts, dist, same_class = reg
            near = [z for z in pts if not same_class or p[1] in z["classes"]]
            if near and not nrpzs.drop_near([(p[2], p[3])], near, dist):
                continue
        out.append(p)
    return out

def download_osm_pois(bbox: tuple, output_gdb: str, cache_dir: str = None, source_mode: str = OSM_SOURCE_AUTO) -> dict:
    """
    Získá 6 kategorií POI z OSM do bodových vrstev v EPSG:5514.
    Pokud v cache_dir leží soubor osm_poi.json (ruční export z Overpass Turbo), kategorie se z něj roztřídí podle tagů.
    """
    s, w, n, e = bbox
    sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)
    sr_wgs = arcpy.SpatialReference(WGS84_WKID)
    poi_fcs = {}
    tr = _pick_transform(sr_wgs, sr_5514, arcpy.Extent(w, s, e, n))

    manual = _find_manual_file(cache_dir, POI_BASENAME, bbox)
    manual_elements = None
    if manual:
        try:
            manual_elements = _load_manual_json(manual, bbox, "POI", "poi")
        except ValueError:
            if source_mode == OSM_SOURCE_TURBO:
                raise
            arcpy.AddMessage("Uložená data POI jsou pro jiné území – stahuji znovu.")
            manual = None
    if manual:
        pass
    elif source_mode == OSM_SOURCE_TURBO and cache_dir:
        check_manual_osm_files(bbox, cache_dir, need_pois=True, need_roads=False)
    else:
        arcpy.AddMessage("Stahuji POI z Overpass API (jeden společný dotaz)...")
        try:
            resp = _overpass_post(_poi_combined_query(bbox), 200)
        except Exception:
            if cache_dir:
                arcpy.AddError(_turbo_instructions([("Zařízení / POI (soubor osm_poi)", _poi_combined_query(bbox), os.path.join(cache_dir, POI_BASENAME))]))
            raise
        manual_elements = resp.json().get("elements", [])
        _save_cache(cache_dir, POI_BASENAME, manual_elements, bbox)

    nz_all = []
    rssz = []
    rpss_pts = []
    try:
        rpss_pts = rpss.fetch_rpss(bbox, cache_dir)
        arcpy.AddMessage(f"  RPSS (MPSV): {len(rpss_pts)} míst sociálních služeb v území.")
        _warn_failed_geocodes("sociálních služeb")
    except Exception as ex:
        arcpy.AddWarning(f"Registr sociálních služeb (RPSS) se nepodařilo načíst ({ex}) – sociální služby jen z OSM.")
    try:
        rssz = rejstrik_skol.fetch_rssz(bbox, cache_dir)
        info = rejstrik_skol.SOURCE_INFO
        (arcpy.AddWarning if info["warn"] else arcpy.AddMessage)("  " + info["text"])
        arcpy.AddMessage(f"  Vyřazeno {rejstrik_skol.SKIPPED_UNITS['n']} jídelen, internátů, VOŠ a jiných zařízení, "
                         "která mají v názvu střední školu nebo ZUŠ (celá ČR).")
        arcpy.AddMessage(f"  Rejstřík škol (MŠMT): {len(rssz)} míst výuky v území (první běh může trvat – geokódování adres v RÚIAN).")
        _warn_failed_geocodes("škol")
    except Exception as ex:
        arcpy.AddWarning(f"Rejstřík škol se nepodařilo načíst: {ex}. Školy jsou jen z OSM a mohou být neúplné.")
    for key in STANDARDS.keys():
        fc_path = os.path.join(output_gdb, f"poi_{key}")
        if arcpy.Exists(fc_path):
            arcpy.management.Delete(fc_path)

        arcpy.management.CreateFeatureclass(output_gdb, f"poi_{key}", "POINT", spatial_reference=sr_5514)
        arcpy.management.AddField(fc_path, "osm_id", "TEXT", field_length=30)
        arcpy.management.AddField(fc_path, "nazev", "TEXT", field_length=150)
        arcpy.management.AddField(fc_path, "typ", "TEXT", field_length=40)   # symbologická třída (u školství ms / zs_1 / zs_uplna / zs_neurceno / ss)

        elements = [el for el in manual_elements if _poi_match(key, el.get("tags", {}))]
        extra = []
        if key == "zdravotnictvi":
            try:
                nz = nrpzs.fetch_nrpzs(bbox, cache_dir)
                pts = [_element_latlon(el) or (0, 0) for el in elements]
                keep = nrpzs.drop_near(pts, nz)
                arcpy.AddMessage(f"  NRPZS: {len(nz)} zařízení v území; z OSM vyřazeno {len(elements) - len(keep)} duplicit (do 30 m).")
                elements = [elements[i] for i in keep]
                nz_all = nz
                allowed = SERVICE_CLASSES["zdravotnictvi"][1]
                extra = [dict(z, classes=[c for c in z["classes"] if c in allowed]) for z in nz]
                extra = [z for z in extra if z["classes"]]
            except Exception as ex:
                arcpy.AddWarning(f"NRPZS se nepodařilo načíst ({ex}) – zdravotnictví jen z OSM.")

        if key in ("ms", "zs", "ss") and rssz:
            allowed = SERVICE_CLASSES[key][1]
            extra = [dict(z, classes=[c for c in z["classes"] if c in allowed]) for z in rssz]
            extra = [z for z in extra if z["classes"]]
            pts = [_element_latlon(el) or (0, 0) for el in elements]
            keep = nrpzs.drop_near(pts, extra, 100.0)
            arcpy.AddMessage(f"  [{key}] rejstřík: {len(extra)} míst výuky; z OSM vyřazeno {len(elements) - len(keep)} duplicit (do 100 m).")
            elements = [elements[i] for i in keep]

        if key == "denni_sluzby" and rpss_pts:
            allowed = SERVICE_CLASSES[key][1]
            extra = [dict(z, classes=[c for c in z["classes"] if c in allowed]) for z in rpss_pts]
            extra = [z for z in extra if z["classes"]]
            pts = [_element_latlon(el) or (0, 0) for el in elements]
            keep = nrpzs.drop_near(pts, extra, 50.0)
            elements = [elements[i] for i in keep]

        count = 0
        class_counts = {}
        with arcpy.da.InsertCursor(fc_path, ["SHAPE@", "osm_id", "nazev", "typ"]) as cursor:
            for el in elements:
                ll = _element_latlon(el)
                if ll is None:
                    continue
                lat, lon = ll
                pt_wgs = arcpy.PointGeometry(arcpy.Point(lon, lat), sr_wgs)
                pt_5514 = pt_wgs.projectAs(sr_5514, tr) if tr else pt_wgs.projectAs(sr_5514)
                name = el.get("tags", {}).get("name", "Bez názvu")
                typ = ";".join(_poi_classes(key, el.get("tags", {}))) or key
                class_counts[typ] = class_counts.get(typ, 0) + 1
                cursor.insertRow([pt_5514, str(el["id"]), name[:150], typ])
                count += 1
            for z in extra:
                pt_wgs = arcpy.PointGeometry(arcpy.Point(z["lon"], z["lat"]), sr_wgs)
                pt_5514 = pt_wgs.projectAs(sr_5514, tr) if tr else pt_wgs.projectAs(sr_5514)
                typ = ";".join(z["classes"])
                class_counts[typ] = class_counts.get(typ, 0) + 1
                cursor.insertRow([pt_5514, z["id"], z["name"][:150], typ])
                count += 1

        poi_fcs[key] = fc_path
        detail = f" ({', '.join(f'{k}: {v}' for k, v in sorted(class_counts.items()))})" if class_counts else ""
        arcpy.AddMessage(f"  -> Uloženo {count} prvků do {fc_path}{detail}")

    # Body pro kontrolu přítomnosti v obci (sídelně strukturální standardy): jeden řádek na třídu
    pres_classes = {c for r in PRITOMNOST for c in r["tridy"]}
    pres_fc = os.path.join(output_gdb, "poi_pritomnost")
    if arcpy.Exists(pres_fc):
        arcpy.management.Delete(pres_fc)
    arcpy.management.CreateFeatureclass(output_gdb, "poi_pritomnost", "POINT", spatial_reference=sr_5514)
    arcpy.management.AddField(pres_fc, "nazev", "TEXT", field_length=150)
    arcpy.management.AddField(pres_fc, "typ", "TEXT", field_length=40)
    arcpy.management.AddField(pres_fc, "zdroj_id", "TEXT", field_length=80)   # zařízení s více třídami má stejné ID -> počítá se jednou
    n_pres = 0
    osm_pres = []
    for el in manual_elements or []:
        ll = _element_latlon(el)
        if ll is None:
            continue
        for layer, cls in classify(el.get("tags", {})):
            if cls in pres_classes:
                osm_pres.append((layer, cls, ll[0], ll[1], el.get("tags", {}).get("name"), f"osm_{el.get('type')}_{el.get('id')}"))
    n_all = len(osm_pres)
    osm_pres = _presence_dedup(osm_pres, {
        "Zdravotnictví": (nz_all, 30.0, False),
        "Školství": (rssz, 100.0, True),
        "Sociální služby": (rpss_pts, 50.0, True),
    })
    arcpy.AddMessage(f"  Přítomnost v obci: z OSM vyřazeno {n_all - len(osm_pres)} záznamů, které už jsou v registrech.")
    with arcpy.da.InsertCursor(pres_fc, ["SHAPE@", "nazev", "typ", "zdroj_id"]) as cur:
        def _add(lat, lon, name, cls, src_id):
            pt = arcpy.PointGeometry(arcpy.Point(lon, lat), sr_wgs)
            cur.insertRow([pt.projectAs(sr_5514, tr) if tr else pt.projectAs(sr_5514), (name or "Bez názvu")[:150], cls, str(src_id)[:80]])
        for _layer, cls, lat, lon, name, src_id in osm_pres:
            _add(lat, lon, name, cls, src_id)
            n_pres += 1
        for z in nz_all + rssz + rpss_pts:
            for cls in z["classes"]:
                if cls in pres_classes:
                    _add(z["lat"], z["lon"], z["name"], cls, z["id"])
                    n_pres += 1
    poi_fcs["_pritomnost"] = pres_fc
    arcpy.AddMessage(f"  Body pro kontrolu přítomnosti v obci: {n_pres}")

    # kontrola školství: školy, které nespadly do žádné třídy (typicky speciální a praktické školy), a ZUŠ
    try:
        unclassified = [el.get("tags", {}).get("name", "Bez názvu") for el in manual_elements
                        if el.get("tags", {}).get("amenity") == "school" and not classify_school(el.get("tags", {}))]
        n_zus = sum(1 for el in manual_elements if "zus" in classify_school(el.get("tags", {})))
        arcpy.AddMessage(f"  Školství – nezařazeno do žádné třídy: {len(unclassified)}"
                         + (f" (např. {', '.join(unclassified[:5])})" if unclassified else "") + f"; ZUŠ nalezeno: {n_zus}")
        zs_unknown = sum(1 for el in manual_elements if "zs_neurceno" in classify_school(el.get("tags", {})))
        if zs_unknown:
            arcpy.AddWarning(f"{zs_unknown} ZŠ z OSM nemá určený stupeň (isced:level / grades); rejstřík škol stupeň neuvádí – počítají se jako ZŠ bez rozlišení I. stupně a úplné.")
    except Exception:
        pass

    return poi_fcs
