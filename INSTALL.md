# Installing firedash for a department website

firedash runs on a small Linux server at home or at the station (a Raspberry Pi or Orange Pi is
plenty). A WordPress plugin shows it on a password-protected page of the department's website.
Visitors never connect to your server: the website fetches the dashboard over HTTPS, checks the
server's certificate pin, and sends a secret key.

```
visitor ──► WordPress page (password) ──HTTPS, pinned cert + key──► router port forward ──► firedash server
```

## 1. What you need

- A Linux server with Python 3.10+, `openssl`, `curl` and `unzip` (Ubuntu 22.04 or newer works).
- About 2 GB of free disk: roughly 0.5 GB of data per state, plus room for the FCC download
  and the nightly tidy-up.
- A router or firewall that can forward a port (the steps below are for pfSense).
- A WordPress site (6.0+, PHP 7.4+ with curl; standard on most hosts, DreamHost included).

## 2. Install firedash on the server

```bash
git clone https://github.com/zspalding12083/fire-dashboard.git
cd fire-dashboard
sudo ./deploy/install.sh
```

The installer:
- creates a `firedash` service user;
- serves the full dashboard on port 9480, for your local network only;
- serves the read-only, key-protected HTTPS port 9481 for the plugin;
- makes the certificate and the key once (`/etc/firedash/tls/`, `/etc/firedash/api_key`);
- turns on the nightly refresh.

At the end it prints the **certificate pin** (`sha256//…`). To see the **key**:

```bash
sudo cat /etc/firedash/api_key
```

Then open `http://SERVER:9480/#/settings` on your network and load your state. It takes a few
minutes to an hour, depending on the state.

## 3. How the data stays fresh

| Data | When | How |
|---|---|---|
| NERIS departments, stations, incidents | every night, 4:15 AM | automatic |
| Census boundaries, 2020 population, ZIP areas, hamlets | every night | automatic |
| Census counts for the state and counties (New York 1980–2020, other states 2000–2020), towns and districts (2000–2020) | every night; 2000 and 2010 towns and districts every 90 days | automatic |
| Weather warnings (National Weather Service, since 2014) | every night | automatic |
| Firefighter counts | one reading a month, kept | automatic (NERIS has no history, so the trend starts when you install) |
| FCC radio licenses | every 6 months | automatic download; the 425 MB file is deleted after reading |
| NFIRS history (1980–2025) | once a year, when FEMA posts a new year | by hand (FEMA refuses scripted downloads) |
| 911 centers (FCC Master PSAP Registry) | when the FCC updates it (every few months) | by hand (the FCC refuses scripted downloads) |

To add an NFIRS year, download it from FEMA's NFIRS annual data page and copy it into
`/srv/firedash/nfirs`. The next night's refresh reads it, after which you can delete the
zip to save space; the history stays in the database.

Keep your own copy of the zips: a later version may need to read them again.

### Start a refresh yourself

One refresh does everything in the table, in this order: NERIS and Census, new NFIRS files, FCC
licenses, 911 centers, weather. Start it, then watch it (Ctrl+C stops watching, not the refresh):

```bash
sudo systemctl start --no-block firedash-refresh.service
sudo journalctl -fu firedash-refresh
```

The start command prints nothing when it works. `systemctl is-active firedash-refresh` says
`activating` while it runs and `inactive` when it's done. New York takes about 10 minutes on a normal night.

### Weather warnings

Nothing to download and no key. The refresh works out each department's county and National Weather
Service forecast zone, reads every warning for them since 2014 the first time, and after that
re-reads the last 120 days each night. To read only the weather:

```bash
sudo -u firedash env PYTHONPATH=/opt/firedash python3 -m firedash --db /var/lib/firedash/firedash.db weather
```

The section compares calls day by day. Calls from 2026 on come from NERIS. For 2014–2025 it needs
daily counts from the NFIRS zips. If your zips were read by a version older than the weather section,
or you started from a ready-made database without daily counts, the section starts with 2026 until
you do one of these:

- **Copy the 2014–2025 zips** into `/srv/firedash/nfirs` again. The next refresh reads only the daily
  counts and leaves the rest of the history as it is.
- **Read the zips on a faster computer** and copy only the results, which is better for a small server
  or several of them. See the next section.

### Daily counts from another computer

The 2014–2025 zips are about 13 GB; the results for New York are about 400 MB. On a computer with this
repository, `unzip`, and the zips in one folder (`~/Downloads` here), run:

