# 🤝 Community Resource Finder

A free, no-account web app that helps people find **real** local help anywhere in the US:

🍎 Food banks & pantries · 🏠 Shelter & housing · 🩺 Free/low-cost clinics ·
💼 Jobs & training · 💻 Free computers & internet · 📚 Education & literacy ·
🤝 Benefits, legal aid & **2-1-1** referrals

Search by keyword, category, state, ZIP code (with radius), or browser location.
Results show as a list **and** on an OpenStreetMap-powered map, with call/directions
buttons, verified source links, and "open now" badges computed from each resource's
structured hours and local timezone.

Anyone can **submit a missing resource** — submissions land in a moderation queue
(`/admin`) and only become public after approval, so listings stay trustworthy.
Visitors can also ❤️ save favorites on their own device (localStorage — no accounts).

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python 3.12 · Flask 3 · SQLite (stdlib `sqlite3`) · Gunicorn |
| Frontend | Server-rendered Jinja templates + vanilla HTML/CSS/JS · Leaflet/OpenStreetMap |
| Data | `seed_data.json` — 46 curated, real organizations with `source_url` for verification |
| Container | Docker (multi-stage-friendly slim image, non-root, healthcheck) |
| Orchestration | Kubernetes manifests + Kustomize (`k8s/`), with PVC for the SQLite data |
| CI/CD | GitHub Actions: pytest + smoke test on every PR; Docker image published to GHCR on pushes to `main` |

## Quickstart

### Option A — plain Python (fastest)

```bash
cd community-resource-finder
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py            # http://127.0.0.1:5000  (auto-seeds real data on first run)
```

### Option B — Docker Compose

```bash
docker compose up --build   # http://127.0.0.1:5000
```

SQLite data persists in the `resource-data` volume, so approved submissions
survive restarts.

### Option C — Kubernetes

```bash
# 1. Create secrets (never commit real values — see k8s/secret.example.yaml)
kubectl create namespace community-resource-finder
kubectl -n community-resource-finder create secret generic app-secrets \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=ADMIN_TOKEN="$(openssl rand -hex 16)"

# 2. Point k8s/deployment.yaml at your GHCR image, then apply:
kubectl apply -k k8s/
kubectl -n community-resource-finder get pods,svc,ingress
```

> ⚠️ **SQLite & scaling:** the manifests deliberately run **1 replica** with a
> `Recreate` strategy and a ReadWriteOnce PVC, because SQLite is single-writer.
> `k8s/hpa.yaml` is included but commented out of the kustomization — enable it
> only after migrating to Postgres (see *Roadmap*).

## How it works

```
Browser ──► Flask ──► SQLite (resources.db)
            │            ▲
            │            └── seeded from seed_data.json on first run
            ├── GET  /                    search page (list + map + filters)
            ├── GET  /resource/<id>       server-rendered detail page
            ├── POST /submit              community suggestion → status=pending
            ├── GET  /admin               moderation queue (ADMIN_TOKEN)
            ├── GET  /api/resources...    JSON API powering the UI
            └── GET  /healthz             probes for Docker/K8s/CI
```

**Location search:** entering a ZIP calls the free, key-less
[Zippopotam.us](https://api.zippopotam.us/us/{zip}) API from the server (with a
built-in centroid fallback for offline dev), then filters/sorts by haversine
distance. Browser geolocation works too. Open-now uses each resource's
`hours_json` + IANA `timezone` (e.g. `America/Los_Angeles`).

### API

| Endpoint | Description |
|---|---|
| `GET /api/resources?q=&category=food,shelter&state=CA&zip=91702&radius=25&open_now=1&limit=100` | Search (categories are comma-separated; unauthenticated, approved rows only) |
| `GET /api/resources/<id>` | One resource as JSON |
| `GET /api/categories` | Category metadata + live counts |
| `GET /api/stats` | Totals by category/state |
| `GET /healthz` | `{"status": "ok", "approved_resources": N}` |

Example: `curl 'http://127.0.0.1:5000/api/resources?zip=60607&radius=10&category=shelter'`

