# -*- coding: utf-8 -*-
"""
Test jen STAHOVÁNÍ DAT (bez sítě a analýzy). Spusť v ArcGIS Pro: Python window / Notebook / IDLE z Pro.
Upravit jen cesty a obec nahoře.
"""
import os, sys, arcpy

TOOLBOX_DIR = r"C:\cesta\k\nastroji"              # složka, kde leží DostupnostVerejneVybavenosti.pyt
WORK_DIR    = r"C:\cesta\k\test_stahovani"        # sem se uloží stažená data
OBEC_KOD    = "539643"        # Řevnice
STAHOVAT_GTFS = False         # True = zkusí i GTFS (může trvat)

sys.path.insert(0, TOOLBOX_DIR)
arcpy.AddMessage = print
arcpy.AddWarning = lambda m: print("VAROVÁNÍ:", m)
arcpy.env.overwriteOutput = True

import importlib, config, data_prep, osm_downloader
for m in (config, data_prep, osm_downloader):
    importlib.reload(m)

os.makedirs(WORK_DIR, exist_ok=True)
gdb = os.path.join(WORK_DIR, "test.gdb")
if not arcpy.Exists(gdb):
    arcpy.management.CreateFileGDB(WORK_DIR, "test.gdb")

print("== 1) Obec z RÚIAN ==")
obce = data_prep.resolve_obce_from_ruian([OBEC_KOD], [])

print("== 2) Počet obyvatel z ČSÚ ==")
pop = data_prep.get_csu_current_population(obce)
print("POČET OBYVATEL (ČSÚ):", pop)

print("== 3) Hranice obce ==")
area = os.path.join(gdb, "resene_uzemi")
data_prep.download_cuzk_obec_polygons_by_obce(list(obce.keys()), WORK_DIR, area)
print("polygonů:", arcpy.management.GetCount(area)[0])

print("== 4) Buffer + bbox ==")
buf = os.path.join(gdb, "buffer_4km")
data_prep.create_buffer_zone(area, buf)
bbox = osm_downloader.get_wgs84_bbox(buf)
print("bbox WGS84:", bbox)

print("== 5) OSM cesty a POI ==")
roads = os.path.join(gdb, "osm_cesty")
osm_downloader.download_osm_roads(bbox, roads, WORK_DIR)
print("úseků cest:", arcpy.management.GetCount(roads)[0])
pois = osm_downloader.download_osm_pois(bbox, gdb, WORK_DIR)

if STAHOVAT_GTFS:
    print("== 6) GTFS ==")
    print(data_prep.download_gtfs_feeds_for_bbox(bbox, WORK_DIR))

print("HOTOVO. Výsledky v:", gdb)
