# -*- coding: utf-8 -*-
import os
import re
import arcpy
from arcpy.sa import Con, IsNull, CellStatistics, Raster
from config import STANDARDS, PRITOMNOST, WALK_SPEED_KMH, HOLE_FILL_HA

arcpy.CheckOutExtension("Network")
arcpy.CheckOutExtension("Spatial")

def resolve_standard_for_service(service_key: str, category: str, population: int, custom_cutoffs: dict = None) -> tuple:
    """Vybere síť (PEDESTRIAN/TRANSIT), limit a jednotku (Meters/Minutes) z Tabulky č. 1."""
    if custom_cutoffs and service_key in custom_cutoffs and custom_cutoffs[service_key] is not None:
        net_type, val, unit = custom_cutoffs[service_key]
        return (net_type, float(val), unit)

    svc = STANDARDS[service_key]
    rules = svc["pravidla"]
    thr = svc.get("prahy", {}).get(category)
    if thr is not None:
        return rules.get(f"{category}_{'nad' if population >= thr else 'pod'}_{thr}")
    return rules.get(category)      # None = standard se v této kategorii neuplatňuje

def _enum(cls, *names):
    """Vrátí první existující hodnotu enumu (názvy se mezi verzemi Pro liší); jinak vypíše dostupné."""
    for n in names:
        if hasattr(cls, n):
            return getattr(cls, n)
    raise AttributeError(f"{cls.__name__}: žádná z hodnot {names}; dostupné: {[m for m in dir(cls) if not m.startswith('_')]}")

def _edge_source_names(nd_path: str) -> list:
    """Názvy zdrojů hran sítě (např. ['cesty']); prázdný seznam s varováním, když je nelze zjistit."""
    try:
        names = [src.name for src in arcpy.Describe(nd_path).edgeSources]
        if names:
            return names
        reason = "síť nevrátila žádný zdroj hran"
    except Exception as ex:
        reason = str(ex)
    arcpy.AddWarning(f"Nepodařilo se zjistit zdroje hran sítě ({reason}) – odpojené úseky cest nelze vynechat.")
    return []

