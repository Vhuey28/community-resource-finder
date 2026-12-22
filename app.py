"""Community Resource Finder — a free-resources directory for the whole US.

Stack: Python + Flask + SQLite (server-rendered pages + a small JSON API),
vanilla HTML/CSS/JS on the front end, Leaflet/OpenStreetMap for the map.

Run locally:
    pip install -r requirements.txt
    python app.py            # http://127.0.0.1:5000  (seeds real data on first run)

Public visitors: search / filter / map / list / detail pages (no account).
Anyone may *suggest* a resource at /submit — suggestions are stored as
"pending" and only appear publicly after an admin approves them at /admin.
"""

import csv
import hashlib
import io
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

try:  # zoneinfo is stdlib on 3.9+, but stay defensive
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

BASE_DIR = Path(__file__).resolve().parent
SEED_PATH = BASE_DIR / "seed_data.json"

# --------------------------------------------------------------------------
# Categories — single source of truth, used by the DB check, API, forms, UI.
# --------------------------------------------------------------------------
CATEGORIES = {
    "food": {
        "label": "Food Assistance",
        "icon": "🍎",
        "blurb": "Food banks, pantries, community meals & SNAP help",
    },
    "shelter": {
        "label": "Shelter & Housing",
        "icon": "🏠",
        "blurb": "Emergency shelter, transitional housing & housing help",
    },
    "healthcare": {
        "label": "Free & Low-Cost Healthcare",
        "icon": "🩺",
        "blurb": "Community clinics, FQHCs & care regardless of ability to pay",
    },
    "employment": {
        "label": "Employment & Jobs",
        "icon": "💼",
        "blurb": "Job centers, training, coaching & placement help",
    },
    "digital": {
        "label": "Computers & Internet",
        "icon": "💻",
        "blurb": "Free computers, Wi-Fi, computer labs & low-cost devices/internet",
    },
    "education": {
        "label": "Education & Literacy",
        "icon": "📚",
        "blurb": "Adult education, ESL, GED, literacy & open-access learning",
    },
    "other": {
        "label": "Other Free Help",
        "icon": "🤝",
        "blurb": "Benefits help, legal aid, clothing, 2-1-1 & more",
    },
}

# Fallback ZIP centroids (used only if the live ZIP lookup is unreachable).
# The live lookup is https://api.zippopotam.us/us/{zip} — free, no key needed.
ZIP_CENTROIDS = {
    "91702": (34.134, -117.908),  # Azusa, CA
    "90012": (34.062, -118.239),  # Los Angeles, CA
    "90014": (34.043, -118.245),  # Downtown LA, CA
    "90022": (34.024, -118.170),  # East LA, CA
    "90031": (34.063, -118.232),  # Lincoln Heights, CA
    "91106": (34.140, -118.130),  # Pasadena, CA
    "60607": (41.867, -87.651),  # Chicago, IL
    "02118": (42.343, -71.068),  # Boston, MA
    "10002": (40.717, -73.989),  # New York, NY
    "98104": (47.603, -122.330),  # Seattle, WA
    "98122": (47.600, -122.304),  # Seattle, WA
    "97214": (45.516, -122.654),  # Portland, OR
    "80207": (39.758, -104.940),  # Denver, CO
    "30331": (33.752, -84.423),  # Atlanta, GA
    "75236": (32.714, -96.864),  # Dallas, TX
    "78227": (29.418, -98.556),  # San Antonio, TX
    "85003": (33.446, -112.074),  # Phoenix, AZ
    "55104": (44.960, -93.150),  # St. Paul, MN
    "60601": (41.886, -87.628),  # Chicago, IL
}

# --------------------------------------------------------------------------
# Nationwide live search (OpenStreetMap) + HRSA health-center dataset
# --------------------------------------------------------------------------
# Live providers, in order: Overpass (one combined worldwide query), then
# Nominatim free-text searches as a fallback. Both are key-free public
# services; results are cached in SQLite (live_cache) to respect rate limits
# and to keep repeat searches fast. If every live provider fails, the API
# falls back to curated/DB results only and reports live_error — never a 500.
LIVE_RADIUS_CAP_MI = 50.0  # Overpass/Nominatim are queried within min(radius, cap)
DEFAULT_OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
]

# category -> [(osm_key, osm_value), ...] for Overpass QL tag filters.
OSM_CATEGORY_SELECTORS = {
    "food": [("social_facility", "food_bank"), ("social_facility", "soup_kitchen")],
    "shelter": [("social_facility", "shelter"), ("social_facility", "homeless_shelter")],
    "healthcare": [
        ("amenity", "clinic"), ("healthcare", "clinic"),
        ("amenity", "doctors"), ("amenity", "hospital"),
    ],
    "employment": [("office", "employment_agency")],
    "digital": [("amenity", "library")],
    "education": [
        ("amenity", "library"), ("amenity", "college"),
        ("amenity", "university"), ("amenity", "language_school"),
    ],
    "other": [("amenity", "community_centre"), ("amenity", "social_facility")],
}

# Fallback keyword searches (Nominatim free-text, bounded to a viewbox).
NOMINATIM_QUERIES = {
    "food": ["food bank", "soup kitchen"],
    "shelter": ["homeless shelter"],
    "healthcare": ["community health center", "clinic"],
    "employment": ["employment agency", "job center"],
    "digital": ["library"],
    "education": ["library", "college"],
    "other": ["community center"],
}

# Relevance stems for Nominatim free-text fallback results: free-text search
# can return unrelated POIs, so a result must mention a stem (in its name,
# class, or type) to be accepted for a category.
NOMINATIM_RELEVANCE = {
    "food": ["food", "pantry", "soup", "kitchen", "meal"],
    "shelter": ["shelter", "homeless", "rescue"],
    "healthcare": ["clinic", "health", "medical", "hospital", "care"],
    "employment": ["job", "employment", "career", "workforce"],
    "digital": ["library"],
    "education": ["library", "college", "university", "school", "education"],
    "other": ["community"],
}


def _nominatim_relevant(category, item):
    haystack = " ".join([
        str(item.get("name") or ""), str(item.get("classpath") or ""),
        str(item.get("class") or ""), str(item.get("type") or ""),
        str(item.get("display_name") or ""),
    ]).lower()
    return any(stem in haystack for stem in NOMINATIM_RELEVANCE.get(category, []))


# HRSA Health Center Program service-delivery sites (daily-refreshed CSV,
# 18k+ sites) — imported on demand via `flask import-hrsa` or
# scripts/import_hrsa.py so every US ZIP has nearby free/low-cost clinics.
HRSA_CSV_URL = (
    "https://data.hrsa.gov/DataDownload/DD_Files/"
    "Health_Center_Service_Delivery_and_LookAlike_Sites.csv"
)
HRSA_SOURCE_PAGE = "https://data.hrsa.gov/topics/health-centers"
HRSA_TAG = "hrsa-health-centers-import"

