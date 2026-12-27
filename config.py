# -*- coding: utf-8 -*-
import os

# --- ZÁKLADNÍ NASTAVENÍ PROSTŘEDÍ ---
TARGET_SR_WKID = 5514  # S-JTSK Křovák East-North
WGS84_WKID = 4326      # Pro komunikaci s Overpass API a GTFS
BUFFER_DISTANCE = "4000 Meters"   # výchozí (nejmenší) okolí
MIN_OKOLI_M = 4000                # nejmenší okolí řešeného území (m); delší limity ho samy zvětší, viz okoli_pro_pravidlo()
MHD_OKOLI_KMH = 20.0              # předpokládaná průměrná rychlost cesty MHD od dveří ke dveřím (vč. chůze a čekání);
                                  # okolí pro limit v minutách = rychlost * čas (30 min -> 10 km, 45 min -> 15 km)
MIN_USEKU_HLAVNI = 100            # souvislá skupina cest s aspoň tolika úseky se bere jako použitelná síť (pole hlavni = 1)
RASTER_CELL_SIZE = 10  # 10x10 metrů pro finální rasterizaci
HOLE_FILL_HA = 5.0     # díry v polygonech dosahu menší než tato plocha (ha) se vyplní; 0 = nevyplňovat
WALK_SPEED_KMH = 4.0   # Rychlost chůze dle metodiky MMR (4 km/h = 66.6667 m/min)

# Vestavěná XML šablona pro Network Dataset (přiložená ve stejné složce jako .pyt)
DEFAULT_TEMPLATE_FILENAME = "network_mhd_template.xml"
PED_TEMPLATE_FILENAME = "network_pesi_template.xml"   # export z ručně vytvořené pěší sítě (viz network_builder.build_pedestrian_network)

# Datové endpointy ČR
CUZK_KU_BASE_URL = "https://services.cuzk.gov.cz/shp/ku/epsg-5514"
CUZK_RUIAN_REST_URL = "https://ags.cuzk.gov.cz/arcgis/rest/services/RUIAN/Vyhledavaci_sluzba_nad_daty_RUIAN/MapServer"
CSU_DATASTAT_API_URL = "https://data.csu.gov.cz/api/dotaz/v1/data/vyber/OBY02AT02"
NKOD_DATASET_API_URL = "https://data.gov.cz/api/v2/dataset"
CSU_RSO_DATASET_ID = "7e225345-9ca2-43df-802c-44c3aeef1db7"
GTFS_FEEDS_JSON_URL = "https://motis.obehy.cz/get-feeds/feeds.json"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"

# --- STANDARDY DOSTUPNOSTI DLE TABULKY Č. 1 (MMR / ČVUT) ---
# Typ výpočtu: PEDESTRIAN = pěší síť (metry), TRANSIT = VHD + chůze (minuty), AIR = vzdušná vzdálenost (buffer, metry).
# 'prahy': {kategorie: počet obyvatel}; pravidlo se pak hledá pod klíčem '<kat>_nad_<práh>' nebo '<kat>_pod_<práh>'.
# Chybí-li pro kategorii pravidlo, standard se v ní neuplatňuje (služba se nepočítá).
# Pořadí klíčů určuje pořadí parametrů nástroje (vlastní POI, vlastní limity, výstupy) – každá služba má všechny tři.
def _all(t, v, u):
    return {k: (t, v, u) for k in "ABCD"}

