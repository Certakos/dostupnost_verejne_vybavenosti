# -*- coding: utf-8 -*-
"""
Třídění objektů z OSM do vrstev a tříd (symbologie) podle Tabulky 1 metodiky MMR/ČVUT.
Bez závislosti na arcpy – jde testovat samostatně.

classify(tags) -> seznam dvojic (vrstva, třída); jeden objekt může patřit do více tříd.
Třídy vycházejí z funkcí v Tabulce 1 metodiky (kap. 8.1).
"""
import re

# ------------------------------------------------------------------ Školství
_B0, _B1 = r"(^|[\s,(/-])", r"([\s,.)/-]|$)"
_SS_ABBR_RE = re.compile(_B0 + r"(SOU|SOŠ|SPŠ|SPŠE|SŠ|VOŠ)" + _B1)
_SS_WORD_RE = re.compile(_B0 + r"(gymn[aá]zium|st[rř]edn[ií]\s|lyceum|konzervato[rř]|obchodn[ií]\s+akademie|vy[sš][sš][ií]\s+odborn[aá])", re.I)
_ZS_NAME_RE = re.compile(_B0 + r"(zš|z[aá]kladn[ií]\s+[sš]kola)" + _B1, re.I)
_ZUS_NAME_RE = re.compile(r"um[eě]leck[aá]\s+[sš]kola|\bZUŠ\b", re.I)


def classify_school(tags: dict) -> list:
    """
    ms | zs_1 (jen I. stupeň) | zs_uplna | zs_neurceno (ZŠ podle názvu, stupeň chybí) | ss | zus.
    Škola může mít víc tříd (např. 'Základní škola a gymnázium' -> ss + zs_uplna).
    """
    am = tags.get("amenity", "")
    name = tags.get("name", "") or ""
    isced = set(re.findall(r"\d", tags.get("isced:level", "") or ""))
    grades = (tags.get("grades", "") or "").strip()
    out = []
    if am == "kindergarten":
        return ["ms"]
    if am == "music_school" or (am == "school" and _ZUS_NAME_RE.search(name)):
        return ["zus"]
    if am == "college":
        return ["ss"]
    if am != "school":
        return out
    sc = (tags.get("school", "") or "") + ";" + (tags.get("school:CZ", "") or "")
    if ("3" in isced) or _SS_ABBR_RE.search(name) or _SS_WORD_RE.search(name) or re.search("secondary|high|vocational", sc, re.I):
        out.append("ss")
    if re.match(r"^1-[45]$", grades) or isced == {"1"}:
        out.append("zs_1")
    elif re.match(r"^1-(8|9)$", grades) or {"1", "2"} <= isced or ("2" in isced and "3" not in isced):
        out.append("zs_uplna")
    elif _ZS_NAME_RE.search(name):
        out.append("zs_neurceno")
    return out


# ------------------------------------------------------------------ Sociální služby
def classify_social(tags: dict) -> list:
    am = tags.get("amenity", "")
    name = tags.get("name", "") or ""
    sf = tags.get("social_facility", "") or ""
    sf_for = tags.get("social_facility:for", "") or ""
    if am == "nursing_home":
        return ["domov_seniori"]
    if am != "social_facility":
        return []
    if re.search(r"na\s+p[uů]l\s+cesty", name, re.I):
        return ["dum_pul_cesty"]
    if sf == "shelter":
        return ["nocleharna"] if "homeless" in sf_for else ["azylovy_dum"]
    if sf in ("nursing_home", "assisted_living"):
        return ["domov_seniori"]
    if sf == "group_home":
        return ["domov_zp"]
    if sf == "outreach":
        return ["nizkoprahove"]
    if sf in ("day_care", "day_centre", "centre") or re.search(r"stacion[aá][rř]|denn[ií]\s+centrum", name, re.I):
        return ["denni_sluzby"]
    return ["socialni_jine"]


# ------------------------------------------------------------------ Zdravotnictví (záloha, hlavní zdroj má být NRPZS)
# healthcare:speciality -> skupina ambulantní péče (NV 307/2012 Sb., Tabulka 1 pozn. **). NÁVRH, hodnoty ověřit v taginfo.
_SK2 = {"diabetology", "surgery", "urology", "ophthalmology", "otolaryngology", "orthopaedics", "orthopedics", "radiology",
        "physiatry", "rehabilitation", "physiotherapy", "internal", "internal_medicine"}
_SK3 = {"gastroenterology", "cardiology", "pulmonology", "haematology", "hematology", "rheumatology", "haemodialysis",
        "psychiatry", "psychology", "speech_therapy", "logopaedics", "dermatology", "dermatovenereology"}
_SK4 = {"allergology", "immunology", "angiology", "endocrinology", "nephrology", "oncology", "paediatric_surgery",
        "child_psychiatry", "paediatric_neurology", "orthodontics", "computed_tomography"}
_SK5 = {"paediatric_gynaecology", "phoniatrics", "audiology", "radiation_oncology", "magnetic_resonance", "nuclear_medicine",
        "cardiac_surgery", "neurosurgery", "vascular_surgery", "infectious_diseases", "genetics", "plastic_surgery",
        "geriatrics", "sexology"}


