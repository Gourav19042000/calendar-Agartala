#!/usr/bin/env python3
"""
Job 2 — Social Media Crawler (Instagram / Facebook public content), LOCAL Mac, MANUAL runs.

Fetches captions, poster image URLs (via Instagram `/embed/captioned/`), and public
Facebook OG metadata from `jobs/watchlist.json` + `jobs/social_links.txt`.
OCR/Tesseract is removed — `ai_curator.py` reads poster images directly via AI vision,
and Job 5 `admin.html` renders poster thumbnails for human review.

Modes:
  python3 job2_social.py discover
  python3 job2_social.py collect [--max-fetch 40] [--max-handles 15] [--reset-seen]
"""
from __future__ import annotations
import argparse
import hashlib
import html as html_lib
import json
import re
import sys
import time
import urllib.parse
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    JOBS_DIR, OUTPUT_DIR, bing_search, extract_date_hint, fetch,
    make_health_dict, parse_page,
)

WATCHLIST = JOBS_DIR / "watchlist.json"
DROPBOX = JOBS_DIR / "social_links.txt"
RESERVED_IG = {
    "p", "reel", "reels", "explore", "popular", "accounts", "about", "developer",
    "direct", "tv", "stories", "legal", "privacy", "terms", "help", "ads", "business",
}
DISCOVER_QUERIES = [
    "site:instagram.com Agartala concert",
    "site:instagram.com Agartala event",
    "site:instagram.com Agartala festival",
    "site:instagram.com/p Agartala",
    "site:facebook.com Agartala event",
    "site:facebook.com/events Agartala",
]


def ig_handle_from_url(u: str) -> str | None:
    host = urllib.parse.urlparse(u or "").netloc.lower()
    if host not in ("instagram.com", "www.instagram.com"):
        return None
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)(?:/|$)", u or "")
    if not m:
        return None
    h = m.group(1).lower()
    return h if h not in RESERVED_IG else None


def ig_code_from_url(u: str) -> str | None:
    m = re.search(r"instagram\.com/(?:p|reel|reels)/([A-Za-z0-9_-]+)", u or "")
    return m.group(1) if m else None


def discover():
    health = make_health_dict()
    ig_counts, fb_pages, post_urls = {}, {}, []
    for q in DISCOVER_QUERIES:
        for hit in bing_search(q, per_query=10, enforce_site=True, health=health):
            u = hit["url"]
            if "instagram.com" in u:
                if ig_code_from_url(u):
                    post_urls.append(u)
                h = ig_handle_from_url(u)
                if h:
                    ig_counts[h] = ig_counts.get(h, 0) + 1
            if urllib.parse.urlparse(u).netloc.lower() in ("facebook.com", "www.facebook.com", "m.facebook.com"):
                m = re.search(r"facebook\.com/([A-Za-z0-9._-]+)", u)
                if m and m.group(1).lower() not in ("events", "profile.php", "pages", "watch", "groups", "share", "reel"):
                    fb_pages[m.group(1)] = fb_pages.get(m.group(1), 0) + 1
                if "/events/" in u or "/posts/" in u:
                    post_urls.append(u)
        time.sleep(0.4)

    seed = {
        "_comment": "Agartala social watchlist — add handles/pages you follow.",
        "instagram": sorted(ig_counts, key=lambda h: -ig_counts[h]),
        "facebook_pages": sorted(fb_pages, key=lambda h: -fb_pages[h]),
        "discovered_counts": {"instagram": ig_counts, "facebook": fb_pages},
        "discovered_post_urls": sorted(set(post_urls)),
        "discovered_at": datetime.now().isoformat(timespec="seconds"),
    }
    if WATCHLIST.exists():
        try:
            old = json.loads(WATCHLIST.read_text())
            seed["instagram"] = sorted(set(old.get("instagram", [])) | set(seed["instagram"]))
            seed["facebook_pages"] = sorted(set(old.get("facebook_pages", [])) | set(seed["facebook_pages"]))
            seed["discovered_post_urls"] = sorted(set(old.get("discovered_post_urls", [])) | set(seed["discovered_post_urls"]))
        except Exception:
            pass
    WATCHLIST.write_text(json.dumps(seed, indent=2, ensure_ascii=False))
    print(f"Discovered IG: {seed['instagram']} | FB: {seed['facebook_pages']} | Posts: {len(seed['discovered_post_urls'])}")
    return seed


def load_watchlist() -> dict:
    if not WATCHLIST.exists():
        return discover()
    try:
        return json.loads(WATCHLIST.read_text())
    except Exception:
        return discover()


def load_dropbox() -> list[str]:
    if not DROPBOX.exists():
        return []
    return [l.strip() for l in DROPBOX.read_text(errors="ignore").splitlines() if l.strip() and not l.strip().startswith("#")]


def fetch_embed(code: str, health: dict) -> dict | None:
    url = f"https://www.instagram.com/p/{code}/embed/captioned/"
    st, body, _ = fetch(url, health=health)
    if not body:
        return None
    m = re.search(r'class="Caption[^"]*"[^>]*>(.*?)</div>', body, re.S)
    caption = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""
    alt = re.search(r'<img[^>]+alt="([^"]{25,})"', body)
    alt_text = html_lib.unescape(alt.group(1)) if alt else ""
    img = re.search(r'<img[^>]+src="([^"]+)"', body)
    return {
        "status": st,
        "caption": caption,
        "alt": alt_text,
        "image": html_lib.unescape(img.group(1)) if img else "",
    }