def run_service_area(
    nd_path: str,
    facilities_fc: str,
    cutoff_value: float,
    impedance_attr: str,
    output_poly_fc: str,
    travel_time_datetime: str = None
) -> str:
    """
    Service Area přes arcpy.nax s EXPLICITNÍMI jednotkami (výchozí jednotka vzdálenosti v nax je kilometr,
    takže bez nastavení by se limit 600 vyložil jako 600 km a polygon by pokryl celé území):
    - impedance_attr == 'Length'            -> limit v METRECH (pěší síť)
    - impedance_attr == 'PublicTransitTime' -> limit v MINUTÁCH (VHD + chůze)
    Všechna zařízení jedné služby se řeší společně; polygony se slévají do jednoho (DISSOLVE).
    """
    import datetime as _dt
    import time as _time
    _t0 = _time.time()
    nax = arcpy.nax
    is_transit = (impedance_attr == "PublicTransitTime")
    layer_name = f"ND_{os.path.basename(output_poly_fc)}"

    nax.MakeNetworkDatasetLayer(nd_path, layer_name)
    try:
        modes = nax.GetTravelModes(layer_name)
        edge_sources = []
        if is_transit:
            travel_mode = modes["Public transit time"]
        else:
            # Ručně vytvořená pěší síť: režim chůze, jehož impedance je vzdálenost (metry)
            dist_modes = [m for m in modes.values() if m.impedance and m.impedance == getattr(m, "distanceAttributeName", None)]
            if dist_modes:
                travel_mode = dist_modes[0]
                arcpy.AddMessage(f"  Režim pohybu: {travel_mode.name} (impedance {travel_mode.impedance})")
            else:
                travel_mode = modes["Public transit time"]
                travel_mode.impedance = "Length"          # záloha: síť ze šablony MHD
            edge_sources = _edge_source_names(nd_path)
        # Diagnostika režimu: jednotky impedance musí odpovídat limitu (metry u pěší sítě), jinak by se 600 vyložilo jako 600 minut
        imp_units = None
        try:
            for a in arcpy.Describe(nd_path).attributes:
                if a.name == travel_mode.impedance:
                    imp_units = a.units
        except Exception:
            pass
        arcpy.AddMessage(f"  Režim '{travel_mode.name}': impedance={travel_mode.impedance} ({imp_units}), "
                         f"časový náklad={getattr(travel_mode, 'timeAttributeName', None)}, "
                         f"nákladová vzdálenost={getattr(travel_mode, 'distanceAttributeName', None)}, "
                         f"typ={getattr(travel_mode, 'type', None)}, U-turny={getattr(travel_mode, 'uturnPolicy', None)}")
        if not is_transit and imp_units and str(imp_units).lower() not in ("meters", "metres", "m", "kilometers", "feet", "miles", "yards"):
            raise RuntimeError(f"Pěší režim '{travel_mode.name}' má impedanci v jednotkách '{imp_units}', ale limit je v metrech. "
                               f"Zvolte síť s režimem, jehož impedancí je vzdálenost.")
        if is_transit:
            try:
                params = dict(travel_mode.attributeParameters or {})
                params[("WalkTime", "Walk speed (meters per minute)")] = (WALK_SPEED_KMH * 1000.0) / 60.0
                travel_mode.attributeParameters = params
            except Exception as ex:
                arcpy.AddWarning(f"Rychlost chůze se nepodařilo nastavit ({ex}) – platí hodnota ze šablony sítě.")

        unit_txt = "min" if is_transit else "m"
        arcpy.AddMessage(f"  Service Area: impedance={travel_mode.impedance}, limit={cutoff_value:g} {unit_txt}, "
                         f"jednotky vzdálenosti=Meters, čas=Minutes")

        def _new_solver(sources):
            """Nový solver pro každý pokus, aby v něm nezůstalo nastavení z předchozího neúspěšného pokusu."""
            sa = nax.ServiceArea(layer_name)
            sa.travelMode = travel_mode
            sa.travelDirection = _enum(nax.TravelDirection, 'ToFacility', 'ToFacilities')  # kdo se dostane K zařízení
            sa.distanceUnits = _enum(nax.DistanceUnits, 'Meters')
            sa.timeUnits = _enum(nax.TimeUnits, 'Minutes')
            sa.defaultImpedanceCutoffs = [float(cutoff_value)]
            sa.outputType = _enum(nax.ServiceAreaOutputType, 'Polygons')
            sa.geometryAtOverlap = _enum(nax.ServiceAreaOverlapGeometry, 'Dissolve')
            sa.geometryAtCutoff = _enum(nax.ServiceAreaPolygonCutoffGeometry, 'Disks')
            sa.polygonDetail = _enum(nax.ServiceAreaPolygonDetail, 'High')
            sa.polygonBufferDistance = 50
            sa.polygonBufferDistanceUnits = nax.DistanceUnits.Meters
            sa.searchTolerance = 250
            sa.searchToleranceUnits = nax.DistanceUnits.Meters
            if is_transit:
                sa.timeOfDay = _dt.datetime.strptime(travel_time_datetime, "%Y-%m-%d %H:%M:%S")
            else:
                sa.timeOfDay = None
            if sources:
                sa.searchSources = sources
            sa.load(nax.ServiceAreaInputDataType.Facilities, facilities_fc)
            return sa

        # Zařízení se mají přichytit jen na cesty (ne na linky MHD ani zastávky), nejdřív jen na souvislou síť (hlavni = 1),
        # aby neskončila na odpojeném ostrůvku, ze kterého se nikam nedá dojít
        result = None
        names = ["Streets"] if is_transit else [n for n in edge_sources if n not in ("LineVariantElements", "StopConnectors")]
        attempts = [("výchozí (všechny zdroje – méně přesné!)", None)]
        if names:
            attempts = [("jen souvislá síť cest (hlavni = 1)", [[n, "hlavni = 1"] for n in names]),
                        ("všechny cesty vč. odpojených úseků", [[n, ""] for n in names])] + attempts
        n_fac = 0
        for desc, sources in attempts:
            try:
                sa = _new_solver(sources)
                n_fac = sa.count(nax.ServiceAreaInputDataType.Facilities)
                result = sa.solve()
            except Exception as ex:
                arcpy.AddWarning(f"Solve ({desc}) selhal: {ex}")
                result = None
                continue
            if result.solveSucceeded:
                arcpy.AddMessage(f"  Přichycení zařízení: {desc} | zařízení: {n_fac}")
                break
            arcpy.AddWarning(f"Solve ({desc}) selhal: {[m[-1] for m in result.solverMessages(nax.MessageSeverity.All)]}")
        if not result or not result.solveSucceeded:
            raise RuntimeError("Service Area se nepodařilo vyřešit.")

        result.export(nax.ServiceAreaOutputDataType.Polygons, output_poly_fc)
    finally:
        try:
            arcpy.management.Delete(layer_name)
        except Exception:
            pass

    n_poly = int(arcpy.management.GetCount(output_poly_fc)[0])
    area_ha = sum(a for (a,) in arcpy.da.SearchCursor(output_poly_fc, ["SHAPE@AREA"])) / 10000.0
    msg = f"  Polygonů dosahu: {n_poly}, plocha {area_ha:.1f} ha, zařízení {n_fac}, čas výpočtu {_time.time() - _t0:.0f} s"
    if not is_transit:
        ref = 3.14159 * (cutoff_value + 50) ** 2 / 10000.0
        msg += f" (vzdušný kruh o poloměru limitu = {ref:.0f} ha na zařízení; po síti je dosah vždy menší)"
        if area_ha > 1.2 * ref * max(n_fac, 1):
            arcpy.AddWarning(f"Plocha dosahu ({area_ha:.0f} ha) je větší než součet vzdušných kruhů všech zařízení ({ref * n_fac:.0f} ha) – "
                             f"limit se zřejmě neuplatnil (špatná jednotka nebo režim). Výsledek je nevěrohodný.")
    arcpy.AddMessage(msg)
    return output_poly_fc