STANDARDS = {
    "zdravotnictvi": {
        "nazev": "Zdravotnictví (ambulantní péče sk. 1 a lékárny)",
        "pravidla": {"A": ("PEDESTRIAN", 600, "Meters"), "B": ("PEDESTRIAN", 600, "Meters"),
                     "C": ("PEDESTRIAN", 600, "Meters"), "D": ("TRANSIT", 35, "Minutes")},
    },
    "ms": {
        "nazev": "Mateřské školy",
        "prahy": {"D": 1000},
        "pravidla": {"A": ("PEDESTRIAN", 600, "Meters"), "B": ("PEDESTRIAN", 600, "Meters"),
                     "C": ("PEDESTRIAN", 600, "Meters"),
                     "D_nad_1000": ("PEDESTRIAN", 600, "Meters"), "D_pod_1000": ("TRANSIT", 30, "Minutes")},
    },
    "zs": {
        "nazev": "Základní školy",
        "prahy": {"B": 2000, "D": 2000},
        "pravidla": {"A": ("PEDESTRIAN", 600, "Meters"),
                     "B_nad_2000": ("PEDESTRIAN", 800, "Meters"), "B_pod_2000": ("TRANSIT", 30, "Minutes"),
                     "C": ("PEDESTRIAN", 800, "Meters"),
                     "D_nad_2000": ("PEDESTRIAN", 800, "Meters"), "D_pod_2000": ("TRANSIT", 30, "Minutes")},
    },
    "ss": {
        "nazev": "Střední školy (vč. gymnázií)",
        "pravidla": {"A": ("TRANSIT", 45, "Minutes"), "B": ("TRANSIT", 45, "Minutes")},     # jen A, B (Tabulka 1)
    },
    "detske_parky": {
        "nazev": "Hřiště pro mladší školní děti",
        "pravidla": _all("PEDESTRIAN", 500, "Meters"),
    },
    "sportovni_hriste": {
        "nazev": "Hřiště pro mládež a dospělé",
        "pravidla": {"A": ("PEDESTRIAN", 500, "Meters"), "B": ("PEDESTRIAN", 500, "Meters"),
                     "C": ("PEDESTRIAN", 500, "Meters"), "D": ("PEDESTRIAN", 1000, "Meters")},
    },
    # ---- další funkce z Tabulky 1 (data jen z OSM) ----
    "denni_sluzby": {
        "nazev": "Centra denních služeb a denní stacionáře",
        "pravidla": {"A": ("PEDESTRIAN", 600, "Meters"), "B": ("PEDESTRIAN", 600, "Meters"),
                     "C": ("PEDESTRIAN", 600, "Meters"), "D": ("TRANSIT", 30, "Minutes")},
    },
    "knihovna": {   # Tabulka 1: 15 min pěšky (při 4 km/h = 1000 m); VHD/auto varianta se nepočítá
        "nazev": "Knihovny",
        "pravidla": _all("PEDESTRIAN", 1000, "Meters"),
    },
    "klubovna": {
        "nazev": "Klubovny / komunitní centra",
        "pravidla": {"A": ("PEDESTRIAN", 600, "Meters"), "B": ("PEDESTRIAN", 600, "Meters"),
                     "C": ("PEDESTRIAN", 800, "Meters"), "D": ("PEDESTRIAN", 800, "Meters")},
    },
    "posta": {      # vzdušná vzdálenost (buffer), bez sítě
        "nazev": "Pošty / poštovní přepážky",
        "prahy": {"C": 2500},
        "pravidla": {"A": ("AIR", 2000, "Meters"), "B": ("AIR", 2000, "Meters"),
                     "C_nad_2500": ("AIR", 2000, "Meters"), "D": ("AIR", 10000, "Meters")},
    },
    "hasici_dobrovolni": {
        "nazev": "Hasičské zbrojnice (dobrovolní hasiči)",
        "pravidla": _all("PEDESTRIAN", 1000, "Meters"),
    },
    "hriste_predskolni": {
        "nazev": "Hřiště pro předškolní děti",
        "pravidla": _all("PEDESTRIAN", 200, "Meters"),
    },
}

