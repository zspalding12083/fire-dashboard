"""Fetch data from the public sources: NERIS (ArcGIS FeatureServer) and the NYS DHSES directory.

Standard library only. ArcGIS caps pages (1,000 rows on the incident layer), so queries page with
resultOffset + orderByFields; state rollups use server-side outStatistics.
"""
import csv
from concurrent.futures import ThreadPoolExecutor
import io
import json
import time
import urllib.parse
import urllib.request

NERIS_DEPTS = ("https://services5.arcgis.com/lPbcyJOcoLyZmvo6/arcgis/rest/services/"
               "NERIS%20Public%20Fire%20Departments/FeatureServer")
NERIS_INCIDENTS = ("https://lPbcyJOcoLyZmvo6.svcs5.arcgis.com/lPbcyJOcoLyZmvo6/arcgis/rest/services/"
                   "NERIS%20Public%20Incident%20Basics/FeatureServer/0")
# data.ny.gov retired /api/views/<id>/rows.csv (410 Gone, Dec 2026); the v3 export has the same columns
NYS_DIRECTORY = "https://data.ny.gov/api/v3/views/qfsu-zcpv/export.csv"

UA = "firedash/0.1 (+home dashboard)"
PAGE = 1000   # the services cap pages at maxRecordCount (1,000 on the incident layer)


def _get(url, timeout=180, tries=4):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(5 * (attempt + 1))


def _query(layer_url, params, tries=4):
    """ArcGIS reports some transient failures as an error body on HTTP 200 (seen: 400 'Invalid URL'
    on a query that works on retry), so error bodies are retried like network errors."""
    p = {"f": "json", **params}
    url = layer_url + "/query?" + urllib.parse.urlencode(p)
    for attempt in range(tries):
        j = json.loads(_get(url))
        if "error" not in j:
            return j
        if attempt < tries - 1:
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"ArcGIS error from {layer_url} after {tries} tries: {j['error']}")


def query_all(layer_url, where, out_fields="*", order_by="OBJECTID", points=False):
    """Every row matching `where`, as a list of attribute dicts. With points=True each row also gets
    `_lon` and `_lat` (WGS84) from its point geometry."""
    rows, off = [], 0
    while True:
        params = {"where": where, "outFields": out_fields, "returnGeometry": "true" if points else "false",
                  "orderByFields": order_by, "resultOffset": off, "resultRecordCount": PAGE}
        if points:
            params["outSR"] = 4326
        j = _query(layer_url, params)
        feats = []
        for f in j.get("features", []):
            a = f["attributes"]
            if points:
                g = f.get("geometry") or {}
                x, y = g.get("x"), g.get("y")
                if x is None or y is None or (abs(x) < 1e-6 and abs(y) < 1e-6):   # 0,0 = never geocoded
                    x = y = None
                a["_lon"], a["_lat"] = x, y
            feats.append(a)
        rows += feats
        off += len(feats)
        if not feats or (not j.get("exceededTransferLimit") and len(feats) < PAGE):
            return rows


def count_by(layer_url, where, group_fields, count_field="OBJECTID"):
    """Server-side count grouped by fields: list of attribute dicts with key 'n'."""
    j = _query(layer_url, {
        "where": where,
        "outStatistics": json.dumps([{"statisticType": "count", "onStatisticField": count_field,
                                      "outStatisticFieldName": "n"}]),
        "groupByFieldsForStatistics": ",".join(group_fields),
    })
    return [f["attributes"] for f in j.get("features", [])]


def departments(prefix):
    return query_all(NERIS_DEPTS + "/0", f"neris_id LIKE '{prefix}%'", points=True)


def stations(prefix):
    return query_all(NERIS_DEPTS + "/1", f"department_neris_id LIKE '{prefix}%'", points=True)


# Census TIGERweb county subdivisions (towns, cities, townships...), current vintage
COUSUB = ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/"
          "Places_CouSub_ConCity_SubMCD/MapServer/1")
HYDRO = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Hydro/MapServer/1"


