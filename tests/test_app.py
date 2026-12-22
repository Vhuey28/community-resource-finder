"""Tests for the Community Resource Finder.

Run with:  pytest -q
Each test gets a fresh, seeded SQLite database in a tmp dir.
"""

import json

import pytest

import app as app_module


@pytest.fixture()
def client(tmp_path):
    application = app_module.create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": str(tmp_path / "test.db"),
            "SECRET_KEY": "test-secret",
            "ADMIN_TOKEN": "test-admin-token",
            "HARVESTER_ENABLED": False,
        }
    )
    # create_app skips seeding when TESTING is set — seed explicitly here.
    with application.app_context():
        app_module.init_db(seed=True)
    with application.test_client() as test_client:
        yield test_client


def test_home_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Find free help near you" in resp.data
    assert b"Food Assistance" in resp.data


def test_health(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["approved_resources"] >= 40


def test_seed_data_has_all_categories(client):
    data = client.get("/api/resources?limit=500").get_json()
    assert data["count"] >= 40
    categories = {r["category"] for r in data["resources"]}
    assert categories == {
        "food", "shelter", "healthcare", "employment", "digital", "education", "other"
    }


def test_category_filter(client):
    data = client.get("/api/resources?category=food").get_json()
    assert data["count"] >= 5
    assert all(r["category"] == "food" for r in data["resources"])


def test_keyword_search(client):
    data = client.get("/api/resources?q=Midnight%20Mission").get_json()
    assert data["count"] == 1
    assert data["resources"][0]["city"] == "Los Angeles"


def test_zip_radius_search_near_chicago_shelter(client, monkeypatch):
    # Avoid network in tests: pin the Chicago ZIP centroid.
    monkeypatch.setattr(
        app_module, "geocode_zip", lambda z: (41.867, -87.651, "Chicago, IL 60607")
    )
    data = client.get("/api/resources?zip=60607&radius=5").get_json()
    names = [r["name"] for r in data["resources"]]
    assert any("Pacific Garden Mission" in n for n in names)
    assert all(r["distance_mi"] <= 5 for r in data["resources"])


def test_geocode_zip_fallback_offline(monkeypatch):
    # Force the live lookup to fail; the built-in centroid must take over.
    def boom(*args, **kwargs):
        raise OSError("no network")

    monkeypatch.setattr(app_module.urllib.request, "urlopen", boom)
    app_module._zip_cache.clear()
    result = app_module.geocode_zip("91702")
    assert result is not None
    assert result[0] == pytest.approx(34.134)


def test_open_now_logic():
    shelter = {
        "hours_json": json.dumps({d: ["00:00", "23:59"] for d in
                                  ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}),
        "timezone": "America/Los_Angeles",
    }
    assert app_module.is_open_now(shelter) is True
    assert app_module.is_open_now({"hours_json": None}) is None


def test_resource_detail_page(client):
    listing = client.get("/api/resources?q=Azusa%20City%20Library").get_json()
    rid = listing["resources"][0]["id"]
    resp = client.get(f"/resource/{rid}")
    assert resp.status_code == 200
    assert b"Azusa City Library" in resp.data
    assert b"(626) 812-5232" in resp.data


def test_submit_creates_pending_not_public(client):
    resp = client.post(
        "/submit",
        data={
            "name": "Test Community Fridge",
            "category": "food",
            "description": "Free food fridge stocked daily by neighbors.",
            "city": "Azusa",
            "state": "CA",
            "zip_code": "91702",
            "phone": "(626) 555-0100",
            "website": "https://example.org/fridge",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    # Pending submissions must NOT be publicly searchable yet.
    data = client.get("/api/resources?q=Test%20Community%20Fridge").get_json()
    assert data["count"] == 0


def test_admin_can_approve_submission(client):
    client.post(
        "/submit",
        data={
            "name": "Test Community Fridge",
            "category": "food",
            "description": "Free food fridge stocked daily by neighbors.",
            "city": "Azusa",
            "state": "CA",
            "zip_code": "91702",
        },
    )
    # Admin queue requires the token
    assert client.get("/admin").status_code == 403
    page = client.get("/admin?token=test-admin-token")
    assert page.status_code == 200
    assert b"Test Community Fridge" in page.data

    # Find its id via the DB through the admin page form, then approve.
    import re

    match = re.search(rb"/admin/(\d+)/approve", page.data)
    assert match
    rid = match.group(1).decode()
    client.post(f"/admin/{rid}/approve?token=test-admin-token")

    data = client.get("/api/resources?q=Test%20Community%20Fridge").get_json()
    assert data["count"] == 1


def test_submit_validation(client):
    resp = client.post("/submit", data={"name": "", "category": "nope"})
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Nationwide live search (OpenStreetMap) + HRSA importer
# ---------------------------------------------------------------------------
def test_live_overpass_results_merged_and_cached(client, monkeypatch):
    calls = {"n": 0}

    def fake_overpass(query):
        calls["n"] += 1
        assert '"amenity"="library"' in query
        return {"elements": [{
            "type": "node", "id": 4242, "lat": 41.876, "lon": -87.63,
            "tags": {
                "name": "Live Test Library", "amenity": "library",
                "addr:city": "Chicago", "addr:state": "IL",
                "contact:phone": "312-555-0100",
                "opening_hours": "Mo-Fr 09:00-17:00",
            },
        }]}

    monkeypatch.setattr(app_module, "overpass_fetch", fake_overpass)
    url = "/api/resources?lat=41.867&lon=-87.651&radius=10&category=digital&include_live=1"
    data = client.get(url).get_json()
    live = [r for r in data["resources"] if r["source_type"] == "osm-live"]
    assert len(live) == 1
    assert live[0]["name"] == "Live Test Library"
    assert live[0]["phone"] == "312-555-0100"
    assert data["nationwide_live"]["provider"].startswith("overpass")
    assert data["nationwide_live"]["live_count"] == 1
    # Second identical search must come from the SQLite cache, not the network.
    client.get(url)
    assert calls["n"] == 1


def test_live_fallback_to_nominatim(client, monkeypatch):
    def boom(query):
        raise RuntimeError("429 Too Many Requests")

    def fake_nominatim(params):
        assert params["q"] == "library"
        return [{
            "place_id": 777, "osm_type": "node", "osm_id": 777,
            "lat": "41.87", "lon": "-87.64", "name": "Fallback Library",
            "display_name": "Fallback Library, Chicago, Illinois",
            "address": {"city": "Chicago", "state": "Illinois"},
            "extratags": {"opening_hours": "Mo-Su 08:00-20:00"},
        }]

    monkeypatch.setattr(app_module, "overpass_fetch", boom)
    monkeypatch.setattr(app_module, "nominatim_fetch", fake_nominatim)
    data = client.get(
        "/api/resources?lat=41.867&lon=-87.651&radius=10&category=digital&include_live=1"
    ).get_json()
    live = [r for r in data["resources"] if r["source_type"] == "osm-live"]
    assert len(live) == 1
    assert live[0]["name"] == "Fallback Library"
    assert live[0]["state"] == "IL"  # full state name mapped to abbreviation
    assert data["nationwide_live"]["provider"].startswith("nominatim")


def test_live_failure_falls_back_to_curated(client, monkeypatch):
    def boom(*args):
        raise RuntimeError("down")

    monkeypatch.setattr(app_module, "overpass_fetch", boom)
    monkeypatch.setattr(app_module, "nominatim_fetch", boom)
    data = client.get(
        "/api/resources?lat=41.867&lon=-87.651&radius=10&category=digital&include_live=1"
    ).get_json()
    assert data["count"] >= 1  # curated Chicago library still served
    assert data["nationwide_live"]["live_count"] == 0
    assert data["nationwide_live"]["error"]


HRSA_SAMPLE_ROW = {
    "Site Name": "AZUSA HEALTH CENTER",
    "Site Address": "1 Example St",
    "Site City": "Azusa",
    "Site State Abbreviation": "CA",
    "Site Postal Code": "91702-1234",
    "Site Telephone Number": "626-555-0100",
    "Site Web Address": "example.org/clinic",
    "Operating Hours per Week": "40.00",
    "Health Center Operational Schedule Description": "Full-Time",
    "Health Center Operating Calendar": "Year-Round",
    "Health Center Service Delivery Site Location Setting Description": "Freestanding",
    "Site Status Description": "Active",
    "Health Center Name": "EXAMPLE HEALTH CENTER, INC",
    "Geocoding Artifact Address Primary X Coordinate": "-117.907",
    "Geocoding Artifact Address Primary Y Coordinate": "34.134",
}


def test_hrsa_parse_row():
    parsed = app_module.parse_hrsa_row(HRSA_SAMPLE_ROW)
    assert parsed["category"] == "healthcare"
    assert parsed["zip_code"] == "91702"  # ZIP+4 trimmed to 5 digits
    assert parsed["website"] == "https://example.org/clinic"
    assert parsed["timezone"] == "America/Los_Angeles"
    assert app_module.HRSA_TAG in parsed["tags"]
    # Rows without coordinates are skipped, not imported with bad pins.
    assert app_module.parse_hrsa_row({"Site Name": "No Coords"}) is None


def test_hrsa_import_is_replaceable(client):
    bad = dict(HRSA_SAMPLE_ROW, **{"Site Name": "Missing Coords",
                                   "Geocoding Artifact Address Primary X Coordinate": ""})
    with client.application.app_context():
        db = app_module.get_db()
        assert app_module.import_hrsa_rows(db, [HRSA_SAMPLE_ROW, bad]) == 1
        # Re-running replaces rather than duplicates.
        assert app_module.import_hrsa_rows(db, [HRSA_SAMPLE_ROW]) == 1
    data = client.get("/api/resources?q=AZUSA%20HEALTH%20CENTER").get_json()
    assert data["count"] == 1
    assert data["resources"][0]["source_type"] == "curated"


# ---------------------------------------------------------------------------
# Constant harvester + balanced all-category listing
# ---------------------------------------------------------------------------
def test_harvester_inserts_live_resources_once(client, monkeypatch):
    live = app_module._osm_resource(
        "food", "node-987654321", "Harvested Community Pantry",
        {
            "amenity": "social_facility", "social_facility": "food_bank",
            "addr:street": "1 Harvest Way", "addr:city": "Azusa",
            "addr:state": "CA", "addr:postcode": "91702",
            "contact:phone": "626-555-0199",
        },
        34.14, -117.91, "nominatim (OpenStreetMap)",
        "https://www.openstreetmap.org/node/987654321",
    )
    monkeypatch.setattr(
        app_module, "fetch_live_resources",
        lambda *a, **k: ([live], "nominatim (OpenStreetMap)", None),
    )
    inserted, label = app_module.harvest_one_location(client.application, 0)
    assert label.startswith("Azusa")
    assert inserted == 1
    # Second sweep finds the same source URL already stored — no duplicates.
    inserted2, _ = app_module.harvest_one_location(client.application, 0)
    assert inserted2 == 0

    data = client.get("/api/resources?q=Harvested%20Community%20Pantry").get_json()
    assert data["count"] == 1
    assert data["resources"][0]["source_type"] == "osm-live"
    stats = client.get("/api/stats").get_json()
    assert stats["harvester"]["total_harvested"] == 1
    assert stats["harvester"]["last_location"].startswith("Azusa")


def test_default_listing_is_balanced_across_categories(client):
    # Flood healthcare with extra HRSA rows; the unfiltered finder view must
    # still surface every category instead of 14 near-identical clinics.
    rows = []
    for i in range(30):
        row = dict(HRSA_SAMPLE_ROW)
        row["Site Name"] = f"EXTRA CLINIC {i:02d}"
        row["Geocoding Artifact Address Primary Y Coordinate"] = str(34.10 + i * 0.001)
        rows.append(row)
    with client.application.app_context():
        app_module.import_hrsa_rows(app_module.get_db(), rows)

    data = client.get("/api/resources?limit=14").get_json()
    counts = {}
    for r in data["resources"]:
        counts[r["category"]] = counts.get(r["category"], 0) + 1
    assert set(counts) == {
        "food", "shelter", "healthcare", "employment", "digital",
        "education", "other",
    }
    assert max(counts.values()) <= 3


def test_nominatim_relevance_filter():
    good = {"name": "Boise Public Library", "class": "amenity", "type": "library"}
    bad = {"name": '"transport" vehicle', "class": "vehicle", "type": "transport"}
    assert app_module._nominatim_relevant("digital", good)
    assert not app_module._nominatim_relevant("healthcare", bad)