## Nationwide search (live + HRSA)

Two layers make search work for **every US ZIP**, not just seeded cities:

1. **Live OpenStreetMap search** — tick 🌎 *"Live nationwide search"* (on by default),
   enter any ZIP or use browser location, and the API additionally queries
   OpenStreetMap worldwide data (Overpass API, one combined radius query;
   Nominatim keyword search as fallback) for libraries, clinics, food banks,
   shelters, employment agencies, colleges and community centres near you.
   Live results are badged 🌐 *"Live nationwide — call to confirm"* vs. ✓ *"Verified
   listing"* for curated rows, are de-duplicated against verified listings, and are
   cached in SQLite (`live_cache`, TTL `LIVE_CACHE_TTL_HOURS`, default 24h) to
   respect public-instance rate limits. If live providers are busy, search
   still returns verified results with a `nationwide_live.error` note.
   Live radius is capped at 50 mi (`LIVE_RADIUS_CAP_MI`); endpoints/timeout are
   configurable via `OVERPASS_ENDPOINTS` / `OVERPASS_TIMEOUT`.

   Try it: `curl 'http://127.0.0.1:5000/api/resources?zip=39201&radius=25&category=digital&include_live=1'`

2. **HRSA health centers (imported dataset)** — HRSA publishes a daily-refreshed
   CSV of 18,000+ Federally Qualified Health Center sites. Import them so
   free/low-cost clinic search works in every ZIP:

   ```bash
   python scripts/import_hrsa.py     # or: flask import-hrsa
   ```

   Re-running replaces the previous import (tag-matched), so refresh anytime.

## Constant harvesting (background worker)

The app **never stops looking**. A daemon thread (started automatically unless
`HARVESTER_ENABLED=0` or running under tests) loops forever:

1. **Daily:** refreshes the HRSA nationwide clinic dataset if stale
   (`HRSA_REFRESH_HOURS`, default 24h).
2. **Every `HARVEST_INTERVAL_SECONDS` (default 60s):** sweeps the next
   `HARVEST_LOCATIONS_PER_CYCLE` (default 2) anchor locations from a built-in
   list of ~65 US cities (starting with Azusa, CA) and queries live
   OpenStreetMap sources for **every category** within `HARVEST_RADIUS_MI`
   (default 25). New finds are de-duplicated (by source URL and by proximity
   + name) and inserted as `source_type='osm-live'` rows badged 🌐 in the UI.
3. A file lock (`<db>.harvester.lock`) elects one leader if multiple
   Gunicorn workers/replicas start the thread.

The web page complement: keyword-less listings are **balanced across all 7
categories** (round-robin nearest-first), map pins are category-icon markers,
the page **auto-refreshes every 45s** (scroll preserved, paused while a dialog
is open), and resources harvested since your last view get a 🆕 badge.
Progress is visible via `GET /api/stats` → `harvester` and the 🤖 status line
on the results page.

## Real data

`seed_data.json` ships **46 real organizations** (LA/regional food banks, shelters
like The Midnight Mission and Pine Street Inn, FQHC clinics like AltaMed and
Neighborcare, public libraries including **Azusa City Library**, Goodwill/Cara/JVS
employment programs, PCs for People & Free Geek, community colleges, Khan Academy,
LAFLA legal aid, St. Vincent de Paul Phoenix, United Way 2-1-1, BenefitsCal…).
Every row has a `source_url` to the official page used to verify it, and the UI
tells users to call ahead — hours and services change.

To add/change data: edit `seed_data.json` and run `flask seed` (replaces all rows),
**or** just submit through the website and approve it at `/admin`.

