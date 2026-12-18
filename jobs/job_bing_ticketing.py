#!/usr/bin/env python3
"""
Job 1B — Bing Search + Ticketing & Aggregator Sites Crawler.

Scans AllEvents/Eventbrite/Tripura Tourism directly plus SafeSearch `site:`-enforced
Bing queries, and writes raw candidates to `jobs/output/bing_ticketing_events.json`
for `ai_curator.py`.
"""
from __future__ import annotations
import argparse
import json
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    OUTPUT_DIR, bing_search, fetch, fetch_raw_candidate, jsonld_events,
    make_health_dict, parse_page,
)

BING_QUERIES = [
    ("events", "Agartala event 2027"),
    ("concert", "Agartala concert live music"),
    ("festival", "Agartala festival cultural"),
    ("show", "Agartala standup comedy show"),
    ("theatre", "Agartala theatre drama Rabindra Bhawan"),
    ("book-fair", "Agartala Book Fair 2027"),
    ("unity-promo", "Tripura Unity Promo Fest Agartala 2027"),
    ("bookmyshow", "site:in.bookmyshow.com Agartala"),
    ("insider", "site:insider.in Agartala"),
    ("district-paytm", "site:district.in Agartala"),
    ("allevents", "site:allevents.in Agartala"),
    ("eventbrite", "site:eventbrite.com Agartala"),
    ("ticketnew", "site:ticketnew.com Agartala"),
    ("tripura-tourism", "site:tripuratourism.gov.in festival"),
    ("tripurainfo", "site:tripurainfo.com Agartala OR Tripura"),
    ("newsonair", "site:newsonair.gov.in Agartala OR Tripura"),
]

DIRECT_LISTING_PAGES = [
    "https://allevents.in/agartala/all",
    "https://allevents.in/agartala/music",
    "https://allevents.in/agartala/concerts",
    "https://allevents.in/agartala/comedy",
    "https://allevents.in/agartala/theatre",
    "https://allevents.in/agartala/performances",
    "https://allevents.in/agartala/entertainment",
    "https://in.bookmyshow.com/agartala",
    "https://insider.in/city/agartala",
    "https://www.eventbrite.com/d/india--agartala/events/",
    "https://tripuratourism.gov.in/",
]


def _fetch_direct(page: str, health: dict) -> list[dict]:
    _, body, final = fetch(page, timeout=12, health=health)
    if not body:
        return []
    out = []
    p = parse_page(body)
    for ev in jsonld_events(p):
        mode = ev.get("mode", "").lower().replace("schema.org/", "")
        if "onlineeventattendance" in mode and "offline" not in mode:
            continue
        out.append({
            "origin": "direct-jsonld",
            "title": ev["title"],
            "url": ev.get("url") or final or page,
            "published": None,
            "source_name": "",
            "snippet": ev.get("desc", ""),
            "ld": ev,
        })
    seen = set()
    for href in p.links:
        u = urllib.parse.urljoin(final or page, href)
        if u not in seen and re.search(r"allevents\.in/agartala/[^/]+/\d+/?(?:\?.*)?$", u):
            seen.add(u)
            out.append({"origin": "direct-listing-link", "title": "", "url": u, "published": None, "source_name": "", "snippet": ""})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-fetch", type=int, default=50)
    ap.add_argument("--out", default=str(OUTPUT_DIR))
    args = ap.parse_args()

    today = date.today()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    health = make_health_dict()

    raw = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        for batch in ex.map(lambda p: _fetch_direct(p, health), DIRECT_LISTING_PAGES):
            raw += batch
        for batch in ex.map(
            lambda item: [
                {"origin": f"bing:{item[0]}", "title": h["title"], "url": h["url"], "published": None, "source_name": "", "snippet": h["snippet"]}
                for h in bing_search(item[1], per_query=8, enforce_site=True, health=health)
            ],
            BING_QUERIES,
        ):
            raw += batch

    raw.sort(key=lambda r: (0 if r["origin"].startswith("direct") else 1))
    seen, todo = set(), []
    for r in raw:
        if r.get("url") and r["url"] not in seen:
            seen.add(r["url"])
            todo.append(r)
    todo = todo[:args.max_fetch]

    with ThreadPoolExecutor(max_workers=4) as ex:
        candidates = list(ex.map(lambda r: fetch_raw_candidate(r, today, prefer_future=True, health=health), todo))

    out_path = outdir / "bing_ticketing_events.json"
    out_path.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "bing_and_direct_ticketing",
        "raw_count": len(raw),
        "count": len(candidates),
        "events": candidates,
        "health": health,
    }, indent=2, ensure_ascii=False))
    print(f"Job 1B (Bing + Ticketing): raw={len(raw)} fetched={len(candidates)} -> {out_path.name}")


if __name__ == "__main__":
    main()
