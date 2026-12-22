#!/usr/bin/env python3
"""Import HRSA's nationwide health-center sites into the app's SQLite DB.

HRSA (Health Resources & Services Administration) publishes a daily-refreshed
CSV of 18,000+ Federally Qualified Health Center service-delivery sites —
free/low-cost clinics serving people regardless of insurance or ability to
pay. Importing it gives the finder clinic coverage for every US ZIP.

Usage:
    python scripts/import_hrsa.py                 # download + import
    python scripts/import_hrsa.py path/to.csv     # import a local copy
    DATABASE_PATH=/path/to/db.sqlite python scripts/import_hrsa.py

Re-running replaces the previous HRSA import (matched by a tag), so it's
safe to refresh regularly. Equivalent Flask CLI: `flask import-hrsa`.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app, download_hrsa_rows, get_db, import_hrsa_rows, init_db  # noqa: E402


def main():
    app = create_app()
    with app.app_context():
        db = init_db(seed=True)
        if len(sys.argv) > 1:
            import csv
            with open(sys.argv[1], newline="", encoding="utf-8-sig") as fh:
                rows = [
                    {(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
                    for row in csv.DictReader(fh)
                ]
            source = sys.argv[1]
        else:
            rows = download_hrsa_rows()
            source = "HRSA CSV download"
        n = import_hrsa_rows(db, rows)
        print(f"Imported {n} HRSA health center sites from {source}.")


if __name__ == "__main__":
    main()
