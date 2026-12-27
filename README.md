# Dostupnost veřejné vybavenosti

Nástroj (Python toolbox) pro ArcGIS Pro, který pro zadanou českou obec vyhodnotí, odkud jsou v docházkové nebo dojezdové vzdálenosti školy, lékaři, hřiště, knihovny, pošty a další služby. Limity vycházejí z metodiky *Standardy dostupnosti veřejné infrastruktury* (revize 2020).

**Verze 1.0**

## Co nástroj dělá

1. Stáhne hranici obce, počet obyvatel, cesty, zařízení a podle potřeby i jízdní řády.
2. Podle počtu obyvatel určí kategorii území (A až D) a k ní limity pro 12 druhů služeb.
3. Sestaví síť cest, případně i s veřejnou dopravou, a spočítá dosah každé služby.
4. Sečte dosahy do rastru 10 × 10 m, který ukazuje, kolik služeb je z daného místa dostupných.

## Co je potřeba

- ArcGIS Pro s rozšířeními **Network Analyst** a **Spatial Analyst**
- připojení k internetu

## Instalace

1. Stáhněte ZIP z části **Releases** (nebo tlačítkem **Code > Download ZIP**) a rozbalte ho. Všechny soubory musí zůstat v jedné složce.
2. V ArcGIS Pro otevřete podokno **Catalog**, klikněte pravým tlačítkem na **Toolboxes** a zvolte **Add Toolbox**.
3. Vyberte soubor `DostupnostVerejneVybavenosti.pyt` a spusťte nástroj **Analýza dostupnosti veřejné vybavenosti**.

## Použití

Stačí vyplnit dvě pole:

- **Kódy nebo názvy obcí**, například `Řevnice` nebo `539643`. Pokud existuje víc obcí stejného jména, použijte kód.
- **Výstupní pracovní složka**, kam se uloží stažená data a výsledky.

Volitelně lze zadat vlastní polygon území, kategorii, počet obyvatel, čas odjezdu, vlastní vrstvy zařízení a vlastní limity (`600 m`, `1,5 km`, `30 min`).

Menší obec bez veřejné dopravy trvá řádově minuty. Výpočet s veřejnou dopravou může trvat i desítky minut.

## Výsledky

Každý běh vytvoří novou geodatabázi `Dostupnost_<obec>_<datum>_<čas>.gdb`:

| Vrstva | Obsah |
|---|---|
| `dostupnost_soucet_10m` | rastr s počtem dostupných služeb |
| `dosah_<služba>` | území v dosahu jednotlivé služby |
| `zarizeni_<služba>` | body zařízení použitých ve výpočtu |
| `tabulka_zarizeni` | počty zařízení v obci a splnění standardů |

## Omezení

- Vývojové verze byly v ArcGIS Pro vyzkoušeny na Řevnicích (kategorie C, bez veřejné dopravy) a na Mělníku (kategorie A, s veřejnou dopravou). Více obcí najednou a vlastní polygon zatím vyzkoušené nejsou.
- Kvalita výsledku závisí na zdrojových datech. Hřiště, knihovny, pošty, klubovny a hasičské zbrojnice jsou jen z OpenStreetMap, kde mohou chybět.
- Když neodpoví server rejstříku škol, použijí se školy jen z OpenStreetMap a nástroj na to upozorní ve zprávách. Rejstřík lze stáhnout ručně a soubor `RSSZ-cela-CR.jsonld` vložit do pracovní složky.
- Nástroj nerozlišuje limity pro první stupeň a úplnou základní školu.
- Počet obyvatel v dosahu se počítá jen s vlastní vrstvou budov s atributem `budobyev`.
- Veřejná doprava se počítá pro jeden konkrétní čas odjezdu. O prázdninách a svátcích se výsledek liší.

## Soubory

| Soubor | Účel |
|---|---|
| `DostupnostVerejneVybavenosti.pyt` | nástroj pro ArcGIS Pro |
| `config.py` | limity, kategorie a další nastavení |
| `data_prep.py` | obce, obyvatelé, budovy a jízdní řády |
| `osm_downloader.py`, `osm_classes.py` | stažení a třídění dat z OpenStreetMap |
| `nrpzs.py`, `rejstrik_skol.py`, `rpss.py` | zdravotnická zařízení, školy, sociální služby |
| `network_builder.py`, `network_*.xml` | stavba sítě a její šablony |
| `analysis.py` | výpočet dosahu, rastr a tabulka |
| `test_download.py` | samostatná zkouška stahování dat |

## Zdroje

**Metodika**

MAIER, Karel, Veronika ŠINDLEROVÁ, Jakub VOREL, Václav JETEL a Tomáš PELTAN, 2020. *Standardy dostupnosti veřejné infrastruktury*. Revize březen 2020. Praha: České vysoké učení technické v Praze, Fakulta architektury. Projekt TAČR Beta TB050MMR001.

**Data, která nástroj stahuje**

- Český statistický úřad: [počet obyvatel v obcích (OBY02A)](https://data.csu.gov.cz/opendata/sady/OBY02A/distribuce/csv)
- ČÚZK: [RÚIAN](https://ags.cuzk.gov.cz/arcgis/rest/services/RUIAN/Vyhledavaci_sluzba_nad_daty_RUIAN/MapServer) a [data katastrálních území](https://services.cuzk.gov.cz/shp/ku/epsg-5514)
- © přispěvatelé [OpenStreetMap](https://www.openstreetmap.org/copyright), licence ODbL, přes Overpass API
- ÚZIS ČR: [Národní registr poskytovatelů zdravotních služeb](http://www.nzip.cz/data/1823-nrpzs-mista-poskytovani-zdravotnich-sluzeb-otevrena-data)
- MŠMT: [Rejstřík škol a školských zařízení](https://lkod-ftp.msmt.gov.cz/00022985/88a7c12b-6084-4e47-8b50-46097c6e683f/RSSZ-cela-CR.jsonld)
- MPSV: [Registr poskytovatelů sociálních služeb](https://data.mpsv.cz/od/soubory/rpss/rpss.json)
- Jízdní řády GTFS: [PID (ROPID)](https://pid.cz/o-systemu/opendata/), [Spojenka](https://www.spojenka.cz/jrdata/jizdnirady-gtfs.zip), [IDS JMK](https://kordis-jmk.cz/gtfs/gtfs.zip), [Czech national bus feed JDF](https://owncloud.cesnet.cz/index.php/s/IMvVXZIHOuORDrB/download), [DPMO](https://www.dpmo.cz/doc/dpmo-olomouc-cz.zip), [DPMLJ](https://www.dpmlj.cz/gtfs.zip), [Jízdní řády České republiky (P. Zandl)](https://github.com/tangero/jizdni-rady-czech-republic) a další zdroje z katalogu [Mobility Database](https://mobilitydatabase.org)

## Licence

Licence kódu je v souboru `LICENSE`. Nevztahuje se na stahovaná data, která mají vlastní podmínky (například Spojenka je podle poznámky v kódu jen pro nekomerční užití). Nevztahuje se ani na `network_mhd_template.xml`, který vychází ze šablony v [tutoriálu Esri](https://doc.esri.com/en/arcgis-pro/latest/help/analysis/networks/create-and-use-a-network-dataset-with-public-transit-data.html).

Při tvorbě nástroje pomáhala AI.
