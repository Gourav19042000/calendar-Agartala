#!/usr/bin/env python3
"""
AI Curator & Verifier — Single AI Agent replacing Jobs 0/3/4 heuristics + Poster OCR.

Reads raw crawler outputs:
  * jobs/output/google_news_events.json   (Job 1A)
  * jobs/output/bing_ticketing_events.json (Job 1B)
  * jobs/output/social_pending.json        (Job 2)

Uses ONE AI call (Gemini via `GEMINI_API_KEY`, or OpenAI-compatible via `OPENAI_API_KEY`)
with vision support for Instagram poster images to:
  1. Filter out non-events, spam, movies, and outside-Agartala/Tripura news.
  2. Deduplicate multiple articles/listings about the same event.
  3. Extract accurate dates, ranges, times, venues, and categories (ignoring site clocks/sidebars).
  4. Classify `confirmed` vs `expected` (~) honestly without inventing dates.

Outputs `jobs/output/pending_events.json`, `needs_verification.json`, `sources.json`,
and `report.md` for human review in Job 5 (`admin.html`). Never publishes directly.

Stdlib only.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    OUTPUT_DIR, PUBLISHED_FILE, REVIEW_DECISIONS_FILE, ROOT_DIR,
)


def _load_dotenv():
    """Load simple KEY=VALUE lines from project root .env if not already in env."""
    env_file = ROOT_DIR / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _parse_json_response(txt: str) -> dict:
    txt = (txt or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.I | re.S).strip()
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            return json.loads(m.group(0))
        raise

SYSTEM_PROMPT = """You are the strict editorial curator for "Utsav — Agartala Calendar".
Your #1 rule is PUBLIC TRUST: never guess or invent dates, never approve events outside Agartala/Tripura, and never pass spam or generic news.

Given raw crawled items (news articles, ticketing pages, social captions, and optional poster images), return a JSON object:
{
  "curated": [
    {
      "source_ids": ["cand_..."],
      "decision": "pending" | "needs_verification" | "reject",
      "title": "Clean concise event title (include artist/highlight if day-specific)",
      "description": "1-2 sentence crisp summary of what happens on this day",
      "artists": "Comma-separated performing artists/celebrities/speakers if named, else empty string",
      "date": "YYYY-MM-DD" or null,
      "end_date": "YYYY-MM-DD" or null,
      "time": "HH:MM" or null,
      "venue": "Specific venue in Agartala (or Tripura destination)",
      "scope": "agartala" | "tripura-state",
      "category": "festival" | "concert" | "cultural" | "fair" | "sports" | "youth" | "community",
      "suggested_status": "confirmed" | "expected",
      "priority": "high" | "normal" | "low",
      "basis": "Short reason / evidence note (required if expected or needs_verification)",
      "reject_reason": "Short reason if decision=reject"
    }
  ]
}