def collect(args):
    today = date.today()
    health = make_health_dict()
    wl = load_watchlist()
    OUTPUT_DIR.mkdir(exist_ok=True)
    seen_path = OUTPUT_DIR / "social_seen.json"
    seen = set()
    if seen_path.exists() and not args.reset_seen:
        try:
            seen = set(json.loads(seen_path.read_text()).get("seen", []))
        except Exception:
            seen = set()

    candidates = []
    for u in load_dropbox():
        candidates.append({"kind": "dropbox", "url": u})
    for u in wl.get("discovered_post_urls", []):
        candidates.append({"kind": "discovered_post", "url": u})
    for h in wl.get("instagram", [])[:args.max_handles]:
        candidates.append({"kind": "ig_profile", "url": f"https://www.instagram.com/{h}/", "handle": h})
        for hit in bing_search(f"site:instagram.com/{h}", per_query=6, enforce_site=True, health=health):
            candidates.append({"kind": "ig_handle_search", "url": hit["url"], "handle": h, "snippet": hit["snippet"], "title_hint": hit["title"]})
        time.sleep(0.3)
    for p in wl.get("facebook_pages", [])[:args.max_handles]:
        url = p if p.startswith("http") else f"https://www.facebook.com/{p}"
        candidates.append({"kind": "fb_page", "url": url, "handle": p})

    todo, seen_urls = [], set()
    for c in candidates:
        u = c["url"].strip()
        if u and u not in seen_urls and (c["kind"] == "dropbox" or u not in seen):
            seen_urls.add(u)
            todo.append(c)
    todo = todo[:args.max_fetch]

    collected, health_notes = [], []
    for c in todo:
        seen.add(c["url"])
        time.sleep(0.5)
        dom = urllib.parse.urlparse(c["url"]).netloc.lower().lstrip("www.")
        rec = {
            "id": "soc_" + hashlib.sha256(c["url"].encode()).hexdigest()[:12],
            "url": c["url"],
            "origin": f"social:{c['kind']}",
            "handle": c.get("handle", ""),
            "title": c.get("title_hint", ""),
            "domain": dom,
            "tier": "social",
            "poster_image": "",
            "text_excerpt": c.get("snippet", ""),
        }
        code = ig_code_from_url(c["url"])
        if code and "instagram.com" in c["url"]:
            emb = fetch_embed(code, health)
            if emb and (emb["caption"] or emb["alt"] or emb["image"]):
                txt = (emb["caption"] + " " + emb["alt"]).strip()
                rec["title"] = rec["title"] or (txt.split(".")[0][:120].strip() or f"Instagram post @{c.get('handle') or code}")
                rec["poster_image"] = emb["image"]
                rec["text_excerpt"] = (txt + " " + c.get("snippet", "")).strip()[:2500]
                rec["fetch_status"] = emb["status"]
            else:
                health_notes.append(f"IG embed @{code}: no caption/image (login wall or removed)")
                continue
        elif c["kind"] == "ig_profile":
            st, body, _ = fetch(c["url"], health=health)
            codes = sorted(set(re.findall(r"/(?:p|reel)/([A-Za-z0-9_-]{5,20})/", body or "")))
            if not codes:
                health_notes.append(f"IG profile @{c.get('handle')}: empty unauthenticated shell (status {st})")
                continue
            rec["text_excerpt"] = f"Profile exposed {len(codes)} post codes: {', '.join(codes[:10])}"
            rec["fetch_status"] = st
        elif "facebook.com" in c["url"]:
            st, body, _ = fetch(c["url"], health=health)
            p = parse_page(body) if body else None
            og_title = p.meta.get("og:title", "") if p else ""
            og_desc = p.meta.get("og:description", "") if p else ""
            og_img = p.meta.get("og:image", "") if p else ""
            txt = " ".join(p.text)[:1500] if p else ""
            if not og_title and (not txt or "log in" in txt.lower()):
                health_notes.append(f"FB {c['url'][:70]}: login wall (status {st})")
                continue
            rec["title"] = rec["title"] or og_title
            rec["poster_image"] = og_img
            rec["text_excerpt"] = f"{c.get('snippet', '')} {og_desc} {txt}".strip()[:2500]
            rec["fetch_status"] = st

        dt = extract_date_hint(f"{rec['title']} {rec['text_excerpt']}", today, prefer_future=True)
        rec["date_hint"] = dt["date"] if dt else None
        rec["end_date_hint"] = dt.get("end_date") if dt else None
        rec["time_hint"] = dt.get("time") if dt else None
        collected.append(rec)

    (OUTPUT_DIR / "social_pending.json").write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(collected),
        "events": collected,
    }, indent=2, ensure_ascii=False))
    seen_path.write_text(json.dumps({"seen": sorted(seen), "updated": datetime.now().isoformat(timespec="seconds")}, indent=2))

    lines = [
        "# Job 2 social crawler report",
        f"- Candidates processed: {len(todo)} -> Usable posts/events extracted: {len(collected)}",
        "- Note: AI Curator (`ai_curator.py`) reads poster images & captions directly; Job 5 gates publishing.\n",
        "## Health notes",
    ] + [f"- {n}" for n in health_notes]
    (OUTPUT_DIR / "social_report.md").write_text("\n".join(lines) + "\n")
    print(f"Job 2 Social: processed={len(todo)} usable={len(collected)} -> social_pending.json")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    c = sub.add_parser("collect")
    c.add_argument("--max-fetch", type=int, default=40)
    c.add_argument("--max-handles", type=int, default=15)
    c.add_argument("--reset-seen", action="store_true")
    args = ap.parse_args()
    if not DROPBOX.exists():
        DROPBOX.write_text("# Paste Instagram/Facebook post, reel or event URLs here - one per line.\n")
    if args.cmd == "discover":
        discover()
    else:
        collect(args)


if __name__ == "__main__":
    main()