def _area_ha(fc: str) -> float:
    return sum(a or 0.0 for (a,) in arcpy.da.SearchCursor(fc, ["SHAPE@AREA"])) / 10000.0

def repair_polygons(fc: str, what: str) -> None:
    """Opraví geometrii (sebeprotínání, krátké hrany) přímo ve vrstvě; varuje, když se tím znatelně změní plocha."""
    before = _area_ha(fc)
    arcpy.management.RepairGeometry(fc, "DELETE_NULL")
    after = _area_ha(fc)
    if abs(after - before) > max(0.5, 0.01 * before):
        arcpy.AddWarning(f"Oprava geometrie ({what}) změnila plochu z {before:.1f} na {after:.1f} ha – výsledek zkontrolujte v mapě.")

def safe_clip(in_fc: str, clip_fc: str, out_fc: str, what: str) -> None:
    """
    Ořez polygonů dosahu na území. Nástroj Clip někdy skončí chybou 160196 (Invalid Topology) kvůli drobným vadám
    složitých polygonů ze Service Area -> zkusí se Pairwise Clip a nakonec ořez po vyhlazení hranic o 0,1 m.
    """
    def _smoothed():
        tmp = in_fc + "_g"
        arcpy.analysis.PairwiseBuffer(in_fc, tmp, "0.1 Meters", "ALL")
        try:
            arcpy.management.RepairGeometry(tmp, "DELETE_NULL")
            arcpy.analysis.PairwiseClip(tmp, clip_fc, out_fc)
        finally:
            arcpy.management.Delete(tmp)

    steps = (("Clip", lambda: arcpy.analysis.Clip(in_fc, clip_fc, out_fc)),
             ("Pairwise Clip", lambda: arcpy.analysis.PairwiseClip(in_fc, clip_fc, out_fc)),
             ("Pairwise Clip po vyhlazení o 0,1 m", _smoothed))
    last = None
    for name, fn in steps:
        try:
            if arcpy.Exists(out_fc):
                arcpy.management.Delete(out_fc)      # zbytek po neúspěšném pokusu
            fn()
            if last is not None:
                arcpy.AddMessage(f"  Ořez dosahu '{what}' proběhl náhradním postupem: {name}.")
            return
        except Exception as ex:
            last = ex
            arcpy.AddMessage(f"  Ořez dosahu '{what}' nástrojem {name} selhal: {str(ex).strip().splitlines()[0] if str(ex).strip() else type(ex).__name__}")
    raise RuntimeError(f"Dosah služby '{what}' se nepodařilo oříznout na řešené území ({last}).")

def evaluate_buildings_and_rasterize(*args, **kwargs) -> tuple:
    """Vyhodnocení s dočasným nastavením extent/snapRaster/mask; po skončení se vrátí původní hodnoty,
    jinak by se další kroky (kopie bodů zařízení, počty v okolí) omezily jen na obdélník kolem obce."""
    old = {n: getattr(arcpy.env, n) for n in ("extent", "snapRaster", "mask")}
    try:
        return _evaluate_buildings_and_rasterize(*args, **kwargs)
    finally:
        for n, v in old.items():
            setattr(arcpy.env, n, v)