def classify_health(tags: dict) -> list:
    """
    Třídy: lekarna | zubar | prakticky_lekar | pld (praktik pro děti a dorost) | gynekologie  (všechny = amb_sk1),
           amb_sk2 … amb_sk5 (odborné ordinace), lekar_neurceno (ordinace bez oboru, počítá se jako sk. 1), nemocnice.
    """
    am = tags.get("amenity", "")
    hc = tags.get("healthcare", "")
    spec = {x.strip().lower() for x in re.split(r"[;,]", tags.get("healthcare:speciality", "") or "") if x.strip()}
    out = []
    if am == "pharmacy" or hc == "pharmacy":
        return ["lekarna"]
    if am == "dentist" or hc == "dentist":
        return ["amb_sk4"] if "orthodontics" in spec else ["zubar"]
    if am == "hospital" or hc == "hospital":
        return ["nemocnice"]
    if am in ("doctors", "clinic") or hc in ("doctor", "clinic", "centre"):
        if "general" in spec:
            out.append("prakticky_lekar")
        if "paediatrics" in spec or "pediatrics" in spec:
            out.append("pld")
        if spec & {"gynaecology", "gynecology", "obstetrics"}:
            out.append("gynekologie")
        for lvl, group in (("amb_sk5", _SK5), ("amb_sk4", _SK4), ("amb_sk3", _SK3), ("amb_sk2", _SK2)):
            if spec & group:
                out.append(lvl)
        if not out:
            out.append("lekar_neurceno")
    return out


# ------------------------------------------------------------------ Kultura, správa, ochrana, hřiště
_SAL_NAME_RE = re.compile(r"kulturn[ií]\s+d[uů]m|spole[cč]ensk[yý]\s+(d[uů]m|s[aá]l)|sokolovna", re.I)


def classify_culture(tags: dict) -> list:
    am = tags.get("amenity", "")
    name = tags.get("name", "") or ""
    out = []
    if am == "library":
        out.append("knihovna")
    if am == "theatre":
        out.append("divadlo")
    if am in ("community_centre", "social_centre", "youth_centre"):
        out.append("klubovna")
    if am in ("community_centre", "events_venue") or (_SAL_NAME_RE.search(name) and am != "library"):
        out.append("sal")
    return out


def classify_admin(tags: dict) -> list:
    return ["posta"] if tags.get("amenity") == "post_office" else []


def classify_protection(tags: dict) -> list:
    if tags.get("amenity") != "fire_station":
        return []
    txt = " ".join([tags.get("name", "") or "", tags.get("operator", "") or ""])
    if re.search(r"SDH|dobrovoln", txt, re.I):
        return ["hasici_dobrovolni"]
    if re.search(r"HZS|Hasi[cč]sk[yý]\s+z[aá]chrann[yý]|po[zž][aá]rn[ií]\s+stanice", txt, re.I):
        return ["hasici_stanice"]
    return ["hasici_neurceno"]


def _age(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def classify_playground(tags: dict) -> list:
    """Hřiště pro děti dle věku, je-li uveden (min_age/max_age); jinak slouží oběma věkovým skupinám dětí."""
    le = tags.get("leisure", "")
    if le == "playground":
        mn, mx = _age(tags.get("min_age")), _age(tags.get("max_age"))
        if mx is not None and mx <= 6:
            return ["hriste_predskolni"]
        if mn is not None and mn >= 6:
            return ["hriste_mladsi"]
        return ["hriste_predskolni", "hriste_mladsi"]
    if le in ("pitch", "sports_centre", "stadium", "fitness_station"):
        return ["hriste_mladez"]
    return []


# ------------------------------------------------------------------ Souhrn
CLASSIFIERS = [
    ("Školství", classify_school),
    ("Sociální služby", classify_social),
    ("Zdravotnictví", classify_health),
    ("Kultura", classify_culture),
    ("Veřejná správa", classify_admin),
    ("Ochrana obyvatelstva", classify_protection),
    ("Hřiště", classify_playground),
]


def classify(tags: dict) -> list:
    """Všechny dvojice (vrstva, třída) pro objekt; prázdný seznam = objekt nepatří do žádné vrstvy."""
    out = []
    for layer, fn in CLASSIFIERS:
        out += [(layer, c) for c in fn(tags)]
    return out


# Které třídy patří do které služby v nástroji (klíč = klíč v config.STANDARDS)
SERVICE_CLASSES = {
    "zdravotnictvi": (classify_health, {"prakticky_lekar", "pld", "gynekologie", "zubar", "lekar_neurceno", "lekarna"}),
    "ms": (classify_school, {"ms"}),
    "zs": (classify_school, {"zs_1", "zs_uplna", "zs_neurceno"}),
    "ss": (classify_school, {"ss"}),
    "detske_parky": (classify_playground, {"hriste_mladsi"}),
    "sportovni_hriste": (classify_playground, {"hriste_mladez"}),
    "hriste_predskolni": (classify_playground, {"hriste_predskolni"}),
    "denni_sluzby": (classify_social, {"denni_sluzby"}),
    "knihovna": (classify_culture, {"knihovna"}),
    "klubovna": (classify_culture, {"klubovna"}),
    "posta": (classify_admin, {"posta"}),
    "hasici_dobrovolni": (classify_protection, {"hasici_dobrovolni", "hasici_neurceno"}),
}


def service_classes(key: str, tags: dict) -> list:
    fn, allowed = SERVICE_CLASSES[key]
    out = [c for c in fn(tags) if c in allowed]
    return out
