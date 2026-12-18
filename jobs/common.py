#!/usr/bin/env python3
"""
Shared crawler utilities for Utsav Agartala Calendar.

Provides:
  * Thread-safe HTTP fetch + source health tracking
  * Native Google News `batchexecute` (`Fbv4je`) + protobuf URL decoder (with disk cache)
  * SafeSearch Bing helper with strict `site:` domain verification
  * Clean HTML parser (skips scripts/styles/nav/footer/aside) + JSON-LD Event extractor
  * Basic date/venue hint extraction (passed to `ai_curator.py` for final verification)

Stdlib only.
"""
from __future__ import annotations
import base64
import hashlib
import html as html_lib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

JOBS_DIR = Path(__file__).resolve().parent
ROOT_DIR = JOBS_DIR.parent
OUTPUT_DIR = JOBS_DIR / "output"
DATA_DIR = ROOT_DIR / "data"
BACKUPS_DIR = JOBS_DIR / "backups"

PUBLISHED_FILE = DATA_DIR / "published_events.json"
REPORTS_FILE = DATA_DIR / "issue_reports.json"
HOLIDAYS_FILE = DATA_DIR / "holidays.json"
REVIEW_DECISIONS_FILE = OUTPUT_DIR / "review_decisions.json"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "en-IN,en;q=0.9,bn;q=0.7",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/rss+xml;q=0.8,*/*;q=0.7",
}

TICKETING = {
    "bookmyshow.com", "in.bookmyshow.com", "insider.in", "district.in",
    "paytm.com", "ticketnew.com", "tickets.bookmyevents.in",
}
AGGREGATORS = {"allevents.in", "eventbrite.com", "eventbrite.in", "10times.com", "nearbuy.com", "eventsaroundme.in"}
OFFICIAL_HINTS = ("gov.in", "nic.in", "tripuratourism", "agartalamunicipal", "tripurauniv", "nita.ac.in")
NEWS_DOMAINS = {
    "tripuratimes.com", "tripurainfo.com", "enewstime.in", "tripurachronicle.com",
    "tripurachronicle.in", "firstdespatch.com", "northeasttoday.in", "eastmojo.com",
    "thesentinelassam.com", "sentinelassam.com", "tripurastarnews.com", "tiprasa.com",
    "nenow.in", "assamtribune.com", "indiatodayne.in", "timesofindia.indiatimes.com",
    "indianexpress.com", "economictimes.indiatimes.com", "theprint.in", "aninews.in",
    "theshillongtimes.com", "tripuranet.com", "tripuranewslive.com", "tripuratribune.in",
}

BING_BLOCKLIST = (
    "wikipedia.org", "tripadvisor", "makemytrip", "youtube.com", "google.com/maps",
    "britannica.com", "incredibleindia.gov.in", "zhihu.com", "support.google.com",
    "imd.gov.in", "mausam.imd.gov.in", "wanderon.in", "holidify.com", "thrillophilia.com",
    "goibibo.com", "yatra.com", "justdial.com", "sulekha.com", "quora.com", "reddit.com",
    "pinterest.", "wikimedia.org",
)

ADULT_SPAM_RE = re.compile(
    r"\b(xxx|porn|xnxx|xvideos|xhamster|mms|sex|chudai|antarvasna|desitales|desisex|porzo|xahani|allsex)\b",
    re.I,
)

MONTHS = {
    m: i + 1 for i, m in enumerate([
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november", "december",
    ])
}
MON_SHORT = {m[:3]: v for m, v in MONTHS.items()} | MONTHS
ISO_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")

_HEALTH_LOCK = threading.Lock()
_DECODE_CACHE_LOCK = threading.Lock()
_GNEWS_RATE_LOCK = threading.Semaphore(2)
_GNEWS_CACHE: dict[str, str] = {}
_GNEWS_CACHE_FILE = OUTPUT_DIR / ".gnews_cache.json"


def make_health_dict() -> dict:
    return {}


def _record_health(health: dict | None, dom: str, status=None, ok=False, err: str | None = None):
    if health is None:
        return
    with _HEALTH_LOCK:
        h = health.setdefault(dom, {"attempts": 0, "ok": 0, "errors": [], "statuses": []})
        h["attempts"] += 1
        if ok:
            h["ok"] += 1
        if status is not None:
            h["statuses"].append(status)
        if err and len(h["errors"]) < 25:
            h["errors"].append(err)


def fetch(url: str, timeout: int = 12, health: dict | None = None, data: bytes | None = None, extra_headers: dict | None = None):
    if not url:
        return None, "", ""
    safe_url = urllib.parse.quote(url, safe=":/?&=%#~+@,!;[]()'$*")
    dom = urllib.parse.urlparse(safe_url).netloc.lower()
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    req = urllib.request.Request(safe_url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            _record_health(health, dom, status=r.status, ok=True)
            return r.status, body.decode("utf-8", "ignore"), r.geturl()
    except urllib.error.HTTPError as e:
        _record_health(health, dom, status=e.code, ok=False, err=f"HTTP {e.code} {safe_url[:90]}")
        return e.code, "", safe_url
    except Exception as e:
        _record_health(health, dom, status=None, ok=False, err=f"{type(e).__name__}: {str(e)[:110]} {safe_url[:80]}")
        return None, "", safe_url


def _load_gnews_cache():
    if not _GNEWS_CACHE and _GNEWS_CACHE_FILE.exists():
        try:
            _GNEWS_CACHE.update(json.loads(_GNEWS_CACHE_FILE.read_text()))
        except Exception:
            pass


def _save_gnews_cache():
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        _GNEWS_CACHE_FILE.write_text(json.dumps(_GNEWS_CACHE, ensure_ascii=False))
    except Exception:
        pass


def _fast_protobuf_gnews_decode(article_id: str) -> str | None:
    try:
        s = article_id + "=" * (-len(article_id) % 4)
        raw = base64.urlsafe_b64decode(s)
        m = re.search(rb"https?://[^\x00-\x1f\s\"'<>\\]+", raw)
        if m:
            cand = m.group(0).decode("utf-8", "ignore")
            if "news.google.com" not in cand and len(cand) > 12:
                return cand
    except Exception:
        pass
    return None


def decode_google_news_url(url: str, health: dict | None = None, timeout: int = 12) -> str | None:
    if not url or "news.google.com" not in url:
        return url
    with _DECODE_CACHE_LOCK:
        _load_gnews_cache()
        if url in _GNEWS_CACHE:
            return _GNEWS_CACHE[url]

    m_id = re.search(r"/(?:articles|read)/([^/?]+)", url)
    if not m_id:
        return None
    art_id = m_id.group(1)

    legacy = _fast_protobuf_gnews_decode(art_id)
    if legacy:
        with _DECODE_CACHE_LOCK:
            _GNEWS_CACHE[url] = legacy
            _save_gnews_cache()
        return legacy

    for attempt in range(2):
        with _GNEWS_RATE_LOCK:
            time.sleep(0.6 if attempt > 0 else 0.15)
            st, html, final = fetch(url, timeout=timeout, health=health)
            if final and "news.google.com" not in urllib.parse.urlparse(final).netloc.lower():
                with _DECODE_CACHE_LOCK:
                    _GNEWS_CACHE[url] = final
                    _save_gnews_cache()
                return final
            if not html:
                continue

            sg = re.search(r'data-n-a-sg="([^"]+)"', html)
            ts = re.search(r'data-n-a-ts="([^"]+)"', html)
            if not (sg and ts):
                continue

            inner = (
                f'["garturlreq",[["X","X",["X","X"],null,null,1,1,"IN:en",null,1,null,null,null,null,null,0,1],'
                f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{art_id}",{ts.group(1)},"{sg.group(1)}"]'
            )
            data = urllib.parse.urlencode({"f.req": json.dumps([[["Fbv4je", inner]]])}).encode("utf-8")
            _, res, _ = fetch(
                "https://news.google.com/_/DotsSplashUi/data/batchexecute",
                timeout=timeout,
                health=health,
                data=data,
                extra_headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            )
            if not res:
                continue
            m_url = re.search(r'\\"garturlres\\",\\"(https?://[^\\"]+)\\"', res) or re.search(r'"(https?://[^"\\]+)"', res)
            if m_url:
                decoded = m_url.group(1).replace("\\u003d", "=").replace("\\u0026", "&")
                if "news.google.com" not in decoded and "google.com" not in urllib.parse.urlparse(decoded).netloc.lower():
                    with _DECODE_CACHE_LOCK:
                        _GNEWS_CACHE[url] = decoded
                        _save_gnews_cache()
                    return decoded
    return None


def bing_decode(href: str) -> str:
    m = re.search(r"[?&]u=a1([^&]+)", href)
    if m:
        s = m.group(1) + "=" * (-len(m.group(1)) % 4)
        try:
            return urllib.parse.unquote(base64.urlsafe_b64decode(s).decode("utf-8", "ignore"))
        except Exception:
            pass
    return href


def is_junk_url(url: str) -> bool:
    if not url:
        return True
    dom = urllib.parse.urlparse(url).netloc.lower()
    return any(b in dom for b in BING_BLOCKLIST) or bool(ADULT_SPAM_RE.search(url))


def bing_search(query: str, per_query: int = 8, enforce_site: bool = True, health: dict | None = None) -> list[dict]:
    site_m = re.search(r"\bsite:([^\s]+)", query, re.I)
    expected_site = site_m.group(1).lower().strip("/") if site_m else None
    url = f"https://www.bing.com/search?q={urllib.parse.quote(query)}&adlt=strict&count={per_query * 2}"
    _, body, _ = fetch(url, health=health)
    if not body:
        return []
    out = []
    for block in re.findall(r'<li class="b_algo".*?</li>', body, re.S | re.I):
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S | re.I)
        if not m:
            continue
        href = bing_decode(html_lib.unescape(m.group(1)))
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        snip_m = re.search(r"<p[^>]*>(.*?)</p>", block, re.S | re.I)
        snip = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", snip_m.group(1)))).strip() if snip_m else ""
        if is_junk_url(href) or ADULT_SPAM_RE.search(title + " " + snip):
            continue
        if enforce_site and expected_site:
            dom = urllib.parse.urlparse(href).netloc.lower().lstrip("www.")
            full = href.lower().split("://", 1)[-1].lstrip("www.")
            if expected_site not in dom and not full.startswith(expected_site.lstrip("www.")):
                continue
        out.append({"title": title, "url": href, "snippet": snip})
        if len(out) >= per_query:
            break
    return out


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.links, self.ldjson, self.meta = [], [], [], {}
        self._script = None
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        a = dict(attrs)
        if t == "script":
            if (a.get("type") or "").endswith("ld+json"):
                self._script = []
            else:
                self._skip_depth += 1
            return
        if t in ("style", "noscript", "svg", "nav", "footer", "aside"):
            self._skip_depth += 1
            return
        if t == "a" and a.get("href"):
            self.links.append(a["href"])
        if t == "meta" and (a.get("property") or a.get("name")):
            self.meta[(a.get("property") or a.get("name")).lower()] = a.get("content", "")

    def handle_data(self, d):
        if self._script is not None:
            self._script.append(d)
        elif self._skip_depth == 0 and d.strip():
            self.text.append(d.strip())

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script":
            if self._script is not None:
                self.ldjson.append("".join(self._script))
                self._script = None
            elif self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t in ("style", "noscript", "svg", "nav", "footer", "aside") and self._skip_depth > 0:
            self._skip_depth -= 1


def parse_page(html: str) -> PageParser:
    p = PageParser()
    try:
        p.feed(html)
    except Exception:
        pass
    return p


def normalize_title(s: str) -> str:
    s = html_lib.unescape(s or "")
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    s = re.sub(r"\b(movie tickets|bookmyshow|insider|allevents|eventbrite|tickets?|online booking)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def jsonld_events(parser: PageParser) -> list[dict]:
    out, strings = [], []

    def walk(obj):
        if isinstance(obj, str):
            strings.append(obj)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)
        elif isinstance(obj, dict):
            t = str(obj.get("@type", "")).lower()
            if ("event" in t and "eventstatus" not in t) or t in (
                "event", "musicevent", "theaterevent", "festival",
                "sportsevent", "socialevent", "exhibitionevent",
            ):
                loc = obj.get("location") or {}
                if isinstance(loc, list):
                    loc = loc[0] if loc else {}
                addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
                venue = (loc.get("name") if isinstance(loc, dict) else "") or (
                    addr.get("name") or addr.get("streetAddress") if isinstance(addr, dict) else ""
                ) or ""
                offers = obj.get("offers") or []
                if isinstance(offers, dict):
                    offers = [offers]
                price = next((o.get("lowPrice") or o.get("price") for o in offers if isinstance(o, dict) and (o.get("lowPrice") or o.get("price"))), None)
                img = obj.get("image")
                if isinstance(img, list):
                    img = img[0] if img else ""
                elif isinstance(img, dict):
                    img = img.get("url", "")
                out.append({
                    "title": obj.get("name", ""),
                    "start": obj.get("startDate", ""),
                    "end": obj.get("endDate", ""),
                    "venue": venue,
                    "locality": addr.get("addressLocality", "") if isinstance(addr, dict) else "",
                    "url": obj.get("url") or ((offers[0].get("url") if offers and isinstance(offers[0], dict) else "") or ""),
                    "mode": str(obj.get("eventAttendanceMode", "")),
                    "price": price,
                    "image": img if isinstance(img, str) else "",
                    "desc": (obj.get("description") or "")[:400],
                })
            for v in obj.values():
                walk(v)

    for raw in parser.ldjson:
        try:
            walk(json.loads(raw))
        except Exception:
            pass
    return out


def trust_for(domain: str) -> tuple[int, str]:
    d = (domain or "").lower()
    if any(d.endswith(x) or x in d for x in TICKETING):
        return 40, "ticketing"
    if any(h in d for h in OFFICIAL_HINTS):
        return 35, "official-venue/govt"
    if any(d.endswith(x) or x in d for x in AGGREGATORS):
        return 25, "aggregator"
    if any(x in d for x in NEWS_DOMAINS):
        return 20, "local-news"
    return 8, "other-web"


def _mk(y, mo, d, hh=None, mm=None, src="explicit", end_date=None):
    try:
        dt = date(y, mo, d)
    except ValueError:
        return None
    return {
        "date": dt.isoformat(),
        "end_date": end_date,
        "time": f"{int(hh):02d}:{int(mm):02d}" if hh is not None else None,
        "source": src,
    }


def extract_date_hint(text: str, ref_date: date, prefer_future: bool = True, explicit_year_hint: int | None = None) -> dict | None:
    if not text:
        return None
    cleaned = re.sub(
        r"\b(?:published|updated|posted|last updated|modified)\s*(?:on)?\s*:?\s*(?:[A-Za-z]+,?\s*)?"
        r"(?:\d{1,2}\s+[A-Za-z]+\s+20\d{2}|[A-Za-z]+\s+\d{1,2},?\s+20\d{2}|20\d{2}-\d{2}-\d{2})",
        " ", text, flags=re.I,
    )
    cleaned = re.sub(
        r"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
        r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+20\d{2}\s+\d{1,2}°C",
        " ", cleaned, flags=re.I,
    )
    found = []
    for m in ISO_RE.finditer(cleaned):
        r = _mk(int(m[1]), int(m[2]), int(m[3]), m[4], m[5])
        if r:
            found.append(r)
    for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?(?:\s*,?\s*(20\d{2}))?", cleaned, re.I):
        y = int(m[3]) if m[3] else explicit_year_hint
        r = _mk(y or ref_date.year, MON_SHORT[m[2].lower()[:3]], int(m[1]), src="explicit" if y else "inferred_year")
        if r:
            found.append(r)
    for m in re.finditer(r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})(?!\d)(?:st|nd|rd|th)?(?:\s*,?\s*(20\d{2}))?", cleaned, re.I):
        y = int(m[3]) if m[3] else explicit_year_hint
        r = _mk(y or ref_date.year, MONTHS[m[1].lower()], int(m[2]), src="explicit" if y else "inferred_year")
        if r:
            found.append(r)
    if not found:
        return None
    if prefer_future:
        fut = sorted([f for f in found if f["date"] >= ref_date.isoformat()], key=lambda x: x["date"])
        return fut[0] if fut else sorted(found, key=lambda x: x["date"])[-1]
    explicit = [f for f in found if f["source"] == "explicit"]
    return sorted(explicit or found, key=lambda x: x["date"])[0]


def fetch_raw_candidate(rec: dict, ref_date: date, prefer_future: bool = True, health: dict | None = None) -> dict:
    """Fetch source page (decoding Google News natively first) and return clean context for AI curation."""
    url = rec.get("url", "")
    title = html_lib.unescape(rec.get("title", "")).strip()
    text, final, ld = "", url, rec.get("ld")
    status = None
    poster_image = rec.get("poster_image", "")

    if ld and ld.get("url"):
        url = ld["url"]
    if ld and ld.get("image"):
        poster_image = ld["image"]

    if "news.google.com" in url:
        decoded = decode_google_news_url(url, health=health)
        if decoded:
            url = decoded
        else:
            status = "gnews_unresolved"

    if url and status != "gnews_unresolved":
        status, body, final = fetch(url, health=health)
        if body:
            p = parse_page(body)
            text = re.sub(r"\s+", " ", " ".join(p.text)).strip()
            if not poster_image:
                poster_image = p.meta.get("og:image", "")
            evs = jsonld_events(p)
            by_title = {normalize_title(e["title"]): e for e in evs if e.get("title")}
            if title and normalize_title(title) in by_title:
                ld = by_title[normalize_title(title)]
            elif evs and not ld:
                ld = evs[0]
            if not title:
                t_raw = p.meta.get("og:title") or (re.sub(r"<[^>]+>", "", (re.findall(r"<title[^>]*>(.*?)</title>", body, re.S | re.I) or [""])[0]).strip())
                title = html_lib.unescape(t_raw).strip()

    domain = urllib.parse.urlparse(final or url).netloc.lower().lstrip("www.")
    if not domain and rec.get("source_name"):
        domain = re.sub(r"[^a-z0-9]+", "-", rec["source_name"].lower()).strip("-") or "news"
    _, tier = trust_for(domain)

    dt = None
    venue = ""
    if ld:
        title = title or ld.get("title", "")
        venue = ld.get("venue", "")
        if ld.get("image") and not poster_image:
            poster_image = ld["image"]
        if ld.get("start"):
            m = ISO_RE.search(str(ld["start"]).replace("/", "-"))
            if m:
                end_d = None
                if ld.get("end"):
                    em = ISO_RE.search(str(ld["end"]).replace("/", "-"))
                    if em:
                        end_d = f"{em[1]}-{em[2]}-{em[3]}"
                dt = _mk(int(m[1]), int(m[2]), int(m[3]), m[4], m[5], "json-ld", end_date=end_d)

    if not dt:
        yr_m = re.search(r"\b(202[5-8])\b", title)
        yr_hint = int(yr_m.group(1)) if yr_m else (int(rec["published"][:4]) if rec.get("published") else None)
        dt = extract_date_hint(title, ref_date, prefer_future=prefer_future, explicit_year_hint=yr_hint)
        if not dt:
            dt = extract_date_hint(text[:3000], ref_date, prefer_future=prefer_future, explicit_year_hint=yr_hint)

    return {
        "id": "cand_" + hashlib.sha256((title + (final or url or "")).encode()).hexdigest()[:12],
        "title": title,
        "url": final or url,
        "domain": domain,
        "tier": tier,
        "origin": rec.get("origin", ""),
        "published": rec.get("published"),
        "fetch_status": status,
        "date_hint": dt["date"] if dt else None,
        "end_date_hint": dt.get("end_date") if dt else None,
        "time_hint": dt.get("time") if dt else None,
        "date_source": dt["source"] if dt else None,
        "venue_hint": venue,
        "locality_hint": (ld or {}).get("locality", "") if ld else "",
        "has_jsonld": bool(ld),
        "price_hint": (ld or {}).get("price") if ld else None,
        "poster_image": poster_image,
        "text_excerpt": text[:3500] if text else (rec.get("snippet", "")[:1200]),
    }