def municipalities(state_fips):
    """A state's county subdivisions: list of (attributes, rings), boundaries simplified to about 50 m."""
    out, off = [], 0
    while True:
        j = _query(COUSUB, {"where": f"STATE='{state_fips}'", "outFields": "GEOID,NAME,COUNTY",
                            "returnGeometry": "true", "outSR": 4326, "maxAllowableOffset": 0.0005,
                            "geometryPrecision": 5, "orderByFields": "GEOID", "resultOffset": off,
                            "resultRecordCount": 2000})
        feats = j.get("features", [])
        out += [(f["attributes"], (f.get("geometry") or {}).get("rings", [])) for f in feats]
        off += len(feats)
        if not feats or not j.get("exceededTransferLimit"):
            return out


def _polygons(layer_url, params, page=2000):
    """Every polygon matching `params`: list of (attributes, rings) in WGS84."""
    out, off = [], 0
    while True:
        j = _query(layer_url, {**params, "returnGeometry": "true", "outSR": 4326, "geometryPrecision": 5,
                               "orderByFields": "OBJECTID", "resultOffset": off, "resultRecordCount": page})
        feats = j.get("features", [])
        out += [(f["attributes"], (f.get("geometry") or {}).get("rings", [])) for f in feats]
        off += len(feats)
        if not feats or not j.get("exceededTransferLimit"):
            return out


COUNTY_SHAPES = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/State_County/MapServer/1"


def counties(state_fips):
    """A state's county outlines, water included (so a river county line runs down the middle):
    list of (GEOID, rings), simplified to about 10 m."""
    return [(a["GEOID"], r) for a, r in _polygons(COUNTY_SHAPES, {
        "where": f"STATE='{state_fips}'", "outFields": "GEOID", "maxAllowableOffset": 0.0001}, page=200) if r]


# National Weather Service public forecast zones, and the Iowa Environmental Mesonet's archive of warnings
WEATHER_ZONES = ("https://mapservices.weather.noaa.gov/static/rest/services/nws_reference_maps/"
                 "nws_reference_map/MapServer/8")
WEATHER_EVENTS = "https://mesonet.agron.iastate.edu/json/vtec_events_byugc.py"


def weather_zones(state):
    """A state's public forecast zones: list of (UGC such as NYZ064, rings), simplified to about 100 m."""
    out, off = [], 0
    while True:
        j = _query(WEATHER_ZONES, {"where": f"state='{state}'", "outFields": "state_zone", "returnGeometry": "true",
                                   "outSR": 4326, "maxAllowableOffset": 0.001, "geometryPrecision": 5,
                                   "orderByFields": "objectid", "resultOffset": off, "resultRecordCount": 200})
        feats = j.get("features", [])
        out += [(f"{state}Z{f['attributes']['state_zone'][2:]}", (f.get("geometry") or {}).get("rings", [])) for f in feats]
        off += len(feats)
        if not feats or not j.get("exceededTransferLimit"):
            break
    if not out:
        raise RuntimeError(f"no forecast zones for {state}")
    return out


def weather_events(ugc, start, end):
    """Every watch, warning and advisory issued for a county or zone from start up to end (dates)."""
    q = urllib.parse.urlencode({"ugc": ugc, "sdate": start.isoformat(), "edate": end.isoformat()})
    return json.loads(_get(f"{WEATHER_EVENTS}?{q}", timeout=90, tries=3))["events"]


def jurisdictions(prefix):
    """Departments' own jurisdiction boundaries from NERIS: list of (neris_id, rings), simplified to about 20 m."""
    return [(a["neris_id"], r) for a, r in _polygons(NERIS_DEPTS + "/2", {
        "where": f"neris_id LIKE '{prefix}%'", "outFields": "neris_id", "maxAllowableOffset": 0.0002}) if r]


