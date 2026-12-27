# -*- coding: utf-8 -*-
import os
import re
import xml.etree.ElementTree as ET
import arcpy

arcpy.CheckOutExtension("Network")

def _get_nd_name_from_template(template_xml: str) -> str:
    """Přečte přesný název Network Datasetu (<Name>) z XML šablony (např. TransitNetwork_ND)."""
    try:
        tree = ET.parse(template_xml)
        root = tree.getroot()
        name_el = root.find("Name")
        if name_el is not None and name_el.text:
            return name_el.text.strip()
    except Exception:
        pass
    return "TransitNetwork_ND"

def setup_network_gdb(gdb_path: str, roads_fc: str, sr_5514) -> tuple:
    """Vytvoří GDB, Feature Dataset 'TransitNetwork' v EPSG:5514 a nakopíruje cestní síť jako 'Streets'."""
    gdb_dir, gdb_name = os.path.split(gdb_path)
    if arcpy.Exists(gdb_path):
        arcpy.management.Delete(gdb_path)
    arcpy.management.CreateFileGDB(gdb_dir, gdb_name)

    fd_path = os.path.join(gdb_path, "TransitNetwork")
    arcpy.management.CreateFeatureDataset(gdb_path, "TransitNetwork", sr_5514)

    streets_in_fd = os.path.join(fd_path, "Streets")
    arcpy.management.CopyFeatures(roads_fc, streets_in_fd)
    return fd_path, streets_in_fd

def _dummy_lonlat(roads_fc: str, sr_5514) -> tuple:
    """Bod 5 km jižně od cestní sítě (WGS84) – tam, kde nejsou žádné ulice, aby se fiktivní zastávky k síti nepřipojily."""
    ext = arcpy.Describe(roads_fc).extent
    sr_wgs = arcpy.SpatialReference(4326)
    pt = arcpy.PointGeometry(arcpy.Point((ext.XMin + ext.XMax) / 2.0, ext.YMin - 5000.0), sr_5514)
    try:
        tr = arcpy.ListTransformations(sr_5514, sr_wgs, ext)
        pt = pt.projectAs(sr_wgs, tr[0]) if tr else pt.projectAs(sr_wgs)
    except Exception:
        pt = pt.projectAs(sr_wgs)
    return pt.firstPoint.Y, pt.firstPoint.X

def _create_dummy_gtfs(folder: str, lat: float, lon: float) -> str:
    """
    Vytvoří minimální fiktivní GTFS (1 linka, 2 zastávky). Slouží jen k tomu, aby nástroj
    GTFS To Public Transit Data Model vytvořil schéma tranzitního datového modelu, které šablona sítě vyžaduje.
    Zastávky leží mimo cestní síť, takže pěší analýzu neovlivní.
    """
    os.makedirs(folder, exist_ok=True)
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nDUMMY,Dummy,http://example.com,Europe/Prague\n",
        "stops.txt": f"stop_id,stop_name,stop_lat,stop_lon\nD1,Dummy 1,{lat:.6f},{lon:.6f}\nD2,Dummy 2,{lat:.6f},{lon + 0.002:.6f}\n",
        "routes.txt": "route_id,agency_id,route_short_name,route_long_name,route_type\nR1,DUMMY,D,Dummy,3\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,S1,T1\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nT1,07:00:00,07:00:00,D1,1\nT1,07:10:00,07:10:00,D2,2\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nS1,1,1,1,1,1,1,1,20200101,20991231\n",
    }
    for name, text in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    return folder

def _read_template_layout(template_xml: str) -> dict:
    """Z exportované šablony přečte název Feature Datasetu, sítě a zdrojů hran (např. FD=skoly_fd, ND=skoly, hrany 'cesty')."""
    root = ET.parse(template_xml).getroot()
    cat = (root.findtext("CatalogPath") or "")
    m = re.search(r"/FD=([^/]+)", cat)
    n = re.search(r"/ND=([^/]+)", cat)
    edges = [e.findtext("Name") for e in root.iter("EdgeFeatureSource") if e.findtext("Name")]
    junctions = [e.findtext("Name") for e in root.iter("JunctionFeatureSource") if e.findtext("Name")]
    return {
        "fd": m.group(1) if m else "PedestrianNetwork",
        "nd": (n.group(1) if n else (root.findtext("Name") or "PedestrianND")),
        "edges": edges,
        "junctions": junctions,
    }


def build_pedestrian_network_from_manual_template(gdb_path: str, roads_fc: str, template_xml: str, sr_5514) -> str:
    """
    Pěší síť přesně podle ručně vytvořené sítě (šablona = export z ní):
    jediný zdroj hran (cesty), náklad času Length = !Shape_Length!/83.33 (min), vzdálenost = !Shape_Length! (m),
    režim chůze s impedancí ve vzdálenosti, bez tranzitních zdrojů a bez omezení.
    """
    lay = _read_template_layout(template_xml)
    if len(lay["edges"]) != 1:
        raise RuntimeError(f"Šablona pěší sítě má mít jediný zdroj hran, nalezeno: {lay['edges']}")
    edge_name = lay["edges"][0]

    gdb_dir, gdb_name = os.path.split(gdb_path)
    if arcpy.Exists(gdb_path):
        arcpy.management.Delete(gdb_path)
    arcpy.management.CreateFileGDB(gdb_dir, gdb_name)
    arcpy.management.CreateFeatureDataset(gdb_path, lay["fd"], sr_5514)
    fd_path = os.path.join(gdb_path, lay["fd"])
    arcpy.management.CopyFeatures(roads_fc, os.path.join(fd_path, edge_name))

    arcpy.AddMessage(f"Vytvářím pěší Network Dataset '{lay['nd']}' ze šablony ručně vytvořené sítě (hrany: {edge_name})...")
    arcpy.na.CreateNetworkDatasetFromTemplate(template_xml, fd_path)
    nd_path = os.path.join(fd_path, lay["nd"])
    arcpy.na.BuildNetwork(nd_path)
    arcpy.AddMessage("Pěší Network Dataset sestaven.")
    return nd_path


