# -*- coding: utf-8 -*-
# Dostupnost veřejné vybavenosti, verze 1.0
import os
import re
import sys
import traceback
import unicodedata
import importlib
import datetime
import arcpy

TOOLBOX_DIR = os.path.dirname(os.path.abspath(__file__))
# Složka této verze musí být v sys.path první, jinak by se mohly načíst moduly jiné verze nástroje (např. v35)
if TOOLBOX_DIR in sys.path:
    sys.path.remove(TOOLBOX_DIR)
sys.path.insert(0, TOOLBOX_DIR)

# Zahodí moduly z paměti ArcGIS Pro, aby se při Refresh i při otevření nové verze načetly soubory z této složky
for _name in ("config", "osm_classes", "nrpzs", "rejstrik_skol", "rpss", "data_prep", "osm_downloader", "network_builder", "analysis"):
    sys.modules.pop(_name, None)
importlib.invalidate_caches()

from config import (
    TARGET_SR_WKID, RASTER_CELL_SIZE, DEFAULT_TEMPLATE_FILENAME, PED_TEMPLATE_FILENAME,
    STANDARDS, MIN_OKOLI_M, okoli_pro_pravidlo, urci_kategorii_uzemi
)
from data_prep import (
    resolve_obce_from_ruian,
    get_csu_populations,
    get_ruian_town_codes,
    download_cuzk_obec_polygons_by_obce,
    download_and_prepare_buildings_rso,
    download_gtfs_feeds_for_bbox,
    pick_gtfs_travel_datetime,
    create_buffer_zone,
    keep_within_distance,
    prepare_custom_pois
)
from osm_downloader import (
    get_wgs84_bbox,
    download_osm_roads,
    download_osm_pois,
    check_manual_osm_files,
    find_manual_geojson,
    OSM_SOURCE_TURBO,
    OSM_SOURCE_AUTO
)
from network_builder import (
    build_pedestrian_network,
    build_transit_network
)
from analysis import (
    resolve_standard_for_service,
    format_rule,
    repair_polygons,
    run_service_area,
    build_facility_table,
    evaluate_buildings_and_rasterize
)


def _default_travel_datetime() -> str:
    """Výchozí čas odjezdu: nejbližší pracovní den (po–pá) po dnešku v 7:30 (GTFS bývá platné jen pár týdnů dopředu)."""
    d = datetime.date.today() + datetime.timedelta(days=1)
    while d.weekday() > 4:
        d += datetime.timedelta(days=1)
    return f"{d:%Y-%m-%d} 07:30:00"


def parse_obce_input(raw_str: str) -> tuple:
    """Rozdělí vstupní řetězec obcí na 6místné RÚIAN kódy a textové názvy obcí."""
    codes = []
    names = []
    if not raw_str:
        return codes, names
    for item in str(raw_str).replace(";", ",").split(","):
        token = item.strip()
        if not token:
            continue
        if token.isdigit() and len(token) == 6:
            codes.append(token)
        else:
            names.append(token)
    return codes, names


_LIMIT_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(m|metr\w*|km|kilometr\w*|min|minut\w*)\.?$", re.I)


def parse_custom_cutoff(raw_str: str):
    """Převede volitelný vlastní limit ('600 m', '1,5 km', '30 min', i bez mezery) na (net_type, val, unit)."""
    s = re.sub(r"(?<=\d)\s+(?=\d)", "", str(raw_str or "").strip())      # '1 000 m' -> '1000 m'
    if not s:
        return None
    m = _LIMIT_RE.match(s)
    val = float(m.group(1).replace(",", ".")) if m else 0.0
    if val <= 0:
        raise ValueError(f"Vlastní limit '{raw_str}' není platný. Zadejte číslo a jednotku, např. '600 m', '1,5 km' nebo '30 min'.")
    unit = m.group(2).lower()
    if unit.startswith("min"):
        return ("TRANSIT", val, "Minutes")
    return ("PEDESTRIAN", val * 1000.0 if unit.startswith("k") else val, "Meters")


