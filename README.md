# Fire department dashboard

A self-hosted dashboard of what US fire departments respond to, built from public federal and state data. Pick a state, then drill down: state → county → town → department. You can see incidents month by month, call types, response times, mutual aid, reporting coverage, and history back to 1980.

It started as a dashboard for Ulster County, New York, and works for any state. Everything runs on the Python standard library and SQLite, so a Raspberry Pi-class home server is enough.

![State overview](docs/screenshots/state.png)

## What it shows

- **State overview:** incidents so far this year by month and category, departments reporting, staffing, counties, the busiest departments, and how the state compares with the others.
- **County:** every department with its incidents, reporting coverage month by month (gaps are easy to spot), call categories and history, its 911 centers (FCC registry) and a tally of what its departments told NERIS about them, its population at each census since 1980, its firefighters month by month, and the county government's FCC radio licenses (911 and emergency communications first).
- **Towns:** municipalities from Census boundaries (for example the Town of Esopus with its hamlets Port Ewen, Connelly and Rifton), plus the place names departments use in their addresses. A town page shows its population at the 2000, 2010 and 2020 censuses, lists the departments based in it, and those based elsewhere with at least 4% of their own NERIS jurisdiction there, measured on land only (Census rivers and lakes are left out). Each town page also lists its named hamlets and villages with the department whose district each is in, and hamlets can be searched.
- **Department:** a Year menu (this year from NERIS, or any NFIRS year back to 1980), a zoomable district map (its NERIS jurisdiction with neighboring districts, roads, streets and railroads from Census TIGER, town lines, water, hamlets and stations, drawn on the page with no map tiles; each area's roads, railroads and detailed shorelines are fetched once from the Census Bureau the first time its map is opened, then kept), how much of each town its district covers, the population inside its district at the 2000, 2010 and 2020 censuses (with a section explaining how it is counted from Census blocks; [docs/population.md](docs/population.md) goes through it with worked examples; far-away stray pieces of a NERIS drawing are left out, and drawings known to be wrong are listed in [firedash/corrections.json](firedash/corrections.json)), its firefighters month by month since tracking began, and the hamlets in it, GPS for headquarters and stations with Google Maps links, its FCC radio licenses and frequencies, what it told NERIS about its 911 center, calls month by month (click a month to filter the page), call types, a day-by-hour heatmap, location types, actions taken, call length, mutual aid given and received, other agencies, fire damage and smoke alarms, its most recent calls (10 to all), stations and units, NFIRS history by year and month (with average response time; NERIS doesn't publish arrival times, so there is none for this year), weather warnings next to calls (National Weather Service warnings by month and year, how many more calls come on warning days than on ordinary days of the same month, which kinds of warning matter most, and the busiest days with what was in effect), and a footer listing the data sources behind the page.
- **History, 1980–2025:** yearly totals from NFIRS on every state, county, town and department page, shown next to the current year from NERIS. Click any year to see it month by month, with its most common incident types.
- **Search** for departments, towns and counties (press `/`). **Settings** pick the state and a start page, saved per browser.
- **On-demand states:** nothing is downloaded for a state until someone picks it. After that, it's refreshed every night.

| County | Department |
|---|---|
| ![County page](docs/screenshots/county.png) | ![Department page](docs/screenshots/department.png) |

| Town (Census municipality) | History |
|---|---|
| ![Town page](docs/screenshots/town.png) | ![Department history](docs/screenshots/history.png) |

## Data sources

All the sources are public and free, and none of them needs an API key.