def _evaluate_buildings_and_rasterize(
    study_area_fc: str,
    buildings_fc: str,
    service_polygons: dict,
    output_gdb: str,
    cell_size: int = 10,
    facilities: dict = None
) -> tuple:
    """
    1. Vektorově vyhodnotí dostupnost všech počítaných služeb přímo na budovách RSO (zachovává budobyev).
    2. Převede výsledné polygony služeb na rastry 10x10 m (1/0) a sečte je do souhrnného rastru.
    service_polygons: {služba: [(polygony dosahu nebo None, zóna, popisek), ...]}; zóna = obce, pro které daný limit platí.
    facilities: {služba: body zařízení} – jen pro vysvětlení, proč služba v území nic neobsluhuje.
    """
    arcpy.env.overwriteOutput = True
    arcpy.env.extent = study_area_fc

    if buildings_fc and arcpy.Exists(buildings_fc):
        arcpy.management.AddField(buildings_fc, "pocet_sluzeb", "SHORT")
        arcpy.management.CalculateField(buildings_fc, "pocet_sluzeb", "0", "PYTHON3")
        buildings_layer = "buildings_lyr"
        arcpy.management.MakeFeatureLayer(buildings_fc, buildings_layer)
    else:
        buildings_layer = None

    base_raster = os.path.join(output_gdb, "base_area_10m")
    arcpy.management.AddField(study_area_fc, "zero_val", "SHORT")
    arcpy.management.CalculateField(study_area_fc, "zero_val", "0", "PYTHON3")
    arcpy.conversion.PolygonToRaster(study_area_fc, "zero_val", base_raster, "CELL_CENTER", cellsize=cell_size)

    arcpy.env.snapRaster = base_raster
    arcpy.env.mask = base_raster

    rasters_to_sum = []
    polygon_outputs = {}

    def _selected_count(lyr) -> int:
        fid = arcpy.Describe(lyr).FIDSet
        return len(fid.split(";")) if fid else 0

    for service_key, parts in service_polygons.items():
        clipped_fc = os.path.join(output_gdb, f"dosah_{service_key}")
        part_fcs = []
        for i, (poly_fc, zone_fc, label) in enumerate(parts):
            if not poly_fc or not arcpy.Exists(poly_fc) or int(arcpy.management.GetCount(poly_fc)[0]) == 0:
                continue
            dissolved_fc = os.path.join(output_gdb, f"tmp_dissolved_{service_key}")
            repair_polygons(poly_fc, f"dosah {service_key}")
            arcpy.management.Dissolve(poly_fc, dissolved_fc)
            if HOLE_FILL_HA and HOLE_FILL_HA > 0:
                # Buffer 50 m kolem dosažených cest nechává díry uvnitř bloků, polí a lesů – malé díry se vyplní
                filled_fc = os.path.join(output_gdb, f"tmp_filled_{service_key}")
                arcpy.management.EliminatePolygonPart(dissolved_fc, filled_fc, "AREA", f"{HOLE_FILL_HA * 10000:.0f} SquareMeters",
                                                      part_option="CONTAINED_ONLY")
                arcpy.management.Delete(dissolved_fc)
                dissolved_fc = filled_fc
            part_fc = clipped_fc if len(parts) == 1 else os.path.join(output_gdb, f"tmp_dosah_{service_key}_{i}")
            repair_polygons(dissolved_fc, f"dosah {service_key} po vyplnění děr")
            safe_clip(dissolved_fc, zone_fc, part_fc, service_key)
            arcpy.management.Delete(dissolved_fc)
            if int(arcpy.management.GetCount(part_fc)[0]) > 0:
                arcpy.management.AddField(part_fc, "obslouzeno", "SHORT")
                arcpy.management.CalculateField(part_fc, "obslouzeno", "1", "PYTHON3")
                arcpy.management.AddField(part_fc, "sluzba", "TEXT", field_length=120)
                arcpy.management.CalculateField(part_fc, "sluzba", repr(label[:120]), "PYTHON3")
                part_fcs.append(part_fc)
            elif part_fc != clipped_fc:
                arcpy.management.Delete(part_fc)
        has_area = bool(part_fcs)
        if has_area and part_fcs[0] != clipped_fc:
            arcpy.management.Merge(part_fcs, clipped_fc)      # různé limity v různých obcích -> jeden polygon na limit
            for p in part_fcs:
                arcpy.management.Delete(p)

        if buildings_layer:
            field_srv = f"dost_{service_key}"
            arcpy.management.AddField(buildings_fc, field_srv, "SHORT")
            arcpy.management.CalculateField(buildings_fc, field_srv, "0", "PYTHON3")

            if has_area:
                arcpy.management.SelectLayerByLocation(buildings_layer, "INTERSECT", clipped_fc)
                if _selected_count(buildings_layer) > 0:
                    arcpy.management.CalculateField(buildings_layer, field_srv, "1", "PYTHON3")
                    arcpy.management.CalculateField(buildings_layer, "pocet_sluzeb", "!pocet_sluzeb! + 1", "PYTHON3")
                arcpy.management.SelectLayerByAttribute(buildings_layer, "CLEAR_SELECTION")

        binary_raster_path = os.path.join(output_gdb, f"ras_{service_key}_10m")

        if has_area:
            polygon_outputs[service_key] = clipped_fc

            raw_raster = os.path.join(output_gdb, f"tmp_ras_{service_key}")
            arcpy.conversion.PolygonToRaster(clipped_fc, "obslouzeno", raw_raster, "CELL_CENTER", cellsize=cell_size)
            binary_raster = Con(IsNull(raw_raster), 0, 1)
            binary_raster.save(binary_raster_path)
            arcpy.management.Delete(raw_raster)
        else:
            fac = (facilities or {}).get(service_key)
            n_in = _count_within(fac, study_area_fc)
            if n_in:
                arcpy.AddWarning(f"Služba '{service_key}': v území leží {n_in} zařízení, ale dosah vyšel prázdný – PODEZŘELÝ VÝSLEDEK, "
                                 f"zkontrolujte vrstvy poi_{service_key} a sa_{service_key}.")
            else:
                arcpy.AddWarning(f"Služba '{service_key}': data neobsahují v řešeném území žádné zařízení a dosah okolních sem nezasahuje "
                                 "-> rastr samé 0. Ověřte, že zařízení v obci opravdu chybí (OSM bývá neúplné); případně zadejte vlastní vrstvu POI.")
            zero_raster = Raster(base_raster) * 0
            zero_raster.save(binary_raster_path)

        rasters_to_sum.append(binary_raster_path)

    final_sum_raster = os.path.join(output_gdb, "dostupnost_soucet_10m")
    sum_out = CellStatistics(rasters_to_sum, "SUM", "DATA")
    sum_out.save(final_sum_raster)

    return final_sum_raster, buildings_fc, polygon_outputs