def parse_population(raw_str: str) -> dict:
    """
    Ručně zadaný počet obyvatel: '3600' -> {None: 3600}; pro více obcí 'kód=počet' oddělené čárkou -> {'539643': 3600, ...}.
    """
    out = {}
    txt = re.sub(r"\s+", "", str(raw_str or ""))
    if not txt:
        return out
    for item in re.split(r"[,;]", txt):
        m = re.match(r"^(?:(\d{6})=)?(\d+)$", item)
        if not m or int(m.group(2)) <= 0 or m.group(1) in out:
            raise ValueError(f"Počet obyvatel '{raw_str}' není platný. Zadejte jedno číslo (např. 3600), "
                             "u více obcí kód=počet oddělené čárkou (např. 539643=3600, 539210=1500).")
        out[m.group(1)] = int(m.group(2))
    if None in out and len(out) > 1:
        raise ValueError("Počet obyvatel: u více obcí uveďte u každého čísla kód obce (např. 539643=3600, 539210=1500).")
    return out


def output_gdb_name(nazvy: list) -> str:
    """Název výstupní geodatabáze podle obcí a času běhu, např. Dostupnost_Revnice_20261227_1310.gdb."""
    txt = unicodedata.normalize("NFKD", "_".join(nazvy)).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "_", txt).strip("_")[:40].strip("_") or "uzemi"
    return f"Dostupnost_{slug}_{datetime.datetime.now():%Y%m%d_%H%M%S}.gdb"


class Toolbox(object):
    def __init__(self):
        self.label = "Dostupnost veřejné vybavenosti (MMR)"
        self.alias = "DostupnostVerejneVybavenosti"
        self.tools = [AnalyzaDostupnosti]