Rules:
1. READ THE ENTIRE EXCERPT (beginning, middle, AND bottom) — important artist lineups, highlight dates, and venues are often buried in the middle or bottom paragraphs!
2. DAY-WISE SPLITTING: If a multi-day festival (e.g. Unity Promo Fest, Book Fair, Youth Festival) mentions specific highlight dates, venues, or performing artists on particular days inside the article, emit SEPARATE day-wise entries in `curated` (sharing the `source_ids`) for each explicitly dated highlight day, with `artists` and `description` filled for that day.
3. MERGE duplicates describing the same event & day into one entry with all matching `source_ids`.
4. REJECT non-events (politics, crime, exams/TPSC, budgets/grants, store promos, flights, movie showtimes), spammy placeholders (e.g. "viral post", "joining"), and events in other cities/states (Delhi, Kolkata, Guwahati, Bangladesh, etc.).
5. DATES: Ignore website header clocks (like "Sunday, December 13, 2026") or article publish dates when extracting event dates. If only a month is announced (e.g. "February 2027") without exact dates, set `suggested_status="expected"` and `decision="needs_verification"` (or `pending` with the anchor date clearly explained in `basis`).
6. `decision="pending"` ONLY if real Agartala/Tripura event + reliable source URL + explicit date (or valid annual pattern). Otherwise `needs_verification` or `reject`.
7. `priority`: Set `"high"` ONLY for major headline festivals covered broadly (e.g. Durga Puja, Kharchi Puja, celebrity headliner days); set `"low"` for generic long multi-week promo fests or fairs (>5 days) without a specific artist highlight; otherwise `"normal"`.
8. Keep `title` crisp and clean (no " - The Sentinel" or site suffixes).
"""


def _canonical_url(url: str) -> str:
    """Strip tracking query params (?ref=faq, utm_*, fbclid) for cross-source deduplication."""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        p = urllib.parse.urlparse(u)
        qs = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not k.lower().startswith(("utm_", "ref", "fbclid", "gclid"))]
        return urllib.parse.urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", p.params, urllib.parse.urlencode(qs), ""))
    except Exception:
        return u


_OUTSIDE_TRIPURA_RE = re.compile(r"\b(dhaka|sylhet|sreemangal|habiganj|chittagong|bangladesh|guwahati|shillong|kolkata|new delhi|mumbai|bengaluru)\b", re.I)


def _valid_iso_date(s: str | None) -> str | None:
    if not s or not isinstance(s, str):
        return None
    s = s.strip()[:10]
    try:
        date.fromisoformat(s)
        return s
    except Exception:
        return None


AUTO_PUBLISH_SCORE = 85
_TRUSTED_LOCAL_PRESS = (
    "tripuratimes.com", "enewstime.in", "tripurastarnews.com", "tripurachronicle.in",
    "firstdespatch.com", "northeasttoday.in", "eastmojo.com", "nenow.in", "aninews.in",
    "indiatodayne.in", "tripurainfo.com", "newsonair.gov.in", "tripura.gov.in",
)


def _compute_festival_score(rec: dict) -> int:
    sc = int(rec.get("source_count") or 1) * 25
    if rec.get("priority") == "high":
        sc += 25
    elif rec.get("priority") == "normal":
        sc += 10
    else:
        sc -= 15
    if rec.get("tier") in ("ticketing", "official-venue/govt", "aggregator"):
        sc += 20
    elif any(d in (rec.get("domain") or "") for d in _TRUSTED_LOCAL_PRESS):
        sc += 10
    if rec.get("venue") and rec["venue"].lower() not in ("agartala", "tripura"):
        sc += 10
    if rec.get("artists") or rec.get("time"):
        sc += 5
    if rec.get("suggested_status") == "confirmed" and rec.get("date"):
        sc += 10
    return max(0, sc)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _fetch_image_b64(url: str) -> tuple[str, str] | None:
    if not url or not url.startswith("http"):
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            ctype = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0]
            if not ctype.startswith("image/"):
                return None
            data = r.read(1_500_000)
            return ctype, base64.b64encode(data).decode("ascii")
    except Exception:
        return None


GEMINI_MODEL_POOL = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
    "gemini-flash-latest",
    "gemini-3.1-flash-lite-preview",
)


def _call_gemini(prompt_json: str, images: list[tuple[str, str, str]], api_key: str, rotate_offset: int = 0) -> tuple[dict, str]:
    pref = os.environ.get("AI_MODEL", "").strip()
    pool = list(GEMINI_MODEL_POOL)
    if rotate_offset:
        k = rotate_offset % len(pool)
        pool = pool[k:] + pool[:k]
    candidates = [pref] if pref.startswith("gemini-") else []
    for alt in pool:
        if alt not in candidates:
            candidates.append(alt)

    parts = [{"text": SYSTEM_PROMPT + "\n\nTODAY: " + date.today().isoformat() + "\n\nRAW CANDIDATES:\n" + prompt_json}]
    for cid, mime, b64 in images[:6]:
        parts.append({"text": f"Poster image for {cid}:"})
        parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    body = json.dumps({
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }).encode("utf-8")

    last_err: Exception | None = None
    for pass_idx in range(2):
        for model in candidates:
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
            req = urllib.request.Request(endpoint, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    res = json.loads(r.read().decode("utf-8"))
                txt = res["candidates"][0]["content"]["parts"][0]["text"]
                return _parse_json_response(txt), model
            except Exception as e:
                last_err = e
                code = getattr(e, "code", None)
                if code in (429, 503):
                    ra = None
                    if hasattr(e, "headers") and e.headers:
                        ra = e.headers.get("Retry-After")
                    wait_s = min(20.0, max(2.0, float(ra))) if (ra and str(ra).isdigit()) else (3.0 if pass_idx == 0 else 8.0)
                    time.sleep(wait_s)
                    continue
        if pass_idx == 0 and getattr(last_err, "code", None) in (429, 503):
            time.sleep(15.0)
            continue
        break
    raise last_err or RuntimeError("Gemini call failed")


def _call_openai_compat(
    prompt_json: str,
    images: list[tuple[str, str, str]],
    api_key: str,
    base_url: str,
    model: str,
) -> tuple[dict, str]:
    base = base_url.rstrip("/")
    if images:
        user_content = [{"type": "text", "text": f"TODAY: {date.today().isoformat()}\n\nRAW CANDIDATES:\n{prompt_json}"}]
        for cid, mime, b64 in images[:6]:
            user_content.append({"type": "text", "text": f"Poster image for {cid}:"})
            user_content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    else:
        user_content = f"TODAY: {date.today().isoformat()}\n\nRAW CANDIDATES:\n{prompt_json}"

    candidates: list[str] = []
    if "openrouter.ai" in base:
        # Strictly $0.00 free non-GPT, non-Llama models only
        for m_cand in (
            model,
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "liquid/lfm-3-1.7b:free",
        ):
            if m_cand.endswith(":free") and m_cand not in candidates:
                candidates.append(m_cand)
    else:
        candidates.append(model)

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    if "openrouter.ai" in base:
        headers["HTTP-Referer"] = "https://github.com/utsav-agartala-calendar"
        headers["X-Title"] = "Utsav Agartala Calendar"

    last_err: Exception | None = None
    for m_try in candidates:
        for use_json_fmt in ([False] if (":free" in m_try or m_try == "openrouter/free") else [True, False]):
            payload = {
                "model": m_try,
                "temperature": 0.1,
                "max_tokens": 4096,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT + "\nRespond with valid JSON ONLY."},
                    {"role": "user", "content": user_content},
                ],
            }
            if "openrouter.ai" in base:
                payload["reasoning"] = {"effort": "low"}
            if use_json_fmt:
                payload["response_format"] = {"type": "json_object"}
            req = urllib.request.Request(f"{base}/chat/completions", data=json.dumps(payload).encode("utf-8"), headers=headers)
            t_req = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    chunks = []
                    while True:
                        if time.monotonic() - t_req > 55:
                            raise TimeoutError(f"Wall-clock 55s deadline exceeded on {m_try}")
                        blk = r.read1(4096) if hasattr(r, "read1") else r.read(4096)
                        if not blk:
                            break
                        chunks.append(blk)
                    res = json.loads(b"".join(chunks).decode("utf-8"))
                txt = (res["choices"][0]["message"].get("content") or "").strip()
                if not txt:
                    raise ValueError(f"Empty content from {m_try}")
                return _parse_json_response(txt), res.get("model") or m_try
            except Exception as e:
                last_err = e
                # Only retry without response_format on same model for 400; move to next candidate on 402/404/429/timeout
                code = getattr(e, "code", None)
                if code == 400 and use_json_fmt:
                    continue
                break
    raise last_err or RuntimeError("All AI models failed")


def _fallback_curate(items: list[dict], today: date) -> list[dict]:
    """Deterministic safety fallback when no AI API key is configured."""
    out = []
    bad_titles = re.compile(r"\b(viral post|joining|movie|showtimes?|now showing|wikipedia|google maps|places to visit|tpsc|arrest|seized|flipkart|salary hike)\b", re.I)
    for it in items:
        tl = (it.get("title") or "").strip()
        if not tl or bad_titles.search(tl) or it.get("fetch_status") == "gnews_unresolved":
            continue
        blob = (tl + " " + (it.get("text_excerpt") or "")).lower()
        if "agartala" not in blob and "tripura" not in tl.lower():
            continue
        dt = it.get("date_hint")
        dec = "pending" if (dt and it.get("date_source") in ("json-ld", "explicit") and dt >= today.isoformat()) else "needs_verification"
        out.append({
            "source_ids": [it["id"]],
            "decision": dec,
            "title": tl,
            "date": dt,
            "end_date": it.get("end_date_hint"),
            "time": it.get("time_hint"),
            "venue": it.get("venue_hint") or "Agartala",
            "scope": "agartala" if "agartala" in blob else "tripura-state",
            "category": "community",
            "suggested_status": "confirmed",
            "basis": "Fallback deterministic pre-filter (set GEMINI_API_KEY or OPENAI_API_KEY for full AI curation)",
        })
    return out


def main():
    _load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-ai", action="store_true", help="skip LLM call and use lightweight fallback filter")
    ap.add_argument("--max-items", type=int, default=60)
    ap.add_argument("--batch-size", type=int, default=0, help="0 = auto (single combined pass for Gemini/OpenAI, 10 for OpenRouter free)")
    args = ap.parse_args()

    today = date.today()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # Combine health across crawlers for Job 7 watchdog
    merged_health = {}
    raw_items = []
    for fname in ("google_news_events.json", "bing_ticketing_events.json", "social_pending.json"):
        doc = _read_json(OUTPUT_DIR / fname, {})
        for dom, h in (doc.get("health") or {}).items():
            cur = merged_health.setdefault(dom, {"attempts": 0, "ok": 0, "errors": [], "statuses": []})
            cur["attempts"] += h.get("attempts", 0)
            cur["ok"] += h.get("ok", 0)
            cur["errors"] = (cur["errors"] + h.get("errors", []))[:25]
            cur["statuses"] = cur["statuses"] + h.get("statuses", [])
        raw_items.extend(doc.get("events", []))

    (OUTPUT_DIR / "sources.json").write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "health": merged_health,
    }, indent=2, ensure_ascii=False))

    # Skip URLs already published or reviewed (normalized so ?ref=faq variants match)
    pub_urls = {_canonical_url(e.get("url")) for e in _read_json(PUBLISHED_FILE, {"events": []}).get("events", []) if e.get("url")}
    dec_urls = set()
    for d in _read_json(REVIEW_DECISIONS_FILE, {"decisions": {}}).get("decisions", {}).values():
        if d.get("url"):
            dec_urls.add(_canonical_url(d["url"]))

    by_id, deduped_raw = {}, []
    seen_u = set()
    for it in raw_items:
        u = it.get("url") or ""
        cu = _canonical_url(u)
        if not cu or cu in seen_u or cu in pub_urls or cu in dec_urls:
            continue
        if it.get("fetch_status") == "gnews_unresolved":
            continue
        seen_u.add(cu)
        if not it.get("id"):
            it["id"] = f"cand_{len(deduped_raw)}"
        by_id[it["id"]] = it
        deduped_raw.append(it)

    batch = deduped_raw[:args.max_items]
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not openrouter_key and openai_key.startswith("sk-or-"):
        openrouter_key = openai_key
        openai_key = ""

    eff_batch_size = args.batch_size if args.batch_size > 0 else (25 if (gemini_key or openai_key) else 10)
    excerpt_lim = 3000 if (gemini_key or openai_key) else 600
    used_modes: list[str] = []
    curated = []
    if batch and not args.no_ai and (gemini_key or openrouter_key or openai_key):
        for b_idx, start in enumerate(range(0, len(batch), max(1, eff_batch_size))):
            if b_idx > 0:
                time.sleep(2.5)
            chunk = batch[start:start + max(1, eff_batch_size)]
            compact = [{
                "id": x["id"],
                "title": x.get("title", ""),
                "url": x.get("url", ""),
                "domain": x.get("domain", ""),
                "tier": x.get("tier", ""),
                "origin": x.get("origin", ""),
                "published": x.get("published"),
                "date_hint": x.get("date_hint"),
                "end_date_hint": x.get("end_date_hint"),
                "time_hint": x.get("time_hint"),
                "venue_hint": x.get("venue_hint"),
                "has_jsonld": x.get("has_jsonld", False),
                "poster_image": x.get("poster_image", ""),
                "excerpt": (x.get("text_excerpt") or "")[:excerpt_lim],
            } for x in chunk]
            prompt_json = json.dumps(compact, ensure_ascii=False)
            images = []
            for x in chunk:
                if x.get("tier") == "social" and x.get("poster_image"):
                    img = _fetch_image_b64(x["poster_image"])
                    if img:
                        images.append((x["id"], img[0], img[1]))

            try:
                if gemini_key:
                    res, actual_model = _call_gemini(prompt_json, images, gemini_key, rotate_offset=b_idx)
                    m_used = f"gemini:{actual_model}"
                elif openrouter_key:
                    model = os.environ.get("AI_MODEL", "nvidia/nemotron-3.5-super-vl:free")
                    if not model.endswith(":free"):
                        model = "nvidia/nemotron-3.5-super-vl:free"
                    base = os.environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
                    res, actual_model = _call_openai_compat(prompt_json, images, openrouter_key, base, model)
                    m_used = f"openrouter:{actual_model}"
                else:
                    model = os.environ.get("AI_MODEL", "gpt-4o-mini")
                    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
                    res, actual_model = _call_openai_compat(prompt_json, images, openai_key, base, model)
                    m_used = f"openai:{actual_model}"
                curated.extend(res.get("curated", []))
                if m_used not in used_modes:
                    used_modes.append(m_used)
                print(f"Batch {start}-{start+len(chunk)} -> {m_used} ({len(res.get('curated', []))} curated)", flush=True)
            except Exception as e:
                print(f"Batch {start}-{start+len(chunk)} AI call failed ({e}); using fallback for this batch only.", flush=True)
                curated.extend(_fallback_curate(chunk, today))
                if "partial_fallback" not in used_modes:
                    used_modes.append("partial_fallback")
    else:
        curated = _fallback_curate(batch, today)
        used_modes.append("fallback")
    used_mode = "+".join(used_modes) if used_modes else "fallback"

    pub_doc = _read_json(PUBLISHED_FILE, {"events": []})
    pub_events = pub_doc.setdefault("events", [])
    pub_id_set = {e.get("id") for e in pub_events}
    dec_doc = _read_json(REVIEW_DECISIONS_FILE, {"decisions": {}})
    decisions = dec_doc.setdefault("decisions", {})

    pending, needs, auto_published, rejected_n = [], [], [], 0
    for c in curated:
        dec = c.get("decision")
        if dec == "reject":
            rejected_n += 1
            continue
        sids = [sid for sid in (c.get("source_ids") or []) if sid in by_id]
        if not sids:
            continue
        src_objs = [by_id[sid] for sid in sids]
        primary = src_objs[0]
        dt_clean = _valid_iso_date(c.get("date"))
        end_clean = _valid_iso_date(c.get("end_date"))
        venue_clean = (c.get("venue") or primary.get("venue_hint") or "").strip()
        title_clean = (c.get("title") or primary.get("title") or "").strip()
        artists_clean = (c.get("artists") or "").strip()
        desc_clean = (c.get("description") or "").strip()
        if _OUTSIDE_TRIPURA_RE.search(f"{title_clean} {venue_clean}"):
            rejected_n += 1
            continue

        rec = {
            "title": title_clean,
            "description": desc_clean,
            "artists": artists_clean,
            "date": dt_clean,
            "end_date": end_clean,
            "time": c.get("time"),
            "venue": venue_clean,
            "scope": c.get("scope") if c.get("scope") in ("agartala", "tripura-state") else "agartala",
            "category": c.get("category") or "community",
            "url": primary.get("url", ""),
            "domain": primary.get("domain", ""),
            "tier": primary.get("tier", ""),
            "sources": sorted({f"{x.get('domain','')}|{x.get('url','')}" for x in src_objs if x.get("url")}),
            "source_count": len({x.get("domain", "") for x in src_objs if x.get("domain")}),
            "poster_image": next((x.get("poster_image") for x in src_objs if x.get("poster_image")), ""),
            "origin": primary.get("origin", ""),
            "suggested_status": "expected" if c.get("suggested_status") == "expected" else "confirmed",
            "priority": c.get("priority") if c.get("priority") in ("high", "normal", "low") else "normal",
            "reasons": [c.get("basis")] if c.get("basis") else [],
            "curated_by": used_mode,
        }
        rec["score"] = _compute_festival_score(rec)

        # Auto-publish ONLY if very high rank (>= 85), >= 2 independent sources, confirmed, valid date & venue
        if (
            dec == "pending"
            and rec["date"]
            and rec["url"]
            and rec["venue"]
            and rec["suggested_status"] == "confirmed"
            and rec["source_count"] >= 2
            and rec["score"] >= AUTO_PUBLISH_SCORE
        ):
            eid = "city_" + hashlib.sha256(f"{title_clean.lower()}|{rec['date']}|{rec['url']}".encode()).hexdigest()[:12]
            if eid not in pub_id_set:
                pub_rec = {
                    "id": eid,
                    "title": title_clean,
                    "description": desc_clean,
                    "artists": artists_clean,
                    "date": rec["date"],
                    "end_date": end_clean,
                    "time": rec["time"],
                    "venue": venue_clean,
                    "locality": "Agartala",
                    "scope": rec["scope"],
                    "category": rec["category"],
                    "status": "confirmed",
                    "confidence": "high",
                    "priority": rec["priority"],
                    "rank_score": rec["score"],
                    "approved": True,
                    "url": rec["url"],
                    "domain": rec["domain"],
                    "sources": rec["sources"],
                    "source_count": rec["source_count"],
                    "basis": (c.get("basis") or "").strip(),
                    "poster_image": rec["poster_image"],
                    "notes": "",
                    "year": int(rec["date"][:4]),
                    "verified_by": "auto_rank_high",
                    "approved_at": datetime.now().isoformat(timespec="seconds"),
                }
                pub_events.append(pub_rec)
                pub_id_set.add(eid)
                decisions[eid] = {"decision": "approved", "status": "confirmed", "at": pub_rec["approved_at"], "title": title_clean, "url": rec["url"], "auto": True}
            auto_published.append(rec)
            continue

        if dec == "pending" and rec["date"] and rec["url"]:
            rec["status"] = "pending_human_approval"
            pending.append(rec)
        else:
            rec["status"] = "needs_verification"
            needs.append(rec)

    pending.sort(key=lambda x: (-x.get("score", 0), x.get("date") or "9999"))
    needs.sort(key=lambda x: (-x.get("score", 0), x.get("date") or "9999"))

    if auto_published:
        PUBLISHED_FILE.write_text(json.dumps(pub_doc, indent=2, ensure_ascii=False))
        REVIEW_DECISIONS_FILE.write_text(json.dumps(dec_doc, indent=2, ensure_ascii=False))
        try:
            from job6_publish import publish_bundle
            publish_bundle()
        except Exception as e:
            print(f"Warning: auto-publish bundle rebuild failed ({e})")

    def dump(name, data):
        (OUTPUT_DIR / name).write_text(json.dumps({
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "curated_by": used_mode,
            "count": len(data),
            "events": data,
        }, indent=2, ensure_ascii=False))

    dump("pending_events.json", pending)
    dump("needs_verification.json", needs)

    lines = [
        f"# AI Curator Report — {today.isoformat()}",
        f"- Mode: `{used_mode}` · Raw candidates checked: {len(batch)}",
        f"- Auto-published (high rank ≥ {AUTO_PUBLISH_SCORE}, ≥2 sources): **{len(auto_published)}**",
        f"- Ready for Job 5 approval (`pending_events.json`, ranked): **{len(pending)}**",
        f"- Needs verification (`needs_verification.json`): **{len(needs)}**",
        f"- Filtered/rejected by AI: **{rejected_n}**\n",
        "## Pending Approval (Ranked)",
    ] + [
        f"- **[Score {p.get('score', 0)}] {p.get('date')} — {p['title']}** ({p.get('suggested_status')}) · {p.get('venue') or 'Agartala'}" + (f" · Artists: {p['artists']}" if p.get("artists") else "") + f" · {p['url']}"
        for p in pending
    ]
    (OUTPUT_DIR / "report.md").write_text("\n".join(lines) + "\n")
    print(f"AI Curator ({used_mode}): checked={len(batch)} -> auto_published={len(auto_published)}, pending={len(pending)}, needs={len(needs)}, rejected={rejected_n}")


if __name__ == "__main__":
    main()