```bash
python3 -m firedash --nfirs-dir ~/Downloads nfirs-days NY --out nfirs_days
```

It needs no database. It writes one `nfirs_days_ny_YEAR.csv` per year and takes a few minutes; add
`--workers 6` to read six zips at once if the computer has the memory for it. Copy the results to each
server, then start a refresh there:

```bash
rsync -az --info=progress2 nfirs_days/ SERVER:/srv/firedash/nfirs/
ssh -t SERVER 'sudo systemctl start --no-block firedash-refresh.service'
```

The log says `NFIRS: nfirs_days_ny_2014.csv: calls on … days` for each file. Each is read once, and
you can delete them from the server afterward. These files hold only the daily counts: the history charts
still need the zips themselves, or a ready-made database.

### New York NFIRS files

For New York you don't need FEMA's national zips. The `nfirs_ny_YEAR.zip` files hold only
New York's rows for 1980–2025 and give the same yearly history and daily counts. Download them from the
[New York NFIRS release](https://github.com/zspalding12083/fire-dashboard/releases/tag/nfirs-ny-1980-2025), copy them to the server and start a refresh:

```bash
rsync -a --info=progress2 nfirs_ny_*.zip SERVER:/srv/firedash/nfirs/
```

Files changed in the last 10 minutes are left for the next refresh, in case they're still copying.

The data comes from FEMA's [NFIRS annual data page](https://www.fema.gov/about/openfema/data-sets/fema-usfa-nfirs-annual-data) (OpenFEMA).
To make the same files for any state from FEMA's zips:

```bash
python3 -m firedash --nfirs-dir ~/Downloads nfirs-extract NY --out nfirs_extract
```

### FCC radio licenses

The refresh downloads the FCC's land mobile file by itself the first time and then every six months.
To update sooner, or if the FCC refuses the download, get
[`l_LMpriv.zip`](https://data.fcc.gov/download/pub/uls/complete/l_LMpriv.zip) in a browser and copy it into
the FCC folder. The next refresh reads it if it's newer than the last one:

```bash
scp l_LMpriv.zip SERVER:/srv/firedash/fcc/
```

### 911 centers (FCC registry)

Open the FCC's [911 Master PSAP Registry](https://www.fcc.gov/general/9-1-1-master-psap-registry) page,
download the registry file in CSV form, and copy it into the PSAP folder. The next refresh reads the
newest CSV there:

```bash
scp masterpsapregistry*.csv SERVER:/srv/firedash/psap/
```

### Census counts and maps

Nothing to download and no key. The refresh fetches district and town boundaries, water, ZIP code
areas and the 2020 Census blocks every night, and counts the 2000 and 2010 blocks into today's
districts and towns the first time and then every 90 days. Those two are the slow part of a first
refresh, and the log can sit still for several minutes on each. The district map, the population
figures and the hamlets all appear when the refresh reaches `refresh ok`.
[docs/population.md](docs/population.md) explains how people are counted.

## 4. Open the port in pfSense

1. **Firewall → NAT → Port Forward → Add**
   - Interface: WAN, Protocol: TCP
   - Destination: WAN address, port 9481
   - Redirect target IP: the firedash server's LAN address, port 9481
   - Filter rule association: *Add associated filter rule*
2. Save and apply. For now, leave **Source** as *any*: the key protects the port meanwhile.
3. After the plugin's **Test the connection** succeeds (step 5), it shows the address your
   website connects from. Edit the forward's rule so its **Source** is that single address, then
   test again. From then on, nobody else on the internet can even reach the port.

Your public address is under **Status → Interfaces → WAN**. If it changes from time to time, set
up **Services → Dynamic DNS** and use that host name in the plugin instead.

## 5. Install the WordPress plugin

1. Download `firedash-embed-1.2.0.zip` from the
   [plugin release](https://github.com/zspalding12083/fire-dashboard/releases/tag/plugin-v1.2.0)
   (or zip the `wordpress/firedash-embed` folder yourself; the zip should contain the
   `firedash-embed` folder).
2. In WordPress: **Plugins → Add New → Upload Plugin**, choose the zip, then **Activate**.
3. **Settings → Fire dashboard**:
   - Server address: your public IP or Dynamic DNS name
   - Port: 9481
   - Key: from `sudo cat /etc/firedash/api_key`
   - Certificate pin: the `sha256//…` line the installer printed
   - Start page (optional): your department's NERIS ID, shown on its dashboard page (for example
     `FD36111598`), or a link to a department, town or county copied from the dashboard. The
     dashboard opens there and **Home** returns there; blank opens the state overview.
4. **Save**, then **Test the connection**.

## 6. Make the password-protected page

1. **Pages → Add New**, add a **Shortcode** block containing `[firedash]`. To open one page
   somewhere other than the start page in the settings, use `[firedash start="FD36111598"]`.
2. In **Status & visibility → Visibility**, choose **Password protected** and set the password.
3. Publish. A full-width page template gives the dashboard the most room.

The dashboard only appears after the password is entered. On a page without a password it shows
nothing; only editors see a reminder there. Changing the page's password locks out everyone who
had the old one.

## Changing the key or certificate

```bash
sudo rm /etc/firedash/api_key            # new key
sudo rm /etc/firedash/tls/*.pem          # new certificate (and pin)
sudo ./deploy/install.sh
```

Then paste the new key or pin into the plugin's settings.

## Updating

```bash
cd fire-dashboard && git pull && sudo ./deploy/install.sh
```

If the server has no copy of the repository (or no `git`), update it from a computer that does. Run
these in the `fire-dashboard` folder, with your server's address for `SERVER`:

```bash
rsync -a --delete --exclude __pycache__ firedash deploy SERVER:firedash/
ssh -t SERVER 'sudo ~/firedash/deploy/install.sh --refresh'
```

`ssh -t` lets `sudo` ask for its password. `--refresh` brings the data up to date right away, in the
background, instead of waiting for the night; new sections that need new data show up when it's done.

## Setting up another server

Each server keeps its own database, key and certificate, and refreshes itself.

1. **Copy the code**, from the `fire-dashboard` folder on your computer:

   ```bash
   rsync -a --delete --exclude __pycache__ firedash deploy SERVER:firedash/
   ```

2. **Install it.** This also creates the folders used in the next step:

   ```bash
   ssh -t SERVER 'sudo ~/firedash/deploy/install.sh'
   ```

3. **Copy the files that are added by hand**, if you have them: the 911 registry, and the NFIRS
   zips or the `nfirs_days*.csv` files made from them (see [Daily counts from another computer](#daily-counts-from-another-computer)):

   ```bash
   scp masterpsapregistry*.csv SERVER:/srv/firedash/psap/
   scp nfirs_days*.csv SERVER:/srv/firedash/nfirs/
   ```

4. **Load the data.** On a new server, open `http://SERVER:9480/#/settings` and pick your state. If
   you started from a [ready-made database](README.md#ready-made-database), the state is already there, but
   it has the data of the day it was made: start a refresh.

   ```bash
   ssh -t SERVER 'sudo systemctl start --no-block firedash-refresh.service'
   ```

5. **Watch it** (Ctrl+C stops watching, not the refresh):

   ```bash
   ssh -t SERVER 'sudo journalctl -fu firedash-refresh'
   ```

   The first refresh takes much longer than a normal night: it also counts the 2000 and 2010 Census
   blocks and downloads the FCC license file. The log can sit still for several minutes. The main data is
   in at `refresh ok`; licenses, 911 centers and weather warnings follow.

6. **Check that it refreshes every night.** `NEXT` should show a time, and after the first night `LAST` too:

   ```bash
   ssh SERVER 'systemctl list-timers firedash-refresh.timer'
   ```

   If a department page has no district map, or its data stops at an old date, the refresh hasn't run.

`ssh -t` may ask twice: first for your login password, then for `sudo`'s. To log in with a key instead,
run `ssh-copy-id SERVER` once.

If the installer warns that `unzip` is missing, install it with `sudo apt install unzip`: the 2020+
NFIRS zips can't be read without it.

To use the new server for the website, put its key and certificate pin in the plugin's settings; they
differ from the first server's.

## Troubleshooting the connection test

| Message | Check |
|---|---|
| Connection timed out | the port forward and rule; the server is on; the source address in the rule |
| public key does not match pinned public key | copy the pin again (it changes if the certificate is remade) |
| the server refused the key | copy the key again, the whole line |
| no curl with certificate pinning | ask the web host to enable PHP curl |
| Page shows "could not be reached" | a security plugin blocking the REST API (`/wp-json/`), or a caching plugin: exclude the page |