class AnalyzaDostupnosti(object):
    def __init__(self):
        self.label = "Analýza dostupnosti veřejné vybavenosti"
        self.description = (
            "Automatizovaný nástroj dle metodiky MMR: stáhne hranice obcí (ČÚZK), "
            "budovy s obyvateli (ČSÚ RSO), síť cest a POI (OSM) a jízdní řády (GTFS), "
            "sestaví Network Dataset a vyhodnotí dostupnost všech druhů vybavenosti z Tabulky 1 (pěšky, VHD i vzdušnou čarou)."
        )
        self.canRunInBackground = False

    def getParameterInfo(self):
        p_obce = arcpy.Parameter(
            displayName="Kódy nebo názvy obcí (oddělené čárkou, např. Řevnice nebo 539643)",
            name="obce_vstup",
            datatype="GPString",
            parameterType="Optional",
            direction="Input"
        )

        p_custom_area = arcpy.Parameter(
            displayName="Vlastní polygon řešeného území (volitelné – přepíše stahování obcí z ČÚZK)",
            name="custom_study_area",
            datatype="DEFeatureClass",
            parameterType="Optional",
            direction="Input"
        )
        p_custom_area.filter.list = ["Polygon"]

        p_rozvojova = arcpy.Parameter(
            displayName="Území je rozvojovou oblastí (kategorie B dle metodiky MMR)",
            name="je_rozvojova_oblast",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input"
        )
        p_rozvojova.value = False

        p_kategorie = arcpy.Parameter(
            displayName="Kategorie území (ponechte prázdné pro automatické určení dle počtu obyvatel)",
            name="kategorie_uzemi",
            datatype="GPString",
            parameterType="Optional",
            direction="Input"
        )
        p_kategorie.filter.type = "ValueList"
        p_kategorie.filter.list = ["A", "B", "C", "D"]

        p_obyvatel = arcpy.Parameter(
            displayName="Počet obyvatel obce (povinné u vlastního polygonu; jinak se zjistí z ČSÚ; více obcí: kód=počet, kód=počet)",
            name="pocet_obyvatel",
            datatype="GPString",
            parameterType="Optional",
            direction="Input"
        )

        p_gtfs_time = arcpy.Parameter(
            displayName="Datum a čas odjezdu pro výpočet VHD (formát RRRR-MM-DD HH:MM:SS)",
            name="travel_time_datetime",
            datatype="GPString",
            parameterType="Optional",
            direction="Input"
        )
        p_gtfs_time.value = _default_travel_datetime()

        p_out_dir = arcpy.Parameter(
            displayName="Výstupní pracovní složka",
            name="output_workspace",
            datatype="DEFolder",
            parameterType="Required",
            direction="Input"
        )

        # Volitelné vlastní vrstvy POI a budov
        p_rso_buildings = arcpy.Parameter(
            displayName="Vlastní vrstva budov RSO s atributem budobyev (volitelné)",
            name="custom_rso_buildings",
            datatype="DEFeatureClass",
            parameterType="Optional",
            direction="Input",
            category="Volitelná vlastní vstupní data"
        )

        # Vlastní vrstvy POI a vlastní limity: pro každou službu z config.STANDARDS
        p_pois, p_lims = [], []
        for k, svc in STANDARDS.items():
            p_pois.append(arcpy.Parameter(
                displayName=f"Vlastní vrstva POI: {svc['nazev']} (volitelné)", name=f"poi_{k}",
                datatype="DEFeatureClass", parameterType="Optional", direction="Input",
                category="Volitelná vlastní vstupní data"))
        for k, svc in STANDARDS.items():
            p_lims.append(arcpy.Parameter(
                displayName=f"Vlastní limit: {svc['nazev']} (např. '600 m', '1,5 km' nebo '30 min')", name=f"lim_{k}",
                datatype="GPString", parameterType="Optional", direction="Input",
                category="Volitelné vlastní limity dostupnosti"))

        p_osm_src = arcpy.Parameter(
            displayName="Zdroj OSM dat (cesty a POI)",
            name="osm_zdroj",
            datatype="GPString",
            parameterType="Optional",
            direction="Input"
        )
        p_osm_src.filter.type = "ValueList"
        p_osm_src.filter.list = [OSM_SOURCE_AUTO, OSM_SOURCE_TURBO]
        p_osm_src.value = OSM_SOURCE_AUTO

        # Výstupní parametry
        p_out_raster = arcpy.Parameter(
            displayName="Výstupní souhrnný rastr dostupnosti (počet obsloužených služeb)",
            name="out_raster",
            datatype="DERasterDataset",
            parameterType="Derived",
            direction="Output"
        )
        p_out_buildings = arcpy.Parameter(
            displayName="Výstupní vrstva budov RSO s vyhodnocením dostupnosti",
            name="out_buildings",
            datatype="DEFeatureClass",
            parameterType="Derived",
            direction="Output"
        )

        svc_names = {k: v["nazev"] for k, v in STANDARDS.items()}
        p_out_pres = arcpy.Parameter(displayName="Tabulka počtu zařízení a přítomnosti služeb v obci",
                         name="out_tabulka_zarizeni", datatype="DETable", parameterType="Derived", direction="Output")
        out_polys, out_pts = [], []
        for k, nm in svc_names.items():
            out_polys.append(arcpy.Parameter(displayName=f"Dosah: {nm}", name=f"out_dosah_{k}",
                             datatype="DEFeatureClass", parameterType="Derived", direction="Output"))
        for k, nm in svc_names.items():
            out_pts.append(arcpy.Parameter(displayName=f"Zařízení: {nm}", name=f"out_zarizeni_{k}",
                           datatype="DEFeatureClass", parameterType="Derived", direction="Output"))

        return [
            p_obce, p_custom_area, p_rozvojova, p_kategorie, p_obyvatel, p_gtfs_time, p_out_dir,
            p_rso_buildings
        ] + p_pois + p_lims + [
            p_out_raster, p_out_buildings, p_osm_src
        ] + out_polys + out_pts + [p_out_pres]

    def isLicensed(self):
        return True

    def updateParameters(self, parameters):
        return

    def updateMessages(self, parameters):
        obce_val = parameters[0].valueAsText
        custom_area_val = parameters[1].valueAsText
        if not obce_val and not custom_area_val:
            parameters[0].setErrorMessage("Zadejte alespoň jednu obec (kód nebo název), nebo vyberte vlastní polygon řešeného území.")
        else:
            parameters[0].clearMessage()

        by_name = {p.name: p for p in parameters}
        p_pop = by_name["pocet_obyvatel"]
        p_pop.clearMessage()
        try:
            pops = parse_population(p_pop.valueAsText)
            if custom_area_val and not pops and not by_name["custom_rso_buildings"].valueAsText:
                p_pop.setErrorMessage("U vlastního polygonu zadejte počet obyvatel obce (určuje kategorii i použité limity).")
        except ValueError as ex:
            p_pop.setErrorMessage(str(ex))
        for k in STANDARDS:
            p_lim = by_name[f"lim_{k}"]
            p_lim.clearMessage()
            try:
                parse_custom_cutoff(p_lim.valueAsText)
            except ValueError as ex:
                p_lim.setErrorMessage(str(ex))
        return

    def execute(self, parameters, messages):
        try:
            arcpy.env.overwriteOutput = True
            sr_5514 = arcpy.SpatialReference(TARGET_SR_WKID)

            obce_vstup = parameters[0].valueAsText
            custom_study_area = parameters[1].valueAsText
            je_rozvojova = bool(parameters[2].value)
            manual_kategorie = (parameters[3].valueAsText or "").strip().upper()
            manual_pops = parse_population(parameters[4].valueAsText)
            travel_time_dt = (parameters[5].valueAsText or _default_travel_datetime()).strip()
            work_dir = parameters[6].valueAsText

            custom_rso_fc = parameters[7].valueAsText
            svc_keys = list(STANDARDS.keys())
            n_srv = len(svc_keys)
            P_POI = 8                     # první vlastní vrstva POI
            P_LIM = P_POI + n_srv         # první vlastní limit
            P_RASTER = P_LIM + n_srv      # souhrnný rastr, +1 budovy, +2 zdroj OSM
            P_POLY = P_RASTER + 3         # polygony dosahu, za nimi body zařízení, nakonec tabulka
            custom_pois_raw = {k: parameters[P_POI + i].valueAsText for i, k in enumerate(svc_keys)}
            custom_limits_raw = {k: parse_custom_cutoff(parameters[P_LIM + i].valueAsText) for i, k in enumerate(svc_keys)}

            osm_source = (parameters[P_RASTER + 2].valueAsText or OSM_SOURCE_AUTO).strip()
            os.makedirs(work_dir, exist_ok=True)

            # 1. Obce řešeného území; každá má vlastní počet obyvatel, kategorii a limity
            use_custom_area = bool(custom_study_area and arcpy.Exists(custom_study_area))
            if use_custom_area:
                if any(manual_pops) or len(manual_pops) > 1:
                    raise ValueError("U vlastního polygonu zadejte počet obyvatel jako jedno číslo.")
                ruian_obce = {}
                obce = [{"kod": "", "nazev": "Vlastní území", "obyvatel": manual_pops.get(None)}]
            else:
                codes, names = parse_obce_input(obce_vstup)
                ruian_obce = resolve_obce_from_ruian(codes, names)
                if None in manual_pops:
                    if len(ruian_obce) > 1:
                        raise ValueError("Zadali jste více obcí – počet obyvatel uveďte pro každou zvlášť (kód=počet, kód=počet).")
                    manual_pops = {next(iter(ruian_obce)): manual_pops[None]}
                unknown = [k for k in manual_pops if k not in ruian_obce]
                if unknown:
                    raise ValueError(f"Počet obyvatel je zadán pro obce mimo řešené území: {', '.join(unknown)}.")
                csu_pops = get_csu_populations({k: v for k, v in ruian_obce.items() if k not in manual_pops})
                obce = [{"kod": k, "nazev": v, "obyvatel": manual_pops.get(k) or csu_pops.get(k)} for k, v in ruian_obce.items()]

            # Každý běh má vlastní výstupní geodatabázi, předchozí výsledky zůstávají
            gdb_name = output_gdb_name([o["nazev"] for o in obce])
            out_gdb = os.path.join(work_dir, gdb_name)
            arcpy.management.CreateFileGDB(work_dir, gdb_name)
            arcpy.AddMessage(f"Výstupní geodatabáze: {out_gdb}")

            # 2. Hranice řešeného území
            study_area_fc = os.path.join(out_gdb, "resene_uzemi")
            if use_custom_area:
                arcpy.AddMessage("Používám vlastní polygon řešeného území...")
                temp_area = os.path.join("memory", "temp_custom_area")
                arcpy.management.Project(custom_study_area, temp_area, sr_5514)
                arcpy.management.Dissolve(temp_area, study_area_fc)
                arcpy.management.Delete(temp_area)
                obce[0]["fc"] = study_area_fc
            elif len(obce) == 1:
                download_cuzk_obec_polygons_by_obce([obce[0]["kod"]], work_dir, study_area_fc)
                obce[0]["fc"] = study_area_fc
            else:
                for o in obce:
                    o["fc"] = os.path.join(out_gdb, f"uzemi_{o['kod']}")
                    download_cuzk_obec_polygons_by_obce([o["kod"]], work_dir, o["fc"])
                merged = os.path.join("memory", "obce_merge")
                arcpy.management.Merge([o["fc"] for o in obce], merged)
                arcpy.management.Dissolve(merged, study_area_fc)
                arcpy.management.Delete(merged)

            for fc in dict.fromkeys([study_area_fc] + [o["fc"] for o in obce]):
                repair_polygons(fc, "hranice území")

            ext = arcpy.Describe(study_area_fc).extent
            w_km = (ext.XMax - ext.XMin) / 1000.0
            h_km = (ext.YMax - ext.YMin) / 1000.0
            arcpy.AddMessage(f"Řešené území: {w_km:.1f} x {h_km:.1f} km")
            if max(w_km, h_km) > 40:
                raise RuntimeError(
                    f"Řešené území je příliš rozsáhlé ({w_km:.0f} x {h_km:.0f} km) – pravděpodobně jste zadali "
                    f"více různých obcí nebo obec se stejným názvem. Zadejte konkrétní kód obce."
                )

            # 3. Budovy RSO, počet obyvatel, kategorie a limity pro každou obec
            buildings_fc = os.path.join(out_gdb, "budovy_rso")
            rso_info = download_and_prepare_buildings_rso(study_area_fc, work_dir, buildings_fc, custom_rso_fc)
            if len(obce) == 1 and not obce[0]["obyvatel"] and rso_info["sum_budobyev"]:
                obce[0]["obyvatel"] = rso_info["sum_budobyev"]
                arcpy.AddMessage(f"Počet obyvatel převzat ze součtu 'budobyev' v budovách: {obce[0]['obyvatel']}")
            missing = [o["nazev"] for o in obce if not o["obyvatel"]]
            if missing:
                raise RuntimeError(
                    f"Nepodařilo se zjistit počet obyvatel ({', '.join(missing)}). Závisí na něm kategorie území i použité limity – "
                    "zadejte ho v poli 'Počet obyvatel obce'."
                )

            towns = set()
            if ruian_obce and manual_kategorie not in ("A", "B", "C", "D") and any(1000 <= o["obyvatel"] < 2000 for o in obce):
                towns = get_ruian_town_codes(list(ruian_obce.keys()))
            groups = {}                   # {služba: {pravidlo: [obce, pro které platí]}}
            for o in obce:
                o["kategorie"] = manual_kategorie if manual_kategorie in ("A", "B", "C", "D") else \
                    urci_kategorii_uzemi(o["obyvatel"], je_rozvojova, o["kod"] in towns)
                o["pravidla"] = {}
                arcpy.AddMessage(f"=== {o['nazev']}: obyvatel = {o['obyvatel']} | kategorie = {o['kategorie']} ===")
                for srv_key in svc_keys:
                    rule = resolve_standard_for_service(srv_key, o["kategorie"], o["obyvatel"], custom_limits_raw)
                    if rule is None:
                        arcpy.AddMessage(f"  Standard [{srv_key}]: v kategorii {o['kategorie']} se neuplatňuje – přeskakuji.")
                        continue
                    rule = (rule[0], float(rule[1]), rule[2])
                    o["pravidla"][srv_key] = rule
                    groups.setdefault(srv_key, {}).setdefault(rule, []).append(o)
                    arcpy.AddMessage(f"  Standard [{srv_key}]: {format_rule(rule)}")
            all_rules = [r for by_rule in groups.values() for r in by_rule]
            need_pedestrian = any(r[0] == "PEDESTRIAN" for r in all_rules)
            need_transit = any(r[0] == "TRANSIT" for r in all_rules)

            # 4. Okolí: zařízení podle nejdelšího limitu dané služby, cesty podle nejdelšího limitu počítaného po síti
            okoli_sluzby = {k: max([okoli_pro_pravidlo(r) for r in groups.get(k, {})] or [float(MIN_OKOLI_M)]) for k in svc_keys}
            okoli_cesty = max([okoli_pro_pravidlo(r) for r in all_rules if r[0] != "AIR"] or [float(MIN_OKOLI_M)])
            okoli_poi = max([okoli_cesty] + list(okoli_sluzby.values()))
            arcpy.AddMessage(f"Okolí řešeného území: cesty {okoli_cesty / 1000:g} km, zařízení {okoli_poi / 1000:g} km")
            if okoli_cesty > MIN_OKOLI_M:
                arcpy.AddMessage("  Větší okolí kvůli delším limitům – stahování a stavba sítě potrvají déle.")
            buffer_fc = os.path.join(out_gdb, "okoli_cesty")
            create_buffer_zone(study_area_fc, buffer_fc, okoli_cesty)
            bbox_wgs = get_wgs84_bbox(buffer_fc)
            poi_buffer_fc, poi_bbox = buffer_fc, bbox_wgs
            if okoli_poi > okoli_cesty:
                poi_buffer_fc = os.path.join(out_gdb, "okoli_zarizeni")
                create_buffer_zone(study_area_fc, poi_buffer_fc, okoli_poi)
                poi_bbox = get_wgs84_bbox(poi_buffer_fc)

            # 5. Stažení cestní sítě a POI z OSM (příp. doplnění vlastních POI)
            if osm_source == OSM_SOURCE_TURBO:
                # Rychlá kontrola hned na začátku: chybí-li soubory z Turbo, nástroj skončí s odkazy ke stažení
                check_manual_osm_files(bbox_wgs, work_dir, True, poi_bbox)
            if okoli_poi > MIN_OKOLI_M and find_manual_geojson(work_dir):
                arcpy.AddWarning(f"V pracovní složce je ručně stažený soubor osm_poi.geojson. Tento výpočet potřebuje zařízení do {okoli_poi / 1000:g} km "
                                 "od území – pokud je soubor menší, smažte ho a stáhněte znovu.")
            roads_fc = os.path.join(out_gdb, "osm_cesty")
            download_osm_roads(bbox_wgs, roads_fc, work_dir, osm_source)
            osm_pois = download_osm_pois(poi_bbox, out_gdb, work_dir, osm_source)

            provided_custom = {k: v for k, v in custom_pois_raw.items() if v}
            prepared_custom = prepare_custom_pois(provided_custom, poi_buffer_fc, out_gdb) if provided_custom else {}

            final_pois = {}
            for key in svc_keys:
                final_pois[key] = prepared_custom.get(key) or osm_pois.get(key)
                if final_pois[key] and arcpy.Exists(final_pois[key]):
                    n = keep_within_distance(final_pois[key], study_area_fc, okoli_sluzby[key])
                    arcpy.AddMessage(f"  [{key}] zařízení do {okoli_sluzby[key] / 1000:g} km od území: {n}")

            # 6. Sestavení potřebných sítí
            template_xml = os.path.join(TOOLBOX_DIR, DEFAULT_TEMPLATE_FILENAME)
            if not os.path.exists(template_xml):
                raise FileNotFoundError(f"Chybí XML šablona sítě: {template_xml}")

            ped_nd = None
            transit_nd = None

            if need_pedestrian:
                ped_gdb = os.path.join(work_dir, "Network_Pesky.gdb")
                ped_nd = build_pedestrian_network(ped_gdb, roads_fc, template_xml, sr_5514, os.path.join(TOOLBOX_DIR, PED_TEMPLATE_FILENAME))

            if need_transit:
                gtfs_folders = download_gtfs_feeds_for_bbox(bbox_wgs, work_dir)
                travel_time_dt = pick_gtfs_travel_datetime(travel_time_dt, gtfs_folders)
                transit_gdb = os.path.join(work_dir, "Network_VHD.gdb")
                transit_nd = build_transit_network(transit_gdb, roads_fc, gtfs_folders, template_xml, sr_5514)

            # 7. Dosah každé služby; mají-li obce různé limity, počítá se každý limit zvlášť a platí jen ve svých obcích
            service_polygons = {}
            for srv_key, by_rule in groups.items():
                fac_fc = final_pois[srv_key]
                has_fac = bool(fac_fc and arcpy.Exists(fac_fc) and int(arcpy.management.GetCount(fac_fc)[0]) > 0)
                if not has_fac:
                    arcpy.AddWarning(f"Pro službu '{srv_key}' nebyla v okolí nalezena žádná zařízení – dostupnost bude 0.")
                service_polygons[srv_key] = []
                for i, (rule, rule_obce) in enumerate(by_rule.items()):
                    net_type, cutoff_val, _ = rule
                    if len(rule_obce) == len(obce):
                        zone_fc = study_area_fc
                    elif len(rule_obce) == 1:
                        zone_fc = rule_obce[0]["fc"]
                    else:
                        zone_fc = os.path.join(out_gdb, f"zona_{srv_key}_{i}")
                        arcpy.management.Merge([o["fc"] for o in rule_obce], zone_fc)
                    sa_out_fc = None
                    if has_fac:
                        sa_out_fc = os.path.join(out_gdb, f"sa_{srv_key}" + (f"_{i}" if len(by_rule) > 1 else ""))
                        arcpy.AddMessage(f"[{srv_key}] {format_rule(rule)} – {', '.join(o['nazev'] for o in rule_obce)}")
                        if net_type == "AIR":
                            arcpy.analysis.Buffer(fac_fc, sa_out_fc, f"{cutoff_val:g} Meters", dissolve_option="ALL")
                        elif net_type == "PEDESTRIAN":
                            run_service_area(ped_nd, fac_fc, cutoff_val, "Length", sa_out_fc)
                        else:
                            run_service_area(transit_nd, fac_fc, cutoff_val, "PublicTransitTime", sa_out_fc, travel_time_dt)
                    service_polygons[srv_key].append((sa_out_fc, zone_fc, f"{srv_key} (limit {format_rule(rule)})"))

            # 8. Vyhodnocení na budovách RSO a souhrnná rasterizace
            final_raster, final_buildings, poly_outputs = evaluate_buildings_and_rasterize(
                study_area_fc, buildings_fc, service_polygons, out_gdb, RASTER_CELL_SIZE, final_pois
            )

            # Body zařízení po kategoriích (kopie použitých POI)
            point_outputs = {}
            for srv_key in groups:
                fac_fc = final_pois.get(srv_key)
                if fac_fc and arcpy.Exists(fac_fc) and int(arcpy.management.GetCount(fac_fc)[0]) > 0:
                    out_pts = os.path.join(out_gdb, f"zarizeni_{srv_key}")
                    arcpy.management.CopyFeatures(fac_fc, out_pts)
                    point_outputs[srv_key] = out_pts

            parameters[P_RASTER].value = final_raster
            if final_buildings and arcpy.Exists(final_buildings):
                parameters[P_RASTER + 1].value = final_buildings
            # Pořadí: polygony pod body zařízení, aby body byly vidět nad polygony
            for idx, srv_key in enumerate(svc_keys):
                if srv_key in poly_outputs:
                    parameters[P_POLY + idx].value = poly_outputs[srv_key]
                if srv_key in point_outputs:
                    parameters[P_POLY + n_srv + idx].value = point_outputs[srv_key]
            try:
                tbl = build_facility_table(
                    obce, osm_pois.get("_pritomnost"), final_pois, os.path.join(out_gdb, "tabulka_zarizeni"))
                parameters[P_POLY + 2 * n_srv].value = tbl
            except Exception as ex:
                arcpy.AddWarning(f"Tabulku zařízení se nepodařilo vytvořit: {ex}")
            arcpy.AddMessage("Analýza dostupnosti veřejné vybavenosti úspěšně dokončena!")

        except Exception as e:
            arcpy.AddError(f"Chyba při běhu nástroje: {e}")
            arcpy.AddError(traceback.format_exc())
            raise