STATE_TIMEZONES = {
    **{s: "America/Los_Angeles" for s in ("CA", "WA", "OR", "NV")},
    **{s: "America/Denver" for s in ("MT", "WY", "CO", "NM", "UT")},
    "AZ": "America/Phoenix",
    "ID": "America/Boise",
    **{s: "America/Chicago" for s in (
        "ND", "SD", "NE", "KS", "OK", "TX", "MN", "IA", "MO", "AR", "LA",
        "WI", "IL", "MS", "AL")},
    **{s: "America/New_York" for s in (
        "ME", "NH", "VT", "MA", "RI", "CT", "NY", "NJ", "PA", "DE", "MD",
        "VA", "WV", "OH", "MI", "IN", "KY", "TN", "NC", "SC", "GA", "FL",
        "DC")},
    "AK": "America/Anchorage",
    "HI": "Pacific/Honolulu",
    "PR": "America/Puerto_Rico",
    "GU": "Pacific/Guam",
    "VI": "America/St_Thomas",
    "AS": "Pacific/Pago_Pago",
    "MP": "Pacific/Saipan",
}

# Nominatim returns full state names in addressdetails; map them back to USPS codes.
STATE_NAME_TO_ABBR = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR",
    "California": "CA", "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE",
    "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI",
    "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY",
    "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT",
    "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY", "Puerto Rico": "PR", "Guam": "GU",
    "American Samoa": "AS", "Northern Mariana Islands": "MP",
    "Virgin Islands": "VI", "U.S. Virgin Islands": "VI",
}


SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    organization  TEXT NOT NULL DEFAULT '',
    category      TEXT NOT NULL CHECK (category IN
                  ('food','shelter','healthcare','employment','digital','education','other')),
    description   TEXT NOT NULL DEFAULT '',
    address       TEXT NOT NULL DEFAULT '',
    city          TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL DEFAULT '',
    zip_code      TEXT NOT NULL DEFAULT '',
    phone         TEXT NOT NULL DEFAULT '',
    website       TEXT NOT NULL DEFAULT '',
    email         TEXT NOT NULL DEFAULT '',
    service_type  TEXT NOT NULL DEFAULT 'in-person'
                  CHECK (service_type IN ('in-person','online','phone','hybrid')),
    hours_text    TEXT NOT NULL DEFAULT '',
    hours_json    TEXT,
    timezone      TEXT NOT NULL DEFAULT 'America/Los_Angeles',
    latitude      REAL,
    longitude     REAL,
    tags          TEXT NOT NULL DEFAULT '',
    languages     TEXT NOT NULL DEFAULT '',
    eligibility   TEXT NOT NULL DEFAULT '',
    cost          TEXT NOT NULL DEFAULT 'Free',
    source_name   TEXT NOT NULL DEFAULT '',
    source_url    TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'approved'
                  CHECK (status IN ('approved','pending','rejected')),
    submitter_contact TEXT NOT NULL DEFAULT '',
    source_type   TEXT NOT NULL DEFAULT 'curated'
                  CHECK (source_type IN ('curated','osm-live')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_resources_status_category
    ON resources (status, category);
CREATE INDEX IF NOT EXISTS idx_resources_state ON resources (state);
CREATE TABLE IF NOT EXISTS live_cache (
    cache_key   TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    provider    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS harvester_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        db_path = current_app.config["DATABASE_PATH"]
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def init_db(seed=True):
    db = get_db()
    db.executescript(SCHEMA)
    existing_cols = [r[1] for r in db.execute("PRAGMA table_info(resources)")]
    if "source_type" not in existing_cols:
        db.execute(
            "ALTER TABLE resources ADD COLUMN source_type TEXT NOT NULL DEFAULT 'curated'"
        )
    db.commit()
    count = db.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
    if seed and count == 0 and SEED_PATH.exists():
        seed_from_file()
    return db


def seed_from_file(path=SEED_PATH):
    """Load curated real-world seed data. Idempotent-ish: callers check emptiness first."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    db = get_db()
    cols = [
        "name", "organization", "category", "description", "address", "city",
        "state", "zip_code", "phone", "website", "email", "service_type",
        "hours_text", "hours_json", "timezone", "latitude", "longitude",
        "tags", "languages", "eligibility", "cost", "source_name", "source_url",
        "status",
    ]
    placeholders = ", ".join("?" for _ in cols)
    sql = f"INSERT INTO resources ({', '.join(cols)}) VALUES ({placeholders})"
    rows = []
    for item in data:
        row = []
        for col in cols:
            val = item.get(col, "")
            if col == "hours_json" and isinstance(val, (dict, list)):
                val = json.dumps(val)
            row.append(val)
        rows.append(tuple(row))
    db.executemany(sql, rows)
    db.commit()
    return len(rows)


# --------------------------------------------------------------------------
# Pure helpers (unit-testable)
# --------------------------------------------------------------------------
def haversine_mi(lat1, lon1, lat2, lon2):
    """Great-circle distance in miles."""
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


_DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def is_open_now(resource, now=None):
    """True/False if structured hours are known, else None (unknown)."""
    raw = resource.get("hours_json")
    if not raw:
        return None
    try:
        hours = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    tz_name = resource.get("timezone") or "America/Los_Angeles"
    if now is None:
        now = datetime.now(ZoneInfo(tz_name)) if ZoneInfo else datetime.now()
    today = _DAY_KEYS[now.weekday()]
    window = hours.get(today)
    if not window:
        return False
    try:
        start_s, end_s = window
        start = datetime.strptime(start_s, "%H:%M").replace(
            year=now.year, month=now.month, day=now.day
        )
        end = datetime.strptime(end_s, "%H:%M").replace(
            year=now.year, month=now.month, day=now.day
        )
    except (ValueError, TypeError):
        return None
    current = now.replace(tzinfo=None)
    if end_s in ("23:59", "24:00"):  # 24/7 places
        return current >= start
    return start <= current <= end


_zip_cache = {}


def geocode_zip(zip_code):
    """ZIP -> (lat, lon, label) or None. Live lookup first, static fallback second."""
    zip_code = (zip_code or "").strip()
    if not (zip_code.isdigit() and len(zip_code) == 5):
        return None
    if zip_code in _zip_cache:
        return _zip_cache[zip_code]
    result = None
    try:
        req = urllib.request.Request(
            f"https://api.zippopotam.us/us/{zip_code}",
            headers={"User-Agent": "community-resource-finder/1.0"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        place = payload["places"][0]
        result = (
            float(place["latitude"]),
            float(place["longitude"]),
            f"{place['place name']}, "
            f"{place.get('state abbreviation') or payload.get('state abbreviation') or ''} "
            f"{zip_code}".replace("  ", " "),
        )
    except Exception:
        if zip_code in ZIP_CENTROIDS:
            lat, lon = ZIP_CENTROIDS[zip_code]
            result = (lat, lon, f"ZIP {zip_code}")
    _zip_cache[zip_code] = result
    return result


# --------------------------------------------------------------------------
# Live nationwide search (OpenStreetMap Overpass, Nominatim fallback)
# --------------------------------------------------------------------------
def _live_cache_key(lat, lon, radius_mi, categories, q):
    raw = "|".join([
        f"{round(lat, 2)}", f"{round(lon, 2)}", f"{round(radius_mi, 1)}",
        ",".join(sorted(categories)), (q or "").lower().strip(),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_get(key):
    try:
        ttl_hours = float(current_app.config.get("LIVE_CACHE_TTL_HOURS", 24))
    except Exception:
        ttl_hours = 24
    row = get_db().execute(
        "SELECT payload, provider, created_at FROM live_cache WHERE cache_key=?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    try:
        created = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        age_hours = (datetime.now(timezone.utc) - created).total_seconds() / 3600
    except Exception:
        age_hours = 999
    if age_hours > ttl_hours:
        return None
    try:
        return json.loads(row["payload"]), row["provider"]
    except Exception:
        return None


def _cache_put(key, resources, provider):
    get_db().execute(
        "INSERT OR REPLACE INTO live_cache (cache_key, payload, provider, created_at) "
        "VALUES (?, ?, ?, datetime('now'))",
        (key, json.dumps(resources), provider),
    )
    get_db().commit()


def _matches_query(resource, q):
    if not q:
        return True
    haystack = " ".join([
        str(resource.get("name") or ""), str(resource.get("organization") or ""),
        str(resource.get("description") or ""), str(resource.get("city") or ""),
        str(resource.get("tags") or ""), str(resource.get("address") or ""),
    ]).lower()
    return all(token in haystack for token in q.lower().split())


def _first_tag(tags, *keys):
    for k in keys:
        if tags.get(k):
            return tags[k].strip()
    return ""


def _osm_resource(category, live_id, name, tags, lat, lon, provider, source_url):
    meta = CATEGORIES[category]
    street = " ".join(
        x for x in [tags.get("addr:housenumber", ""), tags.get("addr:street", "")] if x
    ).strip()
    phone = _first_tag(tags, "contact:phone", "phone", "contact:mobile")
    website = _first_tag(tags, "contact:website", "website", "url")
    operator = _first_tag(tags, "operator", "brand")
    tag_values = [v for k, v in tags.items() if k in ("amenity", "healthcare",
                                                     "social_facility", "office")]
    return {
        "id": None,
        "live_id": live_id,
        "name": name or operator or f"{meta['label']} (OpenStreetMap)",
        "organization": operator,
        "category": category,
        "category_label": meta["label"],
        "category_icon": meta["icon"],
        "description": (
            f"{meta['label']} found in live nationwide OpenStreetMap results. "
            "Details come from community map data and are not verified by us — "
            "call ahead to confirm services, hours, and whether it's free."
        ),
        "address": street,
        "city": tags.get("addr:city", ""),
        "state": STATE_NAME_TO_ABBR.get(
            (tags.get("addr:state", "") or "").title(),
            (tags.get("addr:state", "") or "").upper(),
        ),
        "zip_code": tags.get("addr:postcode", ""),
        "phone": phone,
        "website": website,
        "email": "",
        "service_type": "in-person",
        "hours_text": tags.get("opening_hours", ""),
        "hours_json": None,
        "timezone": "",
        "latitude": lat,
        "longitude": lon,
        "tags": ", ".join(["live-nationwide", provider] + tag_values),
        "tags_list": ["🌐 Live nationwide"] + tag_values,
        "languages": "",
        "languages_list": [],
        "eligibility": "",
        "cost": "Not verified — call to confirm",
        "source_name": "OpenStreetMap (live search)",
        "source_url": source_url,
        "source_type": "osm-live",
        "open_now": None,
        "distance_mi": None,
    }


def build_overpass_query(lat, lon, radius_m, categories):
    selectors = []
    seen = set()
    for cat in CATEGORIES:  # canonical order; first category wins per selector
        if cat not in categories:
            continue
        for key, val in OSM_CATEGORY_SELECTORS[cat]:
            if (key, val) in seen:
                continue
            seen.add((key, val))
            selectors.append(f'nwr["{key}"="{val}"](around:{int(radius_m)},{lat},{lon});')
    body = "\n".join(selectors)
    return f"[out:json][timeout:25];\n(\n{body}\n);\nout center tags 400;"


def overpass_fetch(query):
    """POST one Overpass QL query; try each configured endpoint. Raises on total failure."""
    endpoints = [e.strip() for e in os.environ.get(
        "OVERPASS_ENDPOINTS", ",".join(DEFAULT_OVERPASS_ENDPOINTS)).split(",") if e.strip()]
    timeout = int(os.environ.get("OVERPASS_TIMEOUT", "20"))
    errors = []
    for endpoint in endpoints:
        try:
            data = urllib.parse.urlencode({"data": query}).encode("utf-8")
            req = urllib.request.Request(
                endpoint, data=data,
                headers={"User-Agent": "community-resource-finder/1.0 (nationwide live search)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # 429s/timeouts on public instances are common
            errors.append(f"{endpoint}: {exc}")
    raise RuntimeError("; ".join(errors) or "all Overpass endpoints failed")


def nominatim_fetch(params):
    """One Nominatim search request (respect its 1 req/s policy in callers)."""
    params = {**params, "format": "jsonv2", "addressdetails": 1, "extratags": 1}
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"User-Agent": os.environ.get(
            "NOMINATIM_USER_AGENT", "community-resource-finder/1.0 (nationwide live search)")}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _nominatim_resource(category, item, provider="nominatim"):
    tags = dict(item.get("extratags") or {})
    addr = item.get("address") or {}
    tags.setdefault("operator", tags.get("operator", ""))
    tags["addr:city"] = addr.get("city") or addr.get("town") or addr.get("village") or ""
    tags["addr:state"] = addr.get("state", "")
    tags["addr:postcode"] = addr.get("postcode", "")
    tags["addr:street"] = addr.get("road", "")
    tags["addr:housenumber"] = addr.get("house_number", "")
    osm_type, osm_id = item.get("osm_type"), item.get("osm_id")
    source_url = (
        f"https://www.openstreetmap.org/{osm_type}/{osm_id}" if osm_type and osm_id else ""
    )
    return _osm_resource(
        category,
        f"nominatim-{item.get('place_id') or osm_id}",
        item.get("name") or (item.get("display_name") or "").split(",")[0],
        tags,
        float(item["lat"]), float(item["lon"]),
        provider, source_url,
    )


def fetch_live_resources(lat, lon, radius_mi, categories):
    """Live nationwide results around a point.

    Returns (resources, provider, error). Never raises: on total live failure
    returns ([], "", message) so the API can serve curated results alone.
    Successful results (even empty) are cached in SQLite for LIVE_CACHE_TTL_HOURS.
    """
    categories = [c for c in CATEGORIES if c in categories] or list(CATEGORIES)
    live_radius = min(float(radius_mi or 25), LIVE_RADIUS_CAP_MI)
    key = _live_cache_key(lat, lon, live_radius, categories, "")
    cached = _cache_get(key)
    if cached is not None:
        return cached[0], cached[1], None

    # --- primary: one combined Overpass query ---
    try:
        query = build_overpass_query(lat, lon, live_radius * 1609.34, categories)
        payload = overpass_fetch(query)
        selector_to_category = {}
        for cat in categories:
            for sel in OSM_CATEGORY_SELECTORS[cat]:
                selector_to_category.setdefault(sel, cat)
        results, seen_ids = [], set()
        for el in payload.get("elements", []):
            tags = el.get("tags", {})
            if not tags.get("name"):
                continue
            cat = next(
                (selector_to_category[(k, v)] for (k, v) in selector_to_category
                 if tags.get(k) == v),
                None,
            )
            if not cat:
                continue
            elat = el.get("lat") or (el.get("center") or {}).get("lat")
            elon = el.get("lon") or (el.get("center") or {}).get("lon")
            if elat is None or elon is None:
                continue
            live_id = f"{el.get('type')}-{el.get('id')}"
            if live_id in seen_ids:
                continue
            seen_ids.add(live_id)
            results.append(_osm_resource(
                cat, live_id, tags.get("name"), tags, float(elat), float(elon),
                "overpass", f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
            ))
        _cache_put(key, results, "overpass (OpenStreetMap)")
        return results, "overpass (OpenStreetMap)", None
    except Exception as op_exc:
        overpass_error = str(op_exc)

    # --- fallback: Nominatim keyword searches per category (1 req/s politeness) ---
    results, seen_ids, requests_made = [], set(), 0
    delta_lat = live_radius / 69.0
    delta_lon = live_radius / max(69.0 * math.cos(math.radians(lat)), 20.0)
    viewbox = f"{lon - delta_lon},{lat - delta_lat},{lon + delta_lon},{lat + delta_lat}"
    for cat in categories:
        for qtext in NOMINATIM_QUERIES[cat]:
            if requests_made:
                time.sleep(1.05)
            requests_made += 1
            try:
                items = nominatim_fetch({
                    "q": qtext, "viewbox": viewbox, "bounded": 1, "limit": 15,
                })
            except Exception:
                continue
            for item in items:
                if not _nominatim_relevant(cat, item):
                    continue
                try:
                    r = _nominatim_resource(cat, item)
                except Exception:
                    continue
                if r["live_id"] in seen_ids:
                    continue
                seen_ids.add(r["live_id"])
                results.append(r)
    if results:
        _cache_put(key, results, "nominatim (OpenStreetMap)")
        return results, "nominatim (OpenStreetMap)", None
    return [], "", f"Live nationwide search is temporarily unavailable ({overpass_error}). Showing verified listings only."


def _names_similar(a, b):
    a, b = (a or "").lower(), (b or "").lower()
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    ta, tb = set(a.split()), set(b.split())
    return bool(ta and tb) and len(ta & tb) / max(len(ta), len(tb)) >= 0.6


def dedupe_live_against_curated(curated, live):
    """Drop live rows that duplicate a curated/DB row (or an earlier live row —
    providers sometimes return the same place as both a node and a way)."""
    kept = []
    for r in live:
        duplicate = False
        for c in list(curated) + kept:
            if c.get("latitude") is None or r.get("latitude") is None:
                continue
            dist = haversine_mi(float(c["latitude"]), float(c["longitude"]),
                                float(r["latitude"]), float(r["longitude"]))
            if dist <= 0.15 and _names_similar(c["name"], r["name"]):
                duplicate = True
                break
        if not duplicate:
            kept.append(r)
    return kept


# --------------------------------------------------------------------------
# HRSA nationwide health-center importer (18k+ free/low-cost clinic sites)
# --------------------------------------------------------------------------
def parse_hrsa_row(row):
    """Map one HRSA CSV row -> resource dict, or None if not importable."""
    def g(*names):
        for n in names:
            v = (row.get(n) or "").strip()
            if v:
                return v
        return ""

    status = g("Site Status Description")
    if status and status.lower() != "active":
        return None
    name = g("Site Name")
    lat_s, lon_s = g("Geocoding Artifact Address Primary Y Coordinate"), \
        g("Geocoding Artifact Address Primary X Coordinate")
    if not name or not lat_s or not lon_s:
        return None
    try:
        lat, lon = float(lat_s), float(lon_s)
    except ValueError:
        return None
    state = g("Site State Abbreviation").upper()
    website = g("Site Web Address")
    if website and not website.startswith(("http://", "https://")):
        website = "https://" + website
    org = g("Health Center Name")
    if org == org.upper():
        org = org.title()
    hours_bits = []
    if g("Operating Hours per Week"):
        hours_bits.append(f"{g('Operating Hours per Week')} hrs/week")
    if g("Health Center Operational Schedule Description"):
        hours_bits.append(g("Health Center Operational Schedule Description"))
    if g("Health Center Operating Calendar"):
        hours_bits.append(g("Health Center Operating Calendar"))
    setting = g("Health Center Service Delivery Site Location Setting Description")
    tags = [HRSA_TAG, "hrsa", "federally qualified health center", "low-cost clinic"]
    if setting:
        tags.append(setting.lower())
    return {
        "name": name,
        "organization": org or "HRSA-funded health center",
        "category": "healthcare",
        "description": (
            "HRSA-funded health center site providing comprehensive primary care "
            "for people in this community — including people without insurance "
            "(sliding-scale fees based on income). Call to confirm services and hours."
        ),
        "address": g("Site Address"),
        "city": g("Site City"),
        "state": state,
        "zip_code": g("Site Postal Code")[:5],
        "phone": g("Site Telephone Number"),
        "website": website,
        "email": "",
        "service_type": "in-person",
        "hours_text": " · ".join(hours_bits),
        "hours_json": None,
        "timezone": STATE_TIMEZONES.get(state, "America/New_York"),
        "latitude": lat,
        "longitude": lon,
        "tags": ", ".join(tags),
        "languages": "",
        "eligibility": "Open to all; sliding-scale fees based on income — no one turned away for inability to pay.",
        "cost": "Sliding scale — no one turned away for inability to pay",
        "source_name": "HRSA Health Center Service Delivery Sites dataset",
        "source_url": HRSA_SOURCE_PAGE,
        "status": "approved",
    }


def import_hrsa_rows(db, rows):
    """Replace all previous HRSA imports with parsed rows. Returns imported count."""
    parsed = [p for p in (parse_hrsa_row(r) for r in rows) if p]
    db.execute("DELETE FROM resources WHERE tags LIKE ?", (f"%{HRSA_TAG}%",))
    cols = list(parsed[0].keys()) if parsed else []
    if cols:
        placeholders = ", ".join("?" for _ in cols)
        db.executemany(
            f"INSERT INTO resources ({', '.join(cols)}) VALUES ({placeholders})",
            [tuple(p[c] for c in cols) for p in parsed],
        )
    db.commit()
    return len(parsed)


def download_hrsa_rows(url=None):
    url = url or os.environ.get("HRSA_CSV_URL", HRSA_CSV_URL)
    req = urllib.request.Request(
        url, headers={"User-Agent": "community-resource-finder/1.0 (HRSA import)"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        text = resp.read().decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    return [
        {(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
        for row in reader
    ]


def row_to_dict(row):
    d = dict(row)
    d["source_type"] = d.get("source_type") or "curated"  # curated | osm-live (harvested)
    d["live_id"] = None
    d["tags_list"] = [t.strip() for t in (d.get("tags") or "").split(",") if t.strip()]
    d["languages_list"] = [
        t.strip() for t in (d.get("languages") or "").split(",") if t.strip()
    ]
    d["open_now"] = is_open_now(d)
    d["category_label"] = CATEGORIES.get(d["category"], {}).get("label", d["category"])
    d["category_icon"] = CATEGORIES.get(d["category"], {}).get("icon", "📍")
    # Human readable hours straight from structured data when text is thin
    if d.get("hours_json") and not d.get("hours_text"):
        try:
            parsed = json.loads(d["hours_json"])
            d["hours_text"] = ", ".join(
                f"{day.upper()} {v[0]}–{v[1]}" for day, v in parsed.items() if v
            )
        except Exception:
            pass
    return d


def _truthy(value):
    return str(value).lower() in ("1", "true", "yes", "on")


def _float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Constant harvesting: background thread sweeping locations x all categories
# --------------------------------------------------------------------------
# A daemon thread continuously (a) refreshes the HRSA clinic dataset daily and
# (b) sweeps US anchor locations, querying live OpenStreetMap sources for
# EVERY category around each location and inserting new finds into SQLite.
# The web UI polls /api/resources, so harvested resources appear in the list
# and on the map without anyone searching. A file lock elects a single leader
# if multiple app workers/replicas start the thread.
HARVEST_LOCATIONS = [
    ("Azusa, CA", 34.134, -117.908), ("Los Angeles, CA", 34.052, -118.243),
    ("San Diego, CA", 32.715, -117.161), ("San Francisco, CA", 37.774, -122.419),
    ("Sacramento, CA", 38.581, -121.494), ("Fresno, CA", 36.737, -119.787),
    ("Phoenix, AZ", 33.448, -112.074), ("Tucson, AZ", 32.222, -110.974),
    ("Las Vegas, NV", 36.169, -115.139), ("Reno, NV", 39.529, -119.813),
    ("Salt Lake City, UT", 40.760, -111.891), ("Denver, CO", 39.739, -104.990),
    ("Albuquerque, NM", 35.084, -106.650), ("Boise, ID", 43.615, -116.202),
    ("Seattle, WA", 47.606, -122.332), ("Portland, OR", 45.515, -122.678),
    ("Billings, MT", 45.783, -108.500), ("Cheyenne, WY", 41.140, -104.820),
    ("Fargo, ND", 46.877, -96.790), ("Sioux Falls, SD", 43.544, -96.731),
    ("Omaha, NE", 41.256, -95.934), ("Wichita, KS", 37.692, -97.337),
    ("Oklahoma City, OK", 35.467, -97.516), ("Dallas, TX", 32.776, -96.797),
    ("Houston, TX", 29.760, -95.369), ("San Antonio, TX", 29.424, -98.494),
    ("Austin, TX", 30.267, -97.743), ("Little Rock, AR", 34.746, -92.289),
    ("Jackson, MS", 32.298, -90.184), ("New Orleans, LA", 29.951, -90.071),
    ("Birmingham, AL", 33.520, -86.802), ("Montgomery, AL", 32.379, -86.300),
    ("Atlanta, GA", 33.749, -84.388), ("Nashville, TN", 36.162, -86.781),
    ("Memphis, TN", 35.149, -90.049), ("Louisville, KY", 38.252, -85.758),
    ("Indianapolis, IN", 39.768, -86.158), ("Columbus, OH", 39.961, -83.000),
    ("Cincinnati, OH", 39.103, -84.512), ("Detroit, MI", 42.331, -83.045),
    ("Grand Rapids, MI", 42.963, -85.668), ("Chicago, IL", 41.878, -87.629),
    ("Milwaukee, WI", 43.038, -87.906), ("Minneapolis, MN", 44.977, -93.265),
    ("St. Louis, MO", 38.627, -90.199), ("Kansas City, MO", 39.099, -94.578),
    ("Des Moines, IA", 41.586, -93.625), ("Charlotte, NC", 35.227, -80.843),
    ("Raleigh, NC", 35.779, -78.638), ("Charleston, SC", 32.776, -79.931),
    ("Columbia, SC", 34.000, -81.034), ("Richmond, VA", 37.540, -77.436),
    ("Norfolk, VA", 36.850, -76.285), ("Washington, DC", 38.907, -77.036),
    ("Baltimore, MD", 39.290, -76.612), ("Philadelphia, PA", 39.952, -75.165),
    ("Pittsburgh, PA", 40.440, -79.995), ("New York, NY", 40.712, -74.006),
    ("Boston, MA", 42.360, -71.058), ("Providence, RI", 41.824, -71.412),
    ("Hartford, CT", 41.765, -72.673), ("Portland, ME", 43.659, -70.256),
    ("Burlington, VT", 44.475, -73.212), ("Honolulu, HI", 21.309, -157.858),
    ("Anchorage, AK", 61.218, -149.900),
]


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _balanced_by_category(resources, categories=CATEGORIES):
    """Round-robin interleave so every category is represented first.

    Preserves the incoming order (distance or name) within each category.
    Keeps a keyword-less ZIP/default listing from being swamped by the 18k
    HRSA clinics when the finder is really about ALL kinds of help.
    """
    grouped = {c: [] for c in categories}
    other = []
    for r in resources:
        (grouped[r["category"]] if r["category"] in grouped else other).append(r)
    out, idx = [], 0
    while len(out) < len(resources):
        progressed = False
        for cat in categories:
            if idx < len(grouped[cat]):
                out.append(grouped[cat][idx])
                progressed = True
        idx += 1
        if not progressed:
            break
    out.extend(other)
    return out


def _harvester_state_get(db, key, default=""):
    row = db.execute(
        "SELECT value FROM harvester_state WHERE key=?", (key,)
    ).fetchone()
    return row[0] if row else default


def _harvester_state_set(db, key, value):
    db.execute(
        "INSERT INTO harvester_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def _harvester_info(db):
    try:
        data = {r[0]: r[1] for r in db.execute(
            "SELECT key, value FROM harvester_state").fetchall()}
    except Exception:
        data = {}
    if not data:
        return {}

    def as_int(key):
        try:
            return int(data.get(key, "") or 0)
        except (TypeError, ValueError):
            return 0

    return {
        "last_run_at": data.get("last_run_at", ""),
        "last_location": data.get("last_location", ""),
        "last_provider": data.get("last_provider", ""),
        "last_error": data.get("last_error", ""),
        "last_hrsa_at": data.get("last_hrsa_at", ""),
        "total_harvested": as_int("total_harvested"),
        "rotation_index": as_int("rotation_index"),
        "locations_total": len(HARVEST_LOCATIONS),
    }


def _harvest_insert(db, r):
    state = (r.get("state") or "").upper()
    website = r.get("website") or ""
    if website and not website.startswith(("http://", "https://")):
        website = "https://" + website
    tags = r.get("tags") or ""
    if "auto-harvested" not in tags:
        tags = (tags + ", auto-harvested").strip(", ")
    languages = r.get("languages") or ""
    if isinstance(r.get("languages_list"), list) and r["languages_list"]:
        languages = ", ".join(r["languages_list"])
    db.execute(
        """INSERT INTO resources
           (name, organization, category, description, address, city, state,
            zip_code, phone, website, service_type, hours_text, latitude,
            longitude, tags, languages, eligibility, cost, timezone,
            source_name, source_url, source_type, status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'osm-live', 'approved')""",
        (
            r.get("name") or "Unnamed resource",
            r.get("organization") or "",
            r["category"],
            r.get("description") or "",
            r.get("address") or "",
            r.get("city") or "",
            state,
            r.get("zip_code") or "",
            r.get("phone") or "",
            website,
            r.get("service_type") or "in-person",
            r.get("hours_text") or "",
            r.get("latitude"),
            r.get("longitude"),
            tags,
            languages,
            r.get("eligibility") or "",
            r.get("cost") or "Not verified — call to confirm",
            r.get("timezone") or STATE_TIMEZONES.get(state, "America/New_York"),
            r.get("source_name") or "OpenStreetMap (live search)",
            r.get("source_url") or "",
        ),
    )


def harvest_one_location(flask_app, index):
    """Harvest all categories around one anchor location. Returns (inserted, label)."""
    label, lat, lon = HARVEST_LOCATIONS[index % len(HARVEST_LOCATIONS)]
    inserted = 0
    with flask_app.app_context():
        db = get_db()
        radius = float(current_app.config.get("HARVEST_RADIUS_MI", 25))
        live, provider, error = fetch_live_resources(
            lat, lon, radius, list(CATEGORIES)
        )
        existing_urls = {
            row[0]
            for row in db.execute(
                "SELECT source_url FROM resources "
                "WHERE source_url LIKE 'https://www.openstreetmap.org/%'"
            ).fetchall()
        }
        for r in live:
            url = r.get("source_url") or ""
            if url and url in existing_urls:
                continue
            duplicate = False
            if r.get("latitude") is not None and r.get("longitude") is not None:
                for row in db.execute(
                    "SELECT name, latitude, longitude FROM resources "
                    "WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?",
                    (lat - 0.05, lat + 0.05, lon - 0.07, lon + 0.07),
                ).fetchall():
                    if haversine_mi(
                        float(row["latitude"]), float(row["longitude"]),
                        float(r["latitude"]), float(r["longitude"]),
                    ) <= 0.15 and _names_similar(row["name"], r["name"]):
                        duplicate = True
                        break
            if duplicate:
                continue
            _harvest_insert(db, r)
            inserted += 1
            if url:
                existing_urls.add(url)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        _harvester_state_set(db, "rotation_index", index + 1)
        _harvester_state_set(db, "last_run_at", now)
        _harvester_state_set(db, "last_location", label)
        _harvester_state_set(db, "last_provider", provider or "")
        _harvester_state_set(db, "last_error", error or "")
        try:
            total = int(_harvester_state_get(db, "total_harvested", "0") or 0)
        except (TypeError, ValueError):
            total = 0
        _harvester_state_set(db, "total_harvested", total + inserted)
        db.commit()
    return inserted, label


def _maybe_refresh_hrsa(flask_app):
    """Re-import HRSA's nationwide clinic dataset if it is stale (>24h)."""
    refresh_hours = float(flask_app.config.get("HRSA_REFRESH_HOURS", 24))
    with flask_app.app_context():
        db = get_db()
        last = _harvester_state_get(db, "last_hrsa_at", "")
        if last:
            try:
                created = datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc
                )
                age_h = (datetime.now(timezone.utc) - created).total_seconds() / 3600
                if age_h < refresh_hours:
                    return False
            except Exception:
                pass
        rows = download_hrsa_rows()
        import_hrsa_rows(db, rows)
        _harvester_state_set(
            db, "last_hrsa_at",
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
        db.commit()
    return True


_harvester_lock_fd = None


def _acquire_harvester_lock(flask_app):
    """Single-leader lock so multi-worker deployments harvest only once."""
    global _harvester_lock_fd
    try:
        import fcntl
    except ImportError:
        return True  # non-Unix: assume single process
    try:
        lock_path = str(Path(flask_app.config["DATABASE_PATH"]).expanduser()) + ".harvester.lock"
        Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _harvester_lock_fd = fd
        return True
    except Exception:
        return False


def _harvester_loop(flask_app):
    if not _acquire_harvester_lock(flask_app):
        return  # another worker/process is the harvest leader
    time.sleep(max(0, int(flask_app.config.get("HARVEST_INITIAL_DELAY_SECONDS", 5))))
    while True:
        try:
            _maybe_refresh_hrsa(flask_app)
            with flask_app.app_context():
                try:
                    start = int(_harvester_state_get(get_db(), "rotation_index", "0") or 0)
                except (TypeError, ValueError):
                    start = 0
            per_cycle = max(1, int(flask_app.config.get("HARVEST_LOCATIONS_PER_CYCLE", 2)))
            for offset in range(per_cycle):
                harvest_one_location(flask_app, start + offset)
        except Exception as exc:  # never let the harvester die silently
            try:
                with flask_app.app_context():
                    db = get_db()
                    _harvester_state_set(db, "last_error", str(exc)[:300])
                    _harvester_state_set(
                        db, "last_run_at",
                        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    db.commit()
            except Exception:
                pass
        time.sleep(max(10, int(flask_app.config.get("HARVEST_INTERVAL_SECONDS", 60))))


def start_harvester(flask_app):
    if flask_app.config.get("_HARVESTER_STARTED"):
        return None
    flask_app.config["_HARVESTER_STARTED"] = True
    thread = threading.Thread(
        target=_harvester_loop, args=(flask_app,), daemon=True, name="resource-harvester"
    )
    thread.start()
    flask_app.config["_HARVESTER_THREAD"] = thread
    return thread


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------
def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-change-me-in-production"),
        DATABASE_PATH=os.environ.get(
            "DATABASE_PATH", str(BASE_DIR / "data" / "resources.db")
        ),
        ADMIN_TOKEN=os.environ.get("ADMIN_TOKEN", ""),  # empty = dev mode, admin open
        LIVE_CACHE_TTL_HOURS=float(os.environ.get("LIVE_CACHE_TTL_HOURS", "24") or 24),
        HARVESTER_ENABLED=_truthy(os.environ.get("HARVESTER_ENABLED", "1")),
        HARVEST_INTERVAL_SECONDS=_env_int("HARVEST_INTERVAL_SECONDS", 60),
        HARVEST_LOCATIONS_PER_CYCLE=_env_int("HARVEST_LOCATIONS_PER_CYCLE", 2),
        HARVEST_RADIUS_MI=_env_float("HARVEST_RADIUS_MI", 25.0),
        HARVEST_INITIAL_DELAY_SECONDS=_env_int("HARVEST_INITIAL_DELAY_SECONDS", 5),
        HRSA_REFRESH_HOURS=_env_float("HRSA_REFRESH_HOURS", 24.0),
    )
    if test_config:
        app.config.update(test_config)

    @app.teardown_appcontext
    def close_db(exc=None):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    # ---- pages -----------------------------------------------------------
    @app.route("/")
    def index():
        db = get_db()
        states = [
            r[0]
            for r in db.execute(
                "SELECT DISTINCT state FROM resources "
                "WHERE status='approved' AND state != '' ORDER BY state"
            ).fetchall()
        ]
        total = db.execute(
            "SELECT COUNT(*) FROM resources WHERE status='approved'"
        ).fetchone()[0]
        return render_template(
            "index.html",
            categories=CATEGORIES,
            states=states,
            total=total,
        )

    @app.route("/resource/<int:resource_id>")
    def resource_detail(resource_id):
        db = get_db()
        row = db.execute(
            "SELECT * FROM resources WHERE id=? AND status='approved'",
            (resource_id,),
        ).fetchone()
        if row is None:
            abort(404)
        return render_template("resource.html", resource=row_to_dict(row))

    @app.route("/submit", methods=["GET", "POST"])
    def submit():
        if request.method == "POST":
            # Honeypot: real humans never see/fill this field.
            if request.form.get("company_website"):
                flash("Thanks! Your suggestion was received.", "success")
                return redirect(url_for("submit"))

            def f(name):
                return (request.form.get(name) or "").strip()

            name, category = f("name"), f("category")
            city, state = f("city"), f("state").upper()
            description = f("description")
            errors = []
            if not name:
                errors.append("Organization/resource name is required.")
            if category not in CATEGORIES:
                errors.append("Please choose a category.")
            if not city:
                errors.append("City is required.")
            if not (len(state) == 2 and state.isalpha()):
                errors.append("State must be a 2-letter code (e.g. CA).")
            if not description:
                errors.append("Please describe what help this resource offers.")
            if errors:
                for e in errors:
                    flash(e, "error")
                return render_template(
                    "submit.html", categories=CATEGORIES, form=request.form
                ), 400

            lat, lon = _float_or_none(f("latitude")), _float_or_none(f("longitude"))
            if lat is None and f("zip_code"):
                geo = geocode_zip(f("zip_code"))
                if geo:
                    lat, lon = geo[0], geo[1]

            db = get_db()
            db.execute(
                """INSERT INTO resources
                   (name, organization, category, description, address, city,
                    state, zip_code, phone, website, service_type, hours_text,
                    latitude, longitude, tags, languages, eligibility,
                    timezone, source_name, source_url, status, submitter_contact)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'Community submission',?, 'pending', ?)""",
                (
                    name, f("organization"), category, description, f("address"),
                    city, state, f("zip_code"), f("phone"), f("website"),
                    f("service_type") or "in-person", f("hours_text"), lat, lon,
                    f("tags"), f("languages"), f("eligibility"),
                    f("timezone") or "America/Los_Angeles",
                    f("source_url"), f("submitter_contact"),
                ),
            )
            db.commit()
            flash(
                "Thank you! Your suggestion was saved for review. "
                "It will appear in search after a volunteer approves it.",
                "success",
            )
            return redirect(url_for("submit"))

        return render_template("submit.html", categories=CATEGORIES, form={})

    # ---- admin (moderation of community submissions) ---------------------
    def admin_authorized():
        token = app.config.get("ADMIN_TOKEN") or ""
        if not token:
            return True  # local dev only — set ADMIN_TOKEN in production
        supplied = (
            request.headers.get("X-Admin-Token")
            or request.args.get("token")
            or request.form.get("admin_token")
            or ""
        )
        return supplied == token

    @app.route("/admin")
    def admin():
        if not admin_authorized():
            abort(403)
        db = get_db()
        pending = [
            row_to_dict(r)
            for r in db.execute(
                "SELECT * FROM resources WHERE status='pending' ORDER BY created_at DESC"
            ).fetchall()
        ]
        recent = [
            row_to_dict(r)
            for r in db.execute(
                "SELECT * FROM resources WHERE status='approved' "
                "ORDER BY id DESC LIMIT 15"
            ).fetchall()
        ]
        return render_template(
            "admin.html", pending=pending, recent=recent,
            dev_open=not bool(app.config.get("ADMIN_TOKEN")),
        )

    @app.route("/admin/<int:resource_id>/<action>", methods=["POST"])
    def admin_action(resource_id, action):
        if not admin_authorized():
            abort(403)
        if action not in ("approve", "reject"):
            abort(404)
        db = get_db()
        db.execute(
            "UPDATE resources SET status=? WHERE id=?",
            ("approved" if action == "approve" else "rejected", resource_id),
        )
        db.commit()
        flash(f"Resource #{resource_id} {action}d.", "success")
        token = request.form.get("admin_token") or request.args.get("token") or ""
        return redirect(url_for("admin", token=token) if token else url_for("admin"))

    # ---- JSON API ---------------------------------------------------------
    @app.route("/api/categories")
    def api_categories():
        db = get_db()
        counts = {
            r[0]: r[1]
            for r in db.execute(
                "SELECT category, COUNT(*) FROM resources "
                "WHERE status='approved' GROUP BY category"
            ).fetchall()
        }
        return jsonify(
            {
                key: {**meta, "count": counts.get(key, 0)}
                for key, meta in CATEGORIES.items()
            }
        )

    @app.route("/api/stats")
    def api_stats():
        db = get_db()
        total = db.execute(
            "SELECT COUNT(*) FROM resources WHERE status='approved'"
        ).fetchone()[0]
        by_cat = {
            r[0]: r[1]
            for r in db.execute(
                "SELECT category, COUNT(*) FROM resources WHERE status='approved' "
                "GROUP BY category"
            ).fetchall()
        }
        states = db.execute(
            "SELECT COUNT(DISTINCT state) FROM resources WHERE status='approved'"
        ).fetchone()[0]
        return jsonify({"total_resources": total, "by_category": by_cat, "states": states, "harvester": _harvester_info(db)})

    @app.route("/api/resources")
    def api_resources():
        db = get_db()
        q = (request.args.get("q") or "").strip()
        cats = [c.strip() for c in (request.args.get("category") or "").split(",") if c.strip()]
        cats = [c for c in cats if c in CATEGORIES]
        state = (request.args.get("state") or "").strip().upper()
        open_now_only = _truthy(request.args.get("open_now", ""))
        include_live = _truthy(request.args.get("include_live", ""))
        limit = min(max(int(request.args.get("limit", 100) or 100), 1), 500)

        lat = _float_or_none(request.args.get("lat"))
        lon = _float_or_none(request.args.get("lon"))
        radius = _float_or_none(request.args.get("radius"))
        center_label = None

        zip_code = (request.args.get("zip") or "").strip()
        if zip_code and lat is None:
            geo = geocode_zip(zip_code)
            if geo is None:
                return (
                    jsonify(
                        {
                            "error": f"Couldn't locate ZIP {zip_code}. "
                            "Try browser location, or search by city/state.",
                            "count": 0,
                            "resources": [],
                        }
                    ),
                    400,
                )
            lat, lon, center_label = geo
            if radius is None:
                radius = 25.0
        if radius is None and lat is not None:
            radius = 25.0

        sql = "SELECT * FROM resources WHERE status='approved'"
        params = []
        if cats:
            sql += f" AND category IN ({', '.join('?' for _ in cats)})"
            params += cats
        if state:
            sql += " AND state = ?"
            params.append(state)
        if q:
            like = f"%{q}%"
            sql += (
                " AND (name LIKE ? OR organization LIKE ? OR description LIKE ? "
                "OR city LIKE ? OR tags LIKE ?)"
            )
            params += [like] * 5
        sql += " ORDER BY name ASC"

        resources = [row_to_dict(r) for r in db.execute(sql, params).fetchall()]

        for r in resources:
            r["distance_mi"] = None
            if lat is not None and r.get("latitude") is not None and r.get("longitude") is not None:
                r["distance_mi"] = round(
                    haversine_mi(lat, lon, float(r["latitude"]), float(r["longitude"])), 1
                )

        if open_now_only:
            resources = [r for r in resources if r["open_now"] is True]

        if lat is not None and radius is not None:
            resources = [
                r for r in resources
                if r["distance_mi"] is not None and r["distance_mi"] <= radius
            ]

        # --- nationwide live search (OpenStreetMap), merged when requested ---
        live_provider, live_error, live_count = "", None, 0
        if include_live and lat is not None and lon is not None:
            live_cats = cats or list(CATEGORIES)
            try:
                live, live_provider, live_error = fetch_live_resources(
                    lat, lon, radius or 25.0, live_cats
                )
            except Exception as exc:  # fetch_live_resources shouldn't raise; belt & braces
                live, live_error = [], str(exc)
            if state:
                live = [r for r in live if not r.get("state") or r["state"] == state]
            if q:
                live = [r for r in live if _matches_query(r, q)]
            if open_now_only:
                live = []  # open-now is only known for verified hours
            for r in live:
                if r.get("latitude") is not None and r.get("longitude") is not None:
                    r["distance_mi"] = round(
                        haversine_mi(lat, lon, float(r["latitude"]), float(r["longitude"])), 1
                    )
            live = [r for r in live if r["distance_mi"] is None or r["distance_mi"] <= (radius or 25.0)]
            live = dedupe_live_against_curated(resources, live)
            live_count = len(live)
            resources = resources + live

        if lat is not None:
            resources.sort(key=lambda r: (r["distance_mi"] is None, r["distance_mi"] or 9999))
        if not cats and not q:
            # Finder-first view: every category represented (nearest or
            # alphabetical within category), instead of whichever HRSA
            # clinics happen to sort first among 18k rows.
            resources = _balanced_by_category(resources)
        resources = resources[:limit]

        payload = {"count": len(resources), "resources": resources}
        if include_live and lat is not None:
            payload["nationwide_live"] = {
                "provider": live_provider,
                "live_count": live_count,
                "error": live_error,
                "searched_radius_mi": min(radius or 25.0, LIVE_RADIUS_CAP_MI),
            }
        if lat is not None and lon is not None:
            payload["center"] = {
                "lat": lat, "lon": lon, "label": center_label or "Your location",
                "radius_mi": radius,
            }
        payload["harvester"] = _harvester_info(db)
        return jsonify(payload)

    @app.route("/api/resources/<int:resource_id>")
    def api_resource(resource_id):
        db = get_db()
        row = db.execute(
            "SELECT * FROM resources WHERE id=? AND status='approved'", (resource_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(row_to_dict(row))

    # ---- ops ---------------------------------------------------------------
    @app.route("/healthz")
    @app.route("/health")
    def health():
        try:
            db = get_db()
            count = db.execute(
                "SELECT COUNT(*) FROM resources WHERE status='approved'"
            ).fetchone()[0]
        except Exception:
            count = 0
        return jsonify({"status": "ok", "approved_resources": count})

    @app.cli.command("seed")
    def seed_command():
        """(Re)seed the database from seed_data.json — clears existing rows."""
        db = init_db(seed=False)
        db.execute("DELETE FROM resources")
        db.commit()
        n = seed_from_file()
        print(f"Seeded {n} resources.")

    @app.cli.command("import-hrsa")
    def import_hrsa_command():
        """Download HRSA's nationwide health-center CSV and (re)import all sites.

        Gives the finder free/low-cost clinic coverage for every US ZIP —
        18k+ sites. Safe to re-run: previous HRSA imports are replaced.
        Optionally re-seeds the curated 46 first with `flask seed` if you
        want a clean slate (note: `flask seed` deletes HRSA rows too).
        """
        db = init_db(seed=False)
        rows = download_hrsa_rows()
        n = import_hrsa_rows(db, rows)
        print(f"Imported {n} HRSA health center sites nationwide.")

    with app.app_context():
        init_db(seed=not app.config.get("TESTING"))

    if app.config.get("HARVESTER_ENABLED") and not app.config.get("TESTING"):
        start_harvester(app)

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