Optional coords: seeds include approximate lat/lon for map pins; community
submissions get coords from their ZIP automatically. HRSA imports carry exact
site coordinates from the dataset, and live OpenStreetMap results carry theirs.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SECRET_KEY` | `dev-change-me-in-production` | Session/flash signing — **set a real secret in prod** |
| `ADMIN_TOKEN` | *(empty = dev mode, `/admin` open)* | Token required for `/admin` (header `X-Admin-Token` or `?token=…`) |
| `DATABASE_PATH` | `./data/resources.db` | SQLite file (put it on a volume in Docker/K8s) |
| `PORT` | `5000` (`8080` in Docker) | Listen port |
| `FLASK_DEBUG` | *(off)* | `1` for the Flask debugger — local only! |
| `LIVE_CACHE_TTL_HOURS` | `24` | How long live OpenStreetMap results are cached in SQLite |
| `OVERPASS_ENDPOINTS` | overpass-api.de, .fr mirror | Comma-separated Overpass API endpoints for live search |
| `OVERPASS_TIMEOUT` | `20` | Per-endpoint Overpass timeout (seconds) before falling back |
| `HRSA_CSV_URL` | HRSA data.hrsa.gov CSV | Override the health-center dataset URL for `import-hrsa` |
| `HARVESTER_ENABLED` | `1` (off under pytest) | Set `0` to disable the background harvester thread |
| `HARVEST_INTERVAL_SECONDS` | `60` | Pause between harvest cycles |
| `HARVEST_LOCATIONS_PER_CYCLE` | `2` | US anchor locations swept per cycle |
| `HARVEST_RADIUS_MI` | `25` | Radius harvested around each anchor location |
| `HARVEST_INITIAL_DELAY_SECONDS` | `5` | Delay before the first sweep after startup |
| `HRSA_REFRESH_HOURS` | `24` | How often HRSA clinic data is re-imported |

See `.env.example`. The threaded dev server is for local use; Docker/K8s run
Gunicorn (2 workers).

## Testing & CI

```bash
pip install -r requirements-dev.txt
pytest -q
```

Tests cover: seed completeness across all 7 categories, keyword/category/ZIP-radius
search, offline ZIP fallback, open-now logic, detail pages, the full
submit → pending → admin-approve → public flow, and admin auth.

GitHub Actions (`.github/workflows/ci.yml`):
- **test** job — Python 3.12, `compileall`, `pytest`, and a seeded-app smoke test on every push/PR.
- **docker** job — builds the image on every PR; on pushes to `main`/tags it also
  logs in to GHCR and publishes `ghcr.io/<owner>/<repo>` (the image your
  `k8s/deployment.yaml` should reference).

## Project structure

```
app.py                  Flask app factory, routes, API, validation, moderation
seed_data.json          46 curated real resources (the dataset!)
scripts/import_hrsa.py  Download/import HRSA's 18k+ nationwide health-center sites
templates/              base, index (search+map), resource detail, submit, admin
static/css/style.css    Mobile-first, high-contrast, accessible styling
static/js/app.js        Search/filters, Leaflet map, details dialog, favorites
tests/test_app.py       pytest suite (fresh seeded DB per test)
Dockerfile              python:3.12-slim, non-root, HEALTHCHECK, Gunicorn
docker-compose.yml      Local stack with persistent SQLite volume
k8s/                    Namespace, ConfigMap, Secret (example), PVC, Deployment,
                        Service, Ingress, HPA (disabled), Kustomization
.github/workflows/ci.yml  Tests + Docker build/publish to GHCR
```

## Safety & accessibility notes

- **No accounts, no tracking in v1** — browsing is anonymous; favorites never leave the device.
- Submissions are **pending-until-approved**; submitter contact info is stored but never displayed publicly.
- A honeypot field quietly filters basic bots on `/submit`.
- Crisis banner on every page (911 / 988 / 2-1-1). Detail pages and forms work without JavaScript.
- Large text, visible focus rings, `prefers-reduced-motion` support, keyboard-friendly filters.

## Roadmap (next steps)

1. **Postgres + SQLAlchemy** → enable multi-replica K8s + HPA, Alembic migrations.
2. **Scheduled data refresh** — importers for Feeding America / HRSA / 211-style feeds with a `last_verified` audit queue.
3. **Multilingual UI** (Spanish first) and richer accessibility (screen-reader-tested map alternative).
4. **Provider claiming** — verified org accounts to update their own listings.
5. **Alerting** — Sentry, uptime checks on `/healthz`.