# --- SÍDELNĚ STRUKTURÁLNÍ STANDARDY (přítomnost v obci, ano/ne) ---
# kategorie = kategorie území, kde se standard uplatňuje; min_obyv = obec musí mít víc obyvatel (None = bez omezení)
PRITOMNOST = [
    {"key": "ss", "nazev": "Střední škola (vč. gymnázia)", "kat": "AB", "min_obyv": None, "tridy": ["ss"]},
    {"key": "zus", "nazev": "Základní umělecká škola – A", "kat": "A", "min_obyv": None, "tridy": ["zus"]},
    {"key": "zus_bc", "nazev": "Základní umělecká škola – B, C (obce > 5 000)", "kat": "BC", "min_obyv": 5000, "tridy": ["zus"]},
    {"key": "nizkopr", "nazev": "Nízkoprahové zařízení (obce > 5 000)", "kat": "ABC", "min_obyv": 5000, "tridy": ["nizkoprahove"]},
    {"key": "nocleh", "nazev": "Noclehárna (obce > 30 000)", "kat": "AB", "min_obyv": 30000, "tridy": ["nocleharna"]},
    {"key": "azyl", "nazev": "Azylový dům / krizová pomoc (obce > 30 000)", "kat": "AB", "min_obyv": 30000, "tridy": ["azylovy_dum"]},
    {"key": "pul_cesty", "nazev": "Dům na půl cesty (obce > 50 000)", "kat": "AB", "min_obyv": 50000, "tridy": ["dum_pul_cesty"]},
    {"key": "dom_seniori", "nazev": "Domov pro seniory", "kat": "A", "min_obyv": None, "tridy": ["domov_seniori"]},
    {"key": "dom_zp", "nazev": "Domov pro osoby se zdravotním postižením (obce > 30 000)", "kat": "AB", "min_obyv": 30000, "tridy": ["domov_zp"]},
    {"key": "amb_sk1", "nazev": "Ambulantní péče sk. 1 (obce > 2 000)", "kat": "ABC", "min_obyv": 2000,
     "tridy": ["prakticky_lekar", "pld", "gynekologie", "zubar", "lekar_neurceno"]},
    {"key": "amb_sk2", "nazev": "Ambulantní péče sk. 2 (obce > 5 000)", "kat": "AB", "min_obyv": 5000, "tridy": ["amb_sk2"]},
    {"key": "amb_sk3", "nazev": "Ambulantní péče sk. 3 (obce > 5 000)", "kat": "AB", "min_obyv": 5000, "tridy": ["amb_sk3"]},
    {"key": "amb_sk4", "nazev": "Ambulantní péče sk. 4", "kat": "A", "min_obyv": None, "tridy": ["amb_sk4"]},
    {"key": "amb_sk5", "nazev": "Ambulantní péče sk. 5", "kat": "A", "min_obyv": None, "tridy": ["amb_sk5"]},
    {"key": "sal", "nazev": "Víceúčelový sál (obce > 1 000)", "kat": "ABCD", "min_obyv": 1000, "tridy": ["sal"]},
    {"key": "divadlo", "nazev": "Divadlo (obce > 30 000)", "kat": "AB", "min_obyv": 30000, "tridy": ["divadlo"]},
    {"key": "posta", "nazev": "Pošta (obce > 2 500)", "kat": "ABC", "min_obyv": 2500, "tridy": ["posta"]},
]

def okoli_pro_pravidlo(rule) -> float:
    """Poloměr okolí (m), ve kterém může zařízení při daném pravidle (typ, limit, jednotka) ještě obsloužit řešené území."""
    if not rule:
        return float(MIN_OKOLI_M)
    net_type, val, _unit = rule
    if net_type == "TRANSIT":
        need = float(val) * MHD_OKOLI_KMH * 1000.0 / 60.0
    elif net_type == "AIR":
        need = float(val)
    else:
        need = float(val) + 500.0      # rezerva na přichycení zařízení k síti
    return max(float(MIN_OKOLI_M), need)


def urci_kategorii_uzemi(pocet_obyvatel: int, je_rozvojova_oblast: bool = False, je_mesto: bool = False) -> str:
    """
    Určí kategorii území A, B, C, D podle kapitoly 6 metodiky MMR.
    C: města od 1 000 obyvatel, ostatní obce od 2 000 obyvatel (mimo rozvojové oblasti).
    """
    if pocet_obyvatel >= 10000:
        return "A"
    elif je_rozvojova_oblast:
        return "B"
    elif pocet_obyvatel >= (1000 if je_mesto else 2000):
        return "C"
    else:
        return "D"