| Source | Used for | Updated |
|---|---|---|
| [NERIS](https://www.usfa.fema.gov/nfirs/neris/) Public Fire Departments (ArcGIS FeatureServer) | Departments, stations, units, staffing, locations, jurisdiction boundaries | Nightly |
| NERIS Public Incident Basics (ArcGIS FeatureServer) | Incidents from 2026 on: type, time, duration, units, aid, location use, actions | Nightly, about 60 days behind |
| [NFIRS Public Data Release](https://www.fema.gov/about/openfema/data-sets/fema-usfa-nfirs-annual-data) (FEMA / USFA) | History, 1980–2025 | Yearly; NFIRS ended in January 2026 |
| [NYS DHSES fire department directory](https://data.ny.gov/Public-Safety/Fire-Department-Directory-for-New-York-State/qfsu-zcpv) | New York FDIDs, used to match NERIS departments to NFIRS | Yearly |
| [USGS Geographic Names (GNIS)](https://www.usgs.gov/tools/geographic-names-information-system-gnis) | Named hamlets and villages | Nightly |
| [FCC Universal Licensing System](https://www.fcc.gov/uls/transactions/daily-weekly) weekly land mobile file (`l_LMpriv.zip`, about 425 MB) | Radio licenses and frequencies held by fire organizations, matched to departments by name and transmitter location, and by county governments (their 911 and emergency communications licenses first) | Weekly. The nightly refresh downloads it with curl every six months; a newer copy can also be dropped into the FCC folder |
| [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/) (Iowa State University) archive of National Weather Service warnings | Weather warnings and advisories since 2014 for each department's county and forecast zone | Nightly |
| [NWS public forecast zones](https://mapservices.weather.noaa.gov/static/rest/services/nws_reference_maps/nws_reference_map/MapServer/8) | Which forecast zone each department is in | Nightly |
| [GeoNames](https://www.geonames.org/) postal codes ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) | Post office names for ZIP codes, so a hamlet with its own post office is measured by its Census ZIP code area | Nightly |
| [Census TIGERweb](https://tigerweb.geo.census.gov/) | County names, town/city boundaries, ZIP code areas, 2000, 2010 and 2020 block populations (people and housing units in each district and town, counted inside today's boundaries), and rivers and lakes (to measure jurisdictions on land only) | Yearly |
| [NYS annual population estimates](https://data.ny.gov/Government-Finance/Annual-Population-Estimates-for-New-York-State-and/krt9-ym2k) | Census counts for New York and each county, 1980–2020 | Nightly |
| [FCC 911 Master PSAP Registry](https://www.fcc.gov/general/9-1-1-master-psap-registry) | The name and city of each county's 911 centers | By hand: the FCC refuses scripted downloads, so copy the CSV into the PSAP folder |

**Read the numbers as floors, not totals.** Reporting to both systems is voluntary in many places, and what each state passed on changed over the years. For example, New York's NFIRS data has only fires in the 1980s and 1990s, mostly fires and hazards until 2013, and every call type including EMS from 2014. Some departments haven't reported to NERIS at all yet. The pages call this out wherever it matters: a category a state didn't report in a given year reads "not reported" rather than 0.

### Data in this repository

`data/` holds the extracts the project started from, taken on 2026-12-11: NERIS departments for the US and New York, New York stations, every 2026 NERIS incident for Ulster County, the NYS directory, and the Ulster NERIS ⇄ NYS reconciliation. `firedash/counties.json` (Census county names) and `firedash/nfirs41_codes.json` (NFIRS 4.1 incident type names, from FEMA's code list) ship with the code. The dashboard itself downloads fresh data; it doesn't read `data/`. `scripts/` has the one-off pulls that made those extracts, and `dashboard_sample/` is the first static Ulster County prototype.

The national NFIRS yearly files (46 zips, about 18 GB) aren't included. Download them from FEMA, or use the New York files below.

### New York NFIRS files, 1980–2025

The `nfirs_ny_YEAR.zip` files in the [New York NFIRS release](https://github.com/zspalding12083/fire-dashboard/releases/tag/nfirs-ny-1980-2025) (46 files, about 400 MB) hold New York's rows of the NFIRS tables this project reads, with all their columns: `basicincident`, `fdheader` and the `codelookup` code list from 1999 on, and the dBase files `incident` (fires only) and `incid01` for 1980–1998. They leave out the other tables, including the incident address and casualty tables. The importer reads them like FEMA's own zips; see [INSTALL.md](INSTALL.md#new-york-nfirs-files).

**Source:** FEMA / U.S. Fire Administration, [NFIRS Annual Data](https://www.fema.gov/about/openfema/data-sets/fema-usfa-nfirs-annual-data) (OpenFEMA), "All Incidents" releases for 1980–2025, downloaded 2026-12-24 (2014–2025) and 2026-12-28 (1980–2013) and filtered to New York. This project uses FEMA's OpenFEMA data but is not endorsed by FEMA. The Federal Government or FEMA cannot vouch for the data or analyses derived from these data after the data have been retrieved from the agency's website. See the [OpenFEMA terms](https://www.fema.gov/about/openfema/terms-conditions).

### Ready-made database

Each [release](https://github.com/zspalding12083/fire-dashboard/releases) has a database snapshot with New York loaded: NERIS departments, stations and 2026 incidents, Census towns, and NFIRS history for 1980–2025. Use it to skip the download and the NFIRS import:

```bash
gunzip firedash-YYYY-MM-DD.db.gz
python3 -m firedash --db firedash-YYYY-MM-DD.db serve --port 9480
python3 -m firedash --db firedash-YYYY-MM-DD.db refresh   # optional: bring NERIS up to date
```

## Running it

Requires Python 3.10 or newer. `unzip` is needed only for the 2020+ NFIRS files.

```bash
python3 -m firedash --db firedash.db load-state NY      # about 6 minutes for New York; Vermont takes 15 seconds
python3 -m firedash --db firedash.db serve --port 9480  # then open http://localhost:9480/
```

You can also start the server on an empty database and pick a state from the Settings page. Other commands:

```bash
python3 -m firedash --db firedash.db refresh             # refresh every loaded state (run nightly)
python3 -m firedash --db firedash.db status              # loaded states and recent refreshes
python3 -m firedash --db firedash.db weather             # read weather warnings only
python3 -m firedash --db firedash.db fcc                 # read FCC radio licenses only, when due or a newer file is there
python3 -m firedash --db firedash.db drop-state VT       # remove a state
```

### Adding NFIRS history

FEMA's site doesn't allow scripted downloads, so download the yearly **All Incidents** zips in a browser from the [NFIRS annual data page](https://www.fema.gov/about/openfema/data-sets/fema-usfa-nfirs-annual-data). Up to 2019 they're named `usfa_nfirs_YEAR.zip`, and from 2020 to 2025 `nfirs_all_incident_pdr_YEAR.zip`. Put them in one folder, then run:

```bash
python3 -m firedash --db firedash.db --nfirs-dir /path/to/nfirs nfirs-import
```

The zips are read without unpacking them, and only the loaded states are kept. A state loaded later picks up its history from the same files. The importer handles all three layouts FEMA has used: NFIRS 4.1 dBase files (1980–1998, fires only), comma-separated NFIRS 5.0 (1999–2012), and caret-delimited NFIRS 5.0 in nested zips (2013 on, Deflate64-compressed from 2020). Each file takes a few seconds to about two minutes.

The importer also keeps calls per day from 2014 on, which the weather section compares with the warnings. A database whose history was imported before that existed reads the 2014–2025 zips once more, for the daily counts only; until the zips are in the folder, the section covers the NERIS years. The daily counts can also come from `nfirs_days*.csv` files in the same folder, with one row per incident and the columns `state,fdid,day,type`. To make them from the zips on another computer, so the server doesn't have to read 13 GB:

```bash
python3 -m firedash --nfirs-dir /path/to/zips nfirs-days NY --out nfirs_days
```

[INSTALL.md](INSTALL.md#daily-counts-from-another-computer) has the steps for copying them to a server.

### Running it on a server

`deploy/` has systemd units and an installer for a Linux server. It sets up a dedicated `firedash` user, puts the code in `/opt/firedash` and the database in `/var/lib/firedash`, expects NFIRS zips in `/srv/firedash/nfirs` and the FCC's `l_LMpriv.zip` in `/srv/firedash/fcc`, serves on port 9480, and schedules a nightly refresh:

```bash
sudo ./deploy/install.sh            # install or update
sudo ./deploy/install.sh --refresh  # ...and refresh the loaded states now
sudo ./deploy/snapshot.sh           # write a gzipped copy of the database to /srv/firedash/
```

Outside the installer, `python3 -m firedash --db firedash.db snapshot firedash.db.gz` does the same: it writes a consistent copy while the server keeps running, and leaves out the refresh log.

## How it works

- `firedash/sources.py` fetches from NERIS, NYS, and Census TIGERweb. The NERIS incident layer has about 27 million rows. Each state sits in one ObjectId range, so a state downloads as quick 1,000-id windows instead of slow filtered pages, and the total is checked against NERIS's own count.
- `firedash/store.py` holds the SQLite schema and the load and refresh logic: one incident table per state, plus shared tables for departments, stations, units, monthly summaries and municipalities.
- `firedash/nfirs.py` is the NFIRS importer.
- `firedash/weather.py` loads the weather warnings and compares each department's calls on warning days with the other days of the same month.
- `firedash/geo.py` places departments and stations in Census towns (point in polygon).
- `firedash/build.py` builds the JSON for each page. `firedash/server.py` serves it with caching until the next refresh, and `firedash/static/index.html` is the whole front end, with no build step.

## Putting it on a department website

[INSTALL.md](INSTALL.md) walks through it: the server, how the data stays fresh (NERIS nightly, FCC licenses every six months, NFIRS by hand), the pfSense port forward, and the WordPress plugin in [wordpress/firedash-embed](wordpress/firedash-embed), which shows the dashboard on a password-protected page over a pinned, key-protected HTTPS connection.

## Accessibility

The pages aim to meet WCAG 2.1 AA, in light and dark mode:

- Text has at least 4.5:1 contrast (3:1 for large text), and links in sentences are underlined, so they don't rely on color.
- Everything works from the keyboard: sortable column headers are buttons; clickable chart bars and table rows take Enter or Space; focus is always visible; chart tooltips also appear on keyboard focus and close with Escape.
- Charts have text names, and their numbers are also in tables or labels next to them.
- A "Skip to content" link, landmarks, labeled controls and an ordered heading outline.
- Pages reflow to 320 px wide without sideways scrolling (wide tables scroll inside their own box), and motion is reduced when the system asks.

## License

MIT for the code (see [LICENSE](LICENSE)). The data comes from US federal and New York State public sources; see each source for its terms.