def _count_within(fc: str, study_area_fc: str) -> int:
    """Počet bodů vrstvy uvnitř řešeného území."""
    if not fc or not arcpy.Exists(fc):
        return 0
    lyr = "cnt_lyr"
    arcpy.management.MakeFeatureLayer(fc, lyr)
    try:
        arcpy.management.SelectLayerByLocation(lyr, "WITHIN", study_area_fc)
        return int(arcpy.management.GetCount(lyr)[0])
    finally:
        arcpy.management.Delete(lyr)


SCHOOL_KEYS = ("ms", "zs", "ss", "zus", "zus_bc")      # řádky tabulky, u kterých se uvádí i počet škol bez opakování
_RSSZ_ID_RE = re.compile(r"^rssz_(\d+)_\d+$")


def count_schools(ids) -> int:
    """
    Počet škol bez opakování: místa výuky téže školy mají v rejstříku stejné IZO (ID 'rssz_<IZO>_<kód adresy>').
    Škola, která je jen v OSM, IZO nemá a počítá se každý objekt zvlášť.
    """
    schools = set()
    for x in ids:
        m = _RSSZ_ID_RE.match(str(x))
        schools.add(f"izo_{int(m.group(1))}" if m else str(x))
    return len(schools)


def _ids_within(fc: str, zone_fc: str):
    """ID bodů (osm_id) uvnitř zóny; None, když vrstva ID nemá (vlastní vrstva POI)."""
    if not fc or not arcpy.Exists(fc):
        return []
    if "osm_id" not in [f.name for f in arcpy.ListFields(fc)]:
        return None
    lyr = "ids_lyr"
    arcpy.management.MakeFeatureLayer(fc, lyr)
    try:
        arcpy.management.SelectLayerByLocation(lyr, "WITHIN", zone_fc)
        return [i for (i,) in arcpy.da.SearchCursor(lyr, ["osm_id"])]
    finally:
        arcpy.management.Delete(lyr)


def format_rule(rule) -> str:
    """Čitelný limit, např. '600 m pěšky'."""
    if not rule:
        return ""
    net, val, unit = rule
    return f"{val:g} {'m' if unit == 'Meters' else 'min'} " + {"TRANSIT": "MHD+chůze", "AIR": "vzdušně"}.get(net, "pěšky")


