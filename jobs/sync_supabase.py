#!/usr/bin/env python3
"""
Optional Supabase REST Sync for Utsav (Job 6 Cloud Sync).

Pushes ONLY human-approved published events (`data/published_events.json`),
verified holidays (`data/holidays.json`), and watchdog logs (`jobs/output/watchdog.json`)
to Supabase via PostgREST using `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`.
Never uses service_role key in frontend JS!

Run:
  SUPABASE_URL=https://xxx.supabase.co SUPABASE_SERVICE_ROLE_KEY=... python3 jobs/sync_supabase.py
"""
from __future__ import annotations
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import HOLIDAYS_FILE, OUTPUT_DIR, PUBLISHED_FILE  # noqa: E402


def postgrest(url_base: str, key: str, table: str, rows: list[dict], on_conflict: str):
    if not rows:
        return 0
    endpoint = f"{url_base.rstrip('/')}/rest/v1/{table}?on_conflict={on_conflict}"
    data = json.dumps(rows).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        method="POST",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status not in (200, 201, 204):
            raise RuntimeError(f"Unexpected status {r.status} for {table}")
    return len(rows)


def main():
    url_base = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url_base or not key:
        print("Skipped Supabase sync: set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY env vars.")
        sys.exit(0)

    if PUBLISHED_FILE.exists():
        pub = json.loads(PUBLISHED_FILE.read_text()).get("events", [])
        ev_rows = []
        for e in pub:
            if not e.get("approved"):
                continue
            ev_rows.append({
                "id": e["id"],
                "title": e["title"],
                "event_date": e.get("date"),
                "end_date": e.get("end_date"),
                "event_time": e.get("time"),
                "venue": e.get("venue", ""),
                "locality": e.get("locality", "Agartala"),
                "scope": e.get("scope", "agartala"),
                "category": e.get("category", "community"),
                "status": "expected" if e.get("status") == "expected" else "confirmed",
                "confidence": e.get("confidence", "medium"),
                "approved": True,
                "source_url": e.get("url", ""),
                "source_domain": e.get("domain", ""),
                "sources": e.get("sources", []),
                "source_count": int(e.get("source_count", 1)),
                "basis": e.get("basis", ""),
                "poster_image": e.get("poster_image", ""),
                "notes": e.get("notes", ""),
                "year": int(e.get("year") or (e.get("date", "2027")[:4])),
                "verified_by": e.get("verified_by", "human"),
                "approved_at": e.get("approved_at"),
            })
        n = postgrest(url_base, key, "events", ev_rows, "id")
        print(f"Synced {n} approved event(s) to Supabase.")

    if HOLIDAYS_FILE.exists():
        hols = json.loads(HOLIDAYS_FILE.read_text()).get("holidays", [])
        h_rows = [{
            "start_date": h[0],
            "end_date": h[1] or h[0],
            "name": h[2],
            "tags": h[3],
            "icon": h[4],
            "tentative": bool(h[5]) if len(h) > 5 else False,
        } for h in hols]
        nh = postgrest(url_base, key, "holidays", h_rows, "start_date,end_date,name")
        print(f"Synced {nh} holiday row(s) to Supabase.")

    wd = OUTPUT_DIR / "watchdog.json"
    if wd.exists():
        w = json.loads(wd.read_text())
        postgrest(url_base, key, "collector_runs", [{
            "job_name": "job7_watchdog",
            "status": w.get("overall_status", "ok"),
            "summary": w,
        }], "id")
        print("Logged watchdog status to Supabase.")


if __name__ == "__main__":
    main()