def build_pedestrian_network(gdb_path: str, roads_fc: str, template_xml: str, sr_5514, manual_template_xml: str = None) -> str:
    """
    Pěší síť. Má-li se k dispozici šablona exportovaná z ručně vytvořené sítě (manual_template_xml), použije se ta.
    Jinak záložně šablona MHD s fiktivním GTFS (původní postup).
    """
    if manual_template_xml and os.path.exists(manual_template_xml):
        return build_pedestrian_network_from_manual_template(gdb_path, roads_fc, manual_template_xml, sr_5514)
    arcpy.AddWarning("Chybí šablona ručně vytvořené pěší sítě (network_pesi_template.xml) – použiji složitější šablonu MHD.")
    return _build_pedestrian_network_via_transit_template(gdb_path, roads_fc, template_xml, sr_5514)


def _build_pedestrian_network_via_transit_template(gdb_path: str, roads_fc: str, template_xml: str, sr_5514) -> str:
    """
    Vytvoří a sestaví Network Dataset pro pěší vzdálenost (atribut 'Length' v metrech)
    z vestavěné šablony network_mhd_template.xml.
    """
    fd_path, streets_in_fd = setup_network_gdb(gdb_path, roads_fc, sr_5514)
    nd_name = _get_nd_name_from_template(template_xml)
    nd_path = os.path.join(fd_path, nd_name)

    arcpy.AddMessage(f"Vytvářím pěší Network Dataset ({nd_name}) pro výpočet vzdáleností (Length)...")
    # Šablona sítě vyžaduje tranzitní zdroje (Stops, LineVariantElements, StopConnectors, StopsOnStreets).
    # Samostatný nástroj na prázdné tabulky v ArcGIS Pro není -> vytvoříme je z minimálního fiktivního GTFS
    # se zastávkami mimo cestní síť (nepřipojí se k ní).
    lat, lon = _dummy_lonlat(roads_fc, sr_5514)
    dummy_dir = _create_dummy_gtfs(os.path.join(os.path.dirname(gdb_path), "dummy_gtfs"), lat, lon)
    arcpy.transit.GTFSToPublicTransitDataModel(
        in_gtfs_folders=[dummy_dir],
        target_feature_dataset=fd_path,
        interpolate="NO_INTERPOLATE",
        append="NO_APPEND"
    )
    arcpy.transit.ConnectPublicTransitDataModelToStreets(
        target_feature_dataset=fd_path,
        in_streets_features=streets_in_fd,
        search_distance="100 Meters"
    )
    arcpy.na.CreateNetworkDatasetFromTemplate(template_xml, fd_path)
    arcpy.na.BuildNetwork(nd_path)
    arcpy.AddMessage(f"Pěší Network Dataset ({nd_name}) úspěšně sestaven.")
    return nd_path

def build_transit_network(gdb_path: str, roads_fc: str, gtfs_folders: list, template_xml: str, sr_5514) -> str:
    """
    Vytvoří a sestaví multimodální Network Dataset (Pěší + GTFS VHD) z vestavěné šablony
    pro výpočet dojezdového času (atribut 'PublicTransitTime' v minutách).
    """
    fd_path, streets_in_fd = setup_network_gdb(gdb_path, roads_fc, sr_5514)
    nd_name = _get_nd_name_from_template(template_xml)
    nd_path = os.path.join(fd_path, nd_name)

    if isinstance(gtfs_folders, str):
        gtfs_folders = [gtfs_folders]

    arcpy.AddMessage(f"Importuji GTFS data ({len(gtfs_folders)} zdrojů) do Public Transit Data Modelu...")
    try:
        arcpy.transit.GTFSToPublicTransitDataModel(
            in_gtfs_folders=gtfs_folders,
            target_feature_dataset=fd_path,
            interpolate="NO_INTERPOLATE",
            append="NO_APPEND"
        )
    except Exception:
        # Import jedné chybné složky shodí celou dávku -> zkusíme každou zvlášť a vypíšeme skutečný důvod
        arcpy.AddWarning("Import GTFS selhal. Zprávy nástroje:\n" + arcpy.GetMessages())
        ok_folders = []
        for k, folder in enumerate(gtfs_folders):
            try:
                arcpy.transit.GTFSToPublicTransitDataModel(
                    in_gtfs_folders=[folder], target_feature_dataset=fd_path,
                    interpolate="NO_INTERPOLATE", append="APPEND" if ok_folders else "NO_APPEND")
                ok_folders.append(folder)
            except Exception:
                arcpy.AddWarning(f"GTFS složka {folder} nešla importovat: {arcpy.GetMessages(2)}")
        if not ok_folders:
            raise
        arcpy.AddWarning(f"Použito {len(ok_folders)} z {len(gtfs_folders)} GTFS zdrojů.")

    arcpy.AddMessage("Propojuji zastávky VHD s pěší cestní sítí...")
    arcpy.transit.ConnectPublicTransitDataModelToStreets(
        target_feature_dataset=fd_path,
        in_streets_features=streets_in_fd,
        search_distance="100 Meters"
    )

    arcpy.AddMessage(f"Vytvářím a sestavuji multimodální Network Dataset ({nd_name}) pro výpočet času...")
    arcpy.na.CreateNetworkDatasetFromTemplate(template_xml, fd_path)
    arcpy.na.BuildNetwork(nd_path)
    arcpy.AddMessage(f"Multimodální Network Dataset ({nd_name}) úspěšně sestaven.")
    return nd_path