def build_facility_table(obce: list, presence_pts_fc: str, final_pois: dict, out_table: str) -> str:
    """
    Tabulka počtu zařízení, pro každou obec zvlášť (obce: [{kod, nazev, obyvatel, kategorie, pravidla, fc}]):
    - 'dostupnost': všechny služby z Tabulky 1 s fyzickou/časovou dostupností (počet zařízení v obci i v celém okolí, použitý limit),
    - 'struktura': sídelně strukturální standardy (počet zařízení v obci a ano/ne podle kategorie a počtu obyvatel).
    - 'pocet_v_obci' u škol = místa výuky (každá adresa zvlášť), 'pocet_skol' = školy bez opakování (podle IZO);
      u ostatních služeb a u vlastní vrstvy škol je 'pocet_skol' prázdný.
      Zařízení s více třídami téhož standardu (např. praktik i gynekolog) se počítá jednou.
    """
    out_dir, out_name = os.path.split(out_table)
    if arcpy.Exists(out_table):
        arcpy.management.Delete(out_table)
    arcpy.management.CreateTable(out_dir, out_name)
    table_fields = (("kod_obce", "TEXT", 10), ("obec", "TEXT", 100), ("kategorie", "TEXT", 5), ("obyvatel", "LONG", None),
                    ("typ_standardu", "TEXT", 20), ("kod", "TEXT", 30), ("nazev", "TEXT", 120),
                    ("uplatnuje_se", "TEXT", 10), ("limit_dostupnosti", "TEXT", 40),
                    ("pocet_v_obci", "LONG", None), ("pocet_skol", "LONG", None), ("pocet_v_okoli", "LONG", None), ("pritomno", "TEXT", 20))
    for fld, typ, ln in table_fields:
        if ln:
            arcpy.management.AddField(out_table, fld, typ, field_length=ln)
        else:
            arcpy.management.AddField(out_table, fld, typ)

    n_okoli = {}
    for key in STANDARDS:
        fc = final_pois.get(key)
        n_okoli[key] = int(arcpy.management.GetCount(fc)[0]) if fc and arcpy.Exists(fc) else 0

    rows = []
    for ob in obce:
        head = (ob["kod"], ob["nazev"][:100], ob["kategorie"], ob["obyvatel"])
        for key, svc in STANDARDS.items():
            n_obec = _count_within(final_pois.get(key), ob["fc"])
            ids = _ids_within(final_pois.get(key), ob["fc"]) if key in SCHOOL_KEYS else None
            n_skol = count_schools(ids) if ids is not None else None
            rule = ob["pravidla"].get(key)
            rows.append(head + ("dostupnost", key, svc["nazev"], "ano" if rule else "ne", format_rule(rule), n_obec, n_skol, n_okoli[key],
                                "" if not rule else ("ano" if n_obec else "ne")))

        have = {}       # třída -> množina ID zařízení v obci
        if presence_pts_fc and arcpy.Exists(presence_pts_fc):
            lyr = "pres_lyr"
            arcpy.management.MakeFeatureLayer(presence_pts_fc, lyr)
            arcpy.management.SelectLayerByLocation(lyr, "WITHIN", ob["fc"])
            for typ, src_id in arcpy.da.SearchCursor(lyr, ["typ", "zdroj_id"]):
                have.setdefault(typ, set()).add(src_id)
            arcpy.management.Delete(lyr)
        for r in PRITOMNOST:
            applies = ob["kategorie"] in r["kat"] and (r["min_obyv"] is None or ob["obyvatel"] > r["min_obyv"])
            ids = set().union(*(have.get(c, set()) for c in r["tridy"]))
            n = len(ids)
            n_skol = count_schools(ids) if r["key"] in SCHOOL_KEYS else None
            rows.append(head + ("struktura", r["key"], r["nazev"], "ano" if applies else "ne", "", n, n_skol, None,
                                ("ne" if n == 0 else "ano") if applies else "neuplatňuje se"))

    with arcpy.da.InsertCursor(out_table, [f[0] for f in table_fields]) as cur:
        for row in rows:
            cur.insertRow(row)
            if row[7] == "ano":
                pocet = f"{row[9]} v obci" if row[10] is None else f"{row[10]} škol na {row[9]} místech v obci"
                arcpy.AddMessage(f"  {row[1]} [{row[4]}] {row[6]}: {pocet}" + (f" ({row[8]})" if row[8] else "") + f" -> {row[12]}")
    return out_table