def water(bbox, min_m2=20000):
    """Census water areas (rivers, lakes, ponds) of at least `min_m2` within bbox (west, south, east, north)."""
    return [r for _, r in _polygons(HYDRO, {
        "where": f"AREAWATER >= {int(min_m2)}", "outFields": "OBJECTID", "maxAllowableOffset": 0.0002,
        "geometry": ",".join(str(v) for v in bbox), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects"}, page=1000) if r]


ROADS = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer"
# (layer, road classes kept, class number on the map): 1 interstates and expressways, 2 US, state and
# county routes and main streets, 3 local streets, ramps and service drives. Private drives, parking
# lots, trails and 4WD tracks are left out.
ROAD_LAYERS = ((2, ("S1100",), 1), (6, ("S1200",), 2), (8, ("S1400", "S1630", "S1640"), 3))


def roads(bbox):
    """Road centre lines crossing bbox (west, south, east, north) from Census TIGER:
    list of [oid, class, name, [[lon, lat], ...]], one per line part, simplified to about 3 m."""
    out = []
    for layer, codes, cls in ROAD_LAYERS:
        off = 0
        while True:
            j = _query(f"{ROADS}/{layer}", {
                "where": "MTFCC IN (" + ",".join(f"'{c}'" for c in codes) + ")", "outFields": "OID,NAME",
                "geometry": ",".join(str(v) for v in bbox), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
                "spatialRel": "esriSpatialRelIntersects", "returnGeometry": "true", "outSR": 4326,
                "maxAllowableOffset": 0.00003, "geometryPrecision": 5, "orderByFields": "OID",
                "resultOffset": off, "resultRecordCount": 5000})
            feats = j.get("features", [])
            for f in feats:
                a = f["attributes"]
                for path in (f.get("geometry") or {}).get("paths", []):
                    if len(path) >= 2:
                        out.append([a["OID"], cls, a.get("NAME"), path])
            off += len(feats)
            if not feats or not j.get("exceededTransferLimit"):
                break
    return out


def rails(bbox):
    """Railroad lines crossing bbox from Census TIGER: list of [oid, name, [[lon, lat], ...]]."""
    out, off = [], 0
    while True:
        j = _query(f"{ROADS}/9", {
            "where": "1=1", "outFields": "OID,NAME", "geometry": ",".join(str(v) for v in bbox),
            "geometryType": "esriGeometryEnvelope", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
            "returnGeometry": "true", "outSR": 4326, "maxAllowableOffset": 0.00003, "geometryPrecision": 5,
            "orderByFields": "OID", "resultOffset": off, "resultRecordCount": 2000})
        feats = j.get("features", [])
        for f in feats:
            for path in (f.get("geometry") or {}).get("paths", []):
                if len(path) >= 2:
                    out.append([f["attributes"]["OID"], f["attributes"].get("NAME"), path])
        off += len(feats)
        if not feats or not j.get("exceededTransferLimit"):
            return out


def map_tile(bbox):
    """Everything the district map fetches for one tile: roads, railroads, and water areas of at least
    2 hectares in full detail (about 3 m), as {"v": 2, "roads": ..., "rails": ..., "water": [[id, rings]]}."""
    water = _polygons(HYDRO, {
        "where": "AREAWATER >= 20000", "outFields": "OBJECTID", "maxAllowableOffset": 0.00003,
        "geometry": ",".join(str(v) for v in bbox), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects"}, page=1000)
    return {"v": 2, "roads": roads(bbox), "rails": rails(bbox),
            "water": [[a["OBJECTID"], r] for a, r in water if r]}


GNIS_PLACES = "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer/3"


def places(state):
    """Named populated places (hamlets, villages, neighborhoods) from the USGS Geographic Names
    Information System: list of dicts with gaz_id, name, county, lon, lat."""
    out = []
    for a, g in _points(GNIS_PLACES, {"where": f"state_alpha='{state}'", "outFields": "gaz_id,gaz_name,county_name"}):
        if g:
            out.append({"gaz_id": a["gaz_id"], "name": a["gaz_name"], "county": a.get("county_name"),
                        "lon": g[0], "lat": g[1]})
    return out


BLOCKS = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Tracts_Blocks/MapServer/2"
# earlier censuses' blocks and counties, with their counts (TIGERweb keeps these vintages)
_TW = "https://tigerweb.geo.census.gov/arcgis/rest/services/Census2020/tigerWMS_Census"
BLOCKS_BY_YEAR = {2020: BLOCKS, 2010: _TW + "2010/MapServer/14", 2000: _TW + "2000/MapServer/12"}
COUNTIES_BY_YEAR = {2010: _TW + "2010/MapServer/90", 2000: _TW + "2000/MapServer/74"}
# New York's own series: the census counts for the state and each county, 1970 on
NY_POPULATION = "https://data.ny.gov/resource/krt9-ym2k.json"
CENSUS_YEARS = (1980, 1990, 2000, 2010, 2020)


def blocks(state_fips, page=20000, year=2020, counties=()):
    """A state's populated Census blocks (2020, 2010 or 2000): list of (lon, lat, population, housing
    units), at each block's internal point. The 2010 and 2000 layers ignore the sort order, so they
    are read a county at a time (`counties`: 3-digit codes), each in one request."""
    layer = BLOCKS_BY_YEAR[year]
    if year != 2020:
        def county(c):
            j = _query(layer, {"where": f"STATE='{state_fips}' AND COUNTY='{c}' AND POP100>0",
                               "outFields": "POP100,HU100,INTPTLON,INTPTLAT", "returnGeometry": "false",
                               "resultRecordCount": 100000})
            if j.get("exceededTransferLimit"):
                raise RuntimeError(f"{year} blocks of county {state_fips}{c} don't fit in one request")
            return [(float(a["INTPTLON"]), float(a["INTPTLAT"]), int(a["POP100"] or 0), int(a["HU100"] or 0))
                    for a in (f["attributes"] for f in j.get("features", []))]
        with ThreadPoolExecutor(4) as ex:   # a few counties at a time; each one is a slow query
            return [b for part in ex.map(county, counties) for b in part]
    out, last = [], 0
    while True:   # paged by OBJECTID, which is faster than offsets on a layer this size
        j = _query(layer, {"where": f"STATE='{state_fips}' AND POP100>0 AND OBJECTID>{last}",
                            "outFields": "OBJECTID,POP100,HU100,INTPTLON,INTPTLAT", "returnGeometry": "false",
                            "orderByFields": "OBJECTID", "resultRecordCount": page})
        feats = j.get("features", [])
        for f in feats:
            a = f["attributes"]
            out.append((float(a["INTPTLON"]), float(a["INTPTLAT"]), int(a["POP100"] or 0), int(a["HU100"] or 0)))
        if not feats:
            return out
        last = feats[-1]["attributes"]["OBJECTID"]


GEONAMES_ZIP = "https://download.geonames.org/export/zip/US.zip"
ZCTA = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/PUMA_TAD_TAZ_UGA_ZCTA/MapServer/1"


def zip_names(state):
    """A state's ZIP codes with their post office (place) name, from GeoNames (CC BY 4.0):
    list of dicts with zip, name, county, lat, lon."""
    import io, zipfile
    z = zipfile.ZipFile(io.BytesIO(_get(GEONAMES_ZIP)))
    out = []
    for line in z.read("US.txt").decode("utf-8").splitlines():
        f = line.split("\t")
        if len(f) > 10 and f[4] == state and f[9] and f[10]:
            out.append({"zip": f[1], "name": f[2], "county": f[5], "lat": float(f[9]), "lon": float(f[10])})
    return out


def zip_areas(zips):
    """Census ZIP Code Tabulation Area boundaries: list of (zip, rings), simplified to about 20 m."""
    out, zips = [], sorted(set(zips))
    for i in range(0, len(zips), 100):
        q = ",".join(f"'{z}'" for z in zips[i:i + 100] if z.isdigit())
        out += [(a["ZCTA5"], r) for a, r in _polygons(ZCTA, {"where": f"ZCTA5 IN ({q})", "outFields": "ZCTA5",
                                                             "maxAllowableOffset": 0.0002}) if r]
    return out


def _points(layer_url, params, page=2000):
    """(attributes, first point) for every feature; point or multipoint geometry, WGS84."""
    out, off = [], 0
    while True:
        j = _query(layer_url, {**params, "returnGeometry": "true", "outSR": 4326, "orderByFields": "OBJECTID",
                               "resultOffset": off, "resultRecordCount": page})
        feats = j.get("features", [])
        for f in feats:
            g = f.get("geometry") or {}
            pt = (g["x"], g["y"]) if "x" in g else (tuple(g["points"][0]) if g.get("points") else None)
            out.append((f["attributes"], pt))
        off += len(feats)
        if not feats or not j.get("exceededTransferLimit"):
            return out


def units(prefix):
    return query_all(NERIS_DEPTS + "/3", f"department_neris_id LIKE '{prefix}%'")


INCIDENT_FIELDS = ("ObjectId,neris_id_incident,neris_id_dept,type_1,type_1_primary,call_create,duration,"
                   "unit_response_count,aid_direction,nonfd_aid,type_location_use,action_and_tactics,"
                   "building_damage,smoke_alarm_present,displacement_count,civic_location,department_state")


def incident_oid_range(state_name):
    """(first, last) ObjectId of one state's incidents, e.g. "New York".

    NERIS rebuilds the incident table nightly in state-name order, so a state's incidents sit in one
    ObjectId range, with a few thousand rows of the neighbouring states mixed in at each edge. A filter
    on the 27M-row layer takes 30-50 s a page, but asking for the lowest and highest ObjectId of a state
    is quick, and ObjectId windows inside that range take a fraction of a second each. Rows of other
    states are dropped, and the caller compares the total with the server's own count for the state."""
    ends = []
    for order in ("ObjectId", "ObjectId DESC"):
        f = _query(NERIS_INCIDENTS, {"where": f"department_state = '{state_name}'", "outFields": "ObjectId",
                                     "returnGeometry": "false", "orderByFields": order,
                                     "resultRecordCount": 1}).get("features")
        if not f:
            return None
        ends.append(f[0]["attributes"]["ObjectId"])
    return ends[0], ends[1]


def incident_chunks(state_name):
    """ObjectId windows of PAGE ids covering the state, for parallel download."""
    rng = incident_oid_range(state_name)
    if not rng:
        return []
    lo, hi = rng
    return [(a, min(a + PAGE - 1, hi)) for a in range(lo, hi + 1, PAGE)]


def incident_chunk(a, b, state_name):
    """The state's rows with a <= ObjectId <= b (a window of PAGE ids never exceeds one page)."""
    rows = query_all(NERIS_INCIDENTS, f"ObjectId >= {a} AND ObjectId <= {b}", INCIDENT_FIELDS, order_by="ObjectId")
    return [r for r in rows if r.get("department_state") == state_name]


def incidents_by_state():
    return count_by(NERIS_INCIDENTS, "1=1", ["department_state"], count_field="ObjectId")


def departments_by_state_type():
    return count_by(NERIS_DEPTS + "/0", "1=1", ["state", "department_type"])


def county_census(state, state_fips):
    """Census counts for the state and its counties: [(kind 'state'|'county', key, year, population,
    housing units or None)]. New York: 1980-2020 from the state's series. Elsewhere: 2000 and 2010
    from TIGERweb (2020 comes from the blocks)."""
    out = []
    if state == "NY":
        q = urllib.parse.urlencode({"$where": "program_type='Census Base Population' AND year in(" +
                                    ",".join(map(str, CENSUS_YEARS)) + ")", "$limit": 5000})
        for r in json.loads(_get(NY_POPULATION + "?" + q)):
            f, y, n = r.get("fips_code", ""), int(r["year"]), int(float(r["population"]))
            if f == state_fips + "000":
                out.append(("state", state, y, n, None))
            elif len(f) == 5 and f.startswith(state_fips):
                out.append(("county", f, y, n, None))
        return out
    for y, layer in COUNTIES_BY_YEAR.items():
        j = _query(layer, {"where": f"STATE='{state_fips}'", "outFields": "GEOID,POP100,HU100",
                           "returnGeometry": "false", "resultRecordCount": 1000})
        rows = [f["attributes"] for f in j.get("features", [])]
        out += [("county", a["GEOID"], y, int(a["POP100"] or 0), int(a["HU100"] or 0)) for a in rows]
        out.append(("state", state, y, sum(int(a["POP100"] or 0) for a in rows), sum(int(a["HU100"] or 0) for a in rows)))
    return out


def nys_directory():
    text = _get(NYS_DIRECTORY).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))
