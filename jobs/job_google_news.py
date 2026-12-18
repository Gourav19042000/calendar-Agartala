#!/usr/bin/env python3
"""
Job 1A — Google News RSS + Local Tripura News RSS Crawler.

Fetches announcements (daily `--days-back N`, or full `--year YYYY`), decodes Google News
links natively via `batchexecute` (`Fbv4je`), fetches publisher text excerpts, and writes
clean raw candidates to `jobs/output/google_news_events.json` for `ai_curator.py`.
"""
from __future__ import annotations
import argparse
import html as html_lib
import json
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import OUTPUT_DIR, fetch, fetch_raw_candidate, make_health_dict  # noqa: E402

GNEWS_QUERIES = [
    ("events", "Agartala event"),
    ("concert", "Agartala concert"),
    ("festival", "Agartala festival"),
    ("show", "Agartala show tickets"),
    ("comedy", "Agartala standup comedy"),
    ("theatre", "Agartala theatre drama"),
    ("to-host", "Agartala to host"),
    ("rabindra-bhawan", "Rabindra Bhawan Agartala programme"),
    ("tripura-tourism", "Tripura Tourism Agartala festival"),
    ("unity-promo", "Tripura Unity Promo Fest Agartala"),
    ("book-fair", "Agartala Book Fair"),
    ("durga-puja", "Agartala Durga Puja Saptami Ashtami Navami Dashami"),
    ("gomon", "Agartala Mayer Gomon OR Maayer Gomon carnival"),
    ("tripurainfo", "site:tripurainfo.com Agartala OR Tripura"),
    ("newsonair", "site:newsonair.gov.in Agartala OR Tripura"),
]

LOCAL_RSS_FEEDS = [
    ("enewstime-rss", "https://enewstime.in/feed"),
    ("tripurastar-rss", "https://tripurastarnews.com/feed"),
    ("tripuratimes-rss", "https://tripuratimes.com/rss.xml"),
    ("northeasttoday-rss", "https://northeasttoday.in/feed"),
    ("eastmojo-rss", "https://www.eastmojo.com/feed"),
    ("nenow-rss", "https://nenow.in/feed"),
]

EVENT_HINT_RE = re.compile(
    r"\b(festival|carnival|concert|fair|boimela|marathon|exhibition|theatre|drama|comedy|"
    r"summit|conclave|haat|mela|promo fest|kharchi|garia|ker puja|maayer gomon|mayer gomon|"
    r"sangeet|youth parliament|book fair|garba|show|utsav|celebration|inaugurat)\b",
    re.I,
)


def parse_rss_pubdate(pub: str) -> date | None:
    if not pub:
        return None
    for fmt in ("%a, %d %b %Y %H:%M:%S", "%a, %d %b %Y %H:%M"):
        try:
            return datetime.strptime(pub[:25].strip(), fmt).date()
        except Exception:
            pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})", pub)
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except Exception:
            pass
    return None


def _fetch_gnews_query(label: str, q: str, cutoff: str, year: int | None, health: dict) -> list[dict]:
    full_q = f"{q} after:{year}-01-01 before:{year + 1}-01-01" if year else q
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(full_q)}&hl=en-IN&gl=IN&ceid=IN:en"
    _, body, _ = fetch(url, timeout=16, health=health)
    if not body:
        return []
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    out = []
    for item in root.findall(".//item"):
        title = re.sub(r"\s+-\s+[^-]+$", "", html_lib.unescape(item.findtext("title") or "")).strip()
        pdate = parse_rss_pubdate(item.findtext("pubDate") or "")
        p_iso = pdate.isoformat() if pdate else None
        if year and (not pdate or pdate.year != year):
            continue
        if not year and p_iso and p_iso < cutoff:
            continue
        if not EVENT_HINT_RE.search(title) and "agartala" not in title.lower():
            continue
        out.append({
            "origin": f"gnews:{label}",
            "title": title,
            "url": item.findtext("link") or "",
            "published": p_iso,
            "source_name": item.findtext("source") or "",
            "snippet": "",
        })
    return out


def _fetch_local_rss(label: str, feed_url: str, cutoff: str, health: dict) -> list[dict]:
    _, body, _ = fetch(feed_url, timeout=12, health=health)
    if not body:
        return []
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    out = []
    for item in root.findall(".//item"):
        title = html_lib.unescape(item.findtext("title") or "").strip()
        desc = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description") or "")).strip()
        pdate = parse_rss_pubdate(item.findtext("pubDate") or "")
        p_iso = pdate.isoformat() if pdate else None
        if p_iso and p_iso < cutoff:
            continue
        blob = f"{title} {desc[:400]}"
        if ("agartala" not in blob.lower() and "tripura" not in blob.lower()) or not EVENT_HINT_RE.search(blob):
            continue
        out.append({
            "origin": f"rss:{label}",
            "title": title,
            "url": (item.findtext("link") or "").strip(),
            "published": p_iso,
            "source_name": label,
            "snippet": re.sub(r"\s+", " ", desc)[:400],
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days-back", type=int, default=3)
    ap.add_argument("--year", type=int, default=None, help="optional full-year news scan (e.g. 2025, 2026, 2027)")
    ap.add_argument("--max-fetch", type=int, default=50)
    ap.add_argument("--out", default=str(OUTPUT_DIR))
    args = ap.parse_args()

    today = date.today()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    cutoff = (today - timedelta(days=args.days_back)).isoformat()
    ref_date = date(args.year, 6, 15) if args.year and args.year != today.year else today
    health = make_health_dict()

    raw = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        for batch in ex.map(lambda item: _fetch_gnews_query(item[0], item[1], cutoff, args.year, health), GNEWS_QUERIES):
            raw += batch
        if not args.year or args.year >= today.year:
            for batch in ex.map(lambda item: _fetch_local_rss(item[0], item[1], cutoff, health), LOCAL_RSS_FEEDS):
                raw += batch

    seen, todo = set(), []
    for r in raw:
        if r.get("url") and r["url"] not in seen:
            seen.add(r["url"])
            todo.append(r)
    todo = todo[:args.max_fetch]

    with ThreadPoolExecutor(max_workers=4) as ex:
        candidates = list(ex.map(
            lambda r: fetch_raw_candidate(r, ref_date, prefer_future=(not args.year or args.year >= today.year), health=health),
            todo,
        ))

    out_path = outdir / "google_news_events.json"
    out_path.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "google_news_and_local_rss",
        "year": args.year,
        "days_back": args.days_back,
        "raw_count": len(raw),
        "count": len(candidates),
        "events": candidates,
        "health": health,
    }, indent=2, ensure_ascii=False))
    print(f"Job 1A (Google News + Local RSS): raw={len(raw)} fetched={len(candidates)} -> {out_path.name}")


if __name__ == "__main__":
    main()
