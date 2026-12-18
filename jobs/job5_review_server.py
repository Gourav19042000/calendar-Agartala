#!/usr/bin/env python3
"""
Job 5 — Protected Human Approval & Local Publish Server.

Serves:
  * Public calendar (`index.html` + `data/published_events.json` + `/api/published` + `POST /api/report`)
  * Protected Approval Studio (`admin.html` + `/api/admin/*` protected by `UTSAV_ADMIN_TOKEN`)

Never modifies published events without an authenticated human action. Every approve /
unpublish automatically triggers Job 6 (`publish_bundle`) to update `data/events.js`.

Run:
  python3 jobs/job5_review_server.py [--port 8787]
  UTSAV_ADMIN_TOKEN=mysecret python3 jobs/job5_review_server.py
"""
from __future__ import annotations
import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DATA_DIR, HOLIDAYS_FILE, JOBS_DIR, OUTPUT_DIR, PUBLISHED_FILE,
    REPORTS_FILE, REVIEW_DECISIONS_FILE, ROOT_DIR,
)
from job6_publish import publish_bundle  # noqa: E402

ADMIN_TOKEN = os.environ.get("UTSAV_ADMIN_TOKEN", "utsav2027")

ALLOWED_JOBS = {
    "job_google_news": [sys.executable, str(JOBS_DIR / "job_google_news.py"), "--days-back", "7", "--max-fetch", "50"],
    "job_bing_ticketing": [sys.executable, str(JOBS_DIR / "job_bing_ticketing.py"), "--max-fetch", "50"],
    "ai_curator": [sys.executable, str(JOBS_DIR / "ai_curator.py")],
    "job2_social": [sys.executable, str(JOBS_DIR / "job2_social.py"), "collect", "--max-fetch", "40"],
    "job6_publish": [sys.executable, str(JOBS_DIR / "job6_publish.py")],
    "job7_watchdog": [sys.executable, str(JOBS_DIR / "job7_watchdog.py")],
    "run_full_pipeline": [
        sys.executable, "-c",
        (
            "import subprocess, sys; "
            "cmds = ["
            "[sys.executable, 'jobs/job2_social.py', 'collect', '--max-fetch', '40'], "
            "[sys.executable, 'jobs/job_google_news.py', '--days-back', '7', '--max-fetch', '40'], "
            "[sys.executable, 'jobs/job_bing_ticketing.py', '--max-fetch', '40'], "
            "[sys.executable, 'jobs/ai_curator.py'], "
            "[sys.executable, 'jobs/job7_watchdog.py', '--strict-fail-on-zero']"
            "]; "
            "[subprocess.run(c, check=True) for c in cmds]"
        ),
    ],
}


def infer_category(title: str, blob: str = "") -> str:
    t = (title + " " + blob).lower()
    if any(k in t for k in ("concert", "music", "singer", "sangeet", "band", "dj", "classical")):
        return "concert"
    if any(k in t for k in ("comedy", "stand-up", "standup", "latent", "theatre", "drama", "film", "literature")):
        return "cultural"
    if any(k in t for k in ("book fair", "boimela", "expo", "trade fair", "exhibition", "haat", "mela", "orange festival")):
        return "fair"
    if any(k in t for k in ("marathon", "race", "championship", "tournament", "sports", "football", "cricket")):
        return "sports"
    if any(k in t for k in ("youth parliament", "youth festival", "summit", "conclave", "college")):
        return "youth"
    if any(k in t for k in ("puja", "carnival", "gomon", "gaman", "festival", "utsav", "garba", "promo fest")):
        return "festival"
    return "community"


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def _make_id(title: str, dt: str, url: str) -> str:
    raw = f"{title.strip().lower()}|{dt or ''}|{url.strip()}"
    return "city_" + hashlib.sha256(raw.encode()).hexdigest()[:12]


def gather_queues() -> dict:
    decisions = _read_json(REVIEW_DECISIONS_FILE, {"decisions": {}})["decisions"]
    published = _read_json(PUBLISHED_FILE, {"events": []})["events"]
    pub_ids = {e["id"] for e in published}
    pub_urls = {e.get("url", "") for e in published}

    review_items = []
    seen_keys = set()

    def add_items(path: Path, bucket: str, default_status: str):
        data = _read_json(path, {})
        for ev in data.get("events", []):
            title = (ev.get("title") or "").strip()
            url = (ev.get("url") or "").strip()
            dt = ev.get("date") or ev.get("approx_date") or ""
            eid = ev.get("id") or _make_id(title, dt, url)
            key = (title.lower(), dt, url)
            if not title or key in seen_keys:
                continue
            seen_keys.add(key)
            dec = decisions.get(eid, {})
            if eid in pub_ids or url in pub_urls or dec.get("decision") in ("approved", "rejected"):
                continue
            review_items.append({
                "id": eid,
                "bucket": bucket,
                "title": title,
                "date": ev.get("date") or ev.get("approx_date") or "",
                "end_date": ev.get("end_date") or "",
                "time": ev.get("time") or "",
                "venue": ev.get("venue") or "",
                "artists": ev.get("artists") or "",
                "description": ev.get("description") or "",
                "locality": ev.get("locality") or "Agartala",
                "scope": ev.get("scope") or "agartala",
                "category": ev.get("category") or infer_category(title, ev.get("venue", "")),
                "url": url,
                "domain": ev.get("domain") or "",
                "tier": ev.get("tier") or "",
                "score": ev.get("score") or ev.get("prominence") or 0,
                "score_reasons": ev.get("score_reasons") or [],
                "reasons": ev.get("reasons") or ([ev.get("rationale")] if ev.get("rationale") else []),
                "sources": ev.get("sources") or ([f"{ev.get('domain','')}|{url}"] if url else []),
                "source_count": ev.get("source_count") or 1,
                "date_source": ev.get("date_source") or ("pattern" if bucket == "expected_2027" else ""),
                "poster_image": ev.get("poster_image") or "",
                "origin": ev.get("origin") or bucket,
                "suggested_status": ev.get("suggested_status") or default_status,
                "priority": ev.get("priority") or "normal",
                "expected_date_label": ev.get("expected_date") or "",
                "years_observed": ev.get("years_observed") or [],
            })

    add_items(OUTPUT_DIR / "pending_events.json", "ai_pending", "confirmed")
    add_items(OUTPUT_DIR / "needs_verification.json", "ai_needs", "confirmed")
    add_items(OUTPUT_DIR / "social_pending.json", "job2_social_raw", "confirmed")
    review_items.sort(key=lambda x: (-int(x.get("score") or 0), x.get("date") or "9999"))

    reports = _read_json(REPORTS_FILE, {"reports": []}).get("reports", [])
    watchdog = _read_json(OUTPUT_DIR / "watchdog.json", {})
    sources = _read_json(OUTPUT_DIR / "sources.json", {})
    watchlist = _read_json(JOBS_DIR / "watchlist.json", {"instagram": [], "facebook_pages": []})
    dropbox_file = JOBS_DIR / "social_links.txt"
    dropbox_links = []
    if dropbox_file.exists():
        dropbox_links = [l.strip() for l in dropbox_file.read_text().splitlines() if l.strip() and not l.strip().startswith("#")]

    return {
        "review_items": review_items,
        "published": published,
        "reports": reports,
        "decisions": decisions,
        "watchdog": watchdog,
        "sources": sources,
        "watchlist": watchlist,
        "dropbox_links": dropbox_links,
    }


def apply_decision(payload: dict) -> tuple[bool, str, dict]:
    action = payload.get("action", "")
    item = payload.get("item") or {}
    decisions_doc = _read_json(REVIEW_DECISIONS_FILE, {"decisions": {}})
    decisions = decisions_doc.setdefault("decisions", {})
    pub_doc = _read_json(PUBLISHED_FILE, {"events": []})
    pub_events = pub_doc.setdefault("events", [])

    if action in ("approve_confirmed", "approve_expected"):
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        dt = (item.get("date") or "").strip()
        if not title:
            return False, "Title is required.", {}
        if not url:
            return False, "Source URL is required (no source = no listing).", {}
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
            return False, "Valid YYYY-MM-DD date is required.", {}

        end_dt = (item.get("end_date") or "").strip() or None
        if end_dt and not re.match(r"^\d{4}-\d{2}-\d{2}$", end_dt):
            return False, "End date must be YYYY-MM-DD.", {}

        eid = item.get("id") or _make_id(title, dt, url)
        status = "confirmed" if action == "approve_confirmed" else "expected"
        confidence = (
            "pattern" if status == "expected"
            else ("high" if int(item.get("source_count") or 1) >= 2 or item.get("tier") in ("ticketing", "official-venue/govt", "aggregator") else "medium")
        )
        domain = item.get("domain") or urllib.parse.urlparse(url).netloc.lower().lstrip("www.")
        record = {
            "id": eid,
            "title": title,
            "date": dt,
            "end_date": end_dt,
            "time": (item.get("time") or "").strip() or None,
            "venue": (item.get("venue") or "").strip(),
            "artists": (item.get("artists") or "").strip(),
            "description": (item.get("description") or "").strip(),
            "locality": (item.get("locality") or "Agartala").strip(),
            "scope": item.get("scope") if item.get("scope") in ("agartala", "tripura-state") else "agartala",
            "category": item.get("category") or infer_category(title, item.get("venue", "")),
            "status": status,
            "confidence": confidence,
            "priority": item.get("priority") if item.get("priority") in ("high", "normal", "low") else ("high" if int(item.get("source_count") or 1) >= 4 and (item.get("category") or "") == "festival" else "normal"),
            "approved": True,
            "url": url,
            "domain": domain,
            "sources": item.get("sources") or [f"{domain}|{url}"],
            "source_count": int(item.get("source_count") or 1),
            "basis": (item.get("basis") or item.get("expected_date_label") or "").strip(),
            "poster_image": (item.get("poster_image") or "").strip(),
            "notes": (item.get("notes") or "").strip(),
            "year": int(dt[:4]),
            "verified_by": "human",
            "approved_at": datetime.now().isoformat(timespec="seconds"),
        }
        pub_events = [e for e in pub_events if e.get("id") != eid]
        pub_events.append(record)
        pub_doc["events"] = pub_events
        _write_json(PUBLISHED_FILE, pub_doc)

        decisions[eid] = {"decision": "approved", "status": status, "at": record["approved_at"], "title": title}
        _write_json(REVIEW_DECISIONS_FILE, decisions_doc)
        publish_bundle()
        return True, f"Approved and published ({status}): {title}", record

    if action == "reject":
        eid = item.get("id") or _make_id(item.get("title", ""), item.get("date", ""), item.get("url", ""))
        decisions[eid] = {
            "decision": "rejected",
            "url": item.get("url", ""),
            "reason": (payload.get("reason") or "Rejected during Job 5 review").strip(),
            "at": datetime.now().isoformat(timespec="seconds"),
            "title": item.get("title", ""),
        }
        _write_json(REVIEW_DECISIONS_FILE, decisions_doc)
        return True, "Rejected item recorded.", {}

    if action == "edit_published":
        eid = (item.get("id") or payload.get("id") or "").strip()
        match = next((e for e in pub_events if e.get("id") == eid), None)
        if not match:
            return False, "Published event not found.", {}
        title = (item.get("title") or match.get("title") or "").strip()
        dt = (item.get("date") or match.get("date") or "").strip()
        end_dt = (item.get("end_date") or "").strip() or None
        url = (item.get("url") or match.get("url") or "").strip()
        if not title:
            return False, "Festival / event name is required.", {}
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
            return False, "Valid YYYY-MM-DD start date is required.", {}
        if end_dt and not re.match(r"^\d{4}-\d{2}-\d{2}$", end_dt):
            return False, "End date must be YYYY-MM-DD.", {}
        if not url:
            return False, "Source URL is required.", {}
        match.update({
            "title": title,
            "description": (item.get("description") or "").strip(),
            "artists": (item.get("artists") or "").strip(),
            "venue": (item.get("venue") or "").strip(),
            "date": dt,
            "end_date": end_dt,
            "time": (item.get("time") or "").strip() or None,
            "category": item.get("category") or match.get("category") or "community",
            "scope": item.get("scope") if item.get("scope") in ("agartala", "tripura-state") else match.get("scope", "agartala"),
            "url": url,
            "basis": (item.get("basis") or "").strip(),
            "year": int(dt[:4]),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        _write_json(PUBLISHED_FILE, pub_doc)
        publish_bundle()
        return True, f"Updated festival: {title}", match

    if action == "unpublish":
        eid = item.get("id") or payload.get("id")
        pub_doc["events"] = [e for e in pub_events if e.get("id") != eid]
        _write_json(PUBLISHED_FILE, pub_doc)
        if eid in decisions:
            del decisions[eid]
            _write_json(REVIEW_DECISIONS_FILE, decisions_doc)
        publish_bundle()
        return True, f"Unpublished {eid}.", {}

    if action == "resolve_report":
        rid = payload.get("report_id")
        rep_doc = _read_json(REPORTS_FILE, {"reports": []})
        for r in rep_doc.get("reports", []):
            if r.get("id") == rid:
                r["status"] = payload.get("status", "resolved")
                r["resolved_at"] = datetime.now().isoformat(timespec="seconds")
        _write_json(REPORTS_FILE, rep_doc)
        return True, "Report updated.", {}

    return False, f"Unknown action: {action}", {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep terminal clean

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0 or n > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _is_authed(self) -> bool:
        tok = self.headers.get("X-Admin-Token", "")
        return bool(tok) and hmac.compare_digest(tok, ADMIN_TOKEN)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/published":
            pub = _read_json(PUBLISHED_FILE, {"count": 0, "events": []})
            hol = _read_json(HOLIDAYS_FILE, {"holidays": []})
            return self._send_json(200, {"published": pub, "holidays": hol.get("holidays", [])})

        if path == "/api/admin/queues":
            if not self._is_authed():
                return self._send_json(401, {"error": "Unauthorized"})
            return self._send_json(200, gather_queues())

        # Static file serving constrained strictly inside ROOT_DIR
        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (ROOT_DIR / rel).resolve()
        try:
            target.relative_to(ROOT_DIR.resolve())
        except ValueError:
            return self._send_json(403, {"error": "Forbidden"})
        if not target.exists() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        mime, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_body()

        if path == "/api/report":
            event_id = (body.get("event_id") or "").strip()
            reason = (body.get("reason") or "").strip()
            sugg = (body.get("suggested_correction") or "").strip()
            note = (body.get("reporter_note") or "").strip()
            if not event_id or not (3 <= len(reason) <= 500):
                return self._send_json(400, {"error": "Provide event_id and reason (3-500 chars)."})
            pub = _read_json(PUBLISHED_FILE, {"events": []})
            match = next((e for e in pub.get("events", []) if e.get("id") == event_id), None)
            if not match:
                return self._send_json(404, {"error": "Event not found in published list."})
            rep_doc = _read_json(REPORTS_FILE, {"reports": []})
            rep_id = "rep_" + hashlib.sha256(f"{event_id}|{datetime.now().isoformat()}".encode()).hexdigest()[:10]
            rep_doc.setdefault("reports", []).append({
                "id": rep_id,
                "event_id": event_id,
                "event_title": match.get("title", ""),
                "event_date": match.get("date", ""),
                "reason": reason[:500],
                "suggested_correction": sugg[:500],
                "suggested_fields": body.get("suggested_fields") if isinstance(body.get("suggested_fields"), dict) else {},
                "reporter_note": note[:500],
                "status": "open",
                "created_at": datetime.now().isoformat(timespec="seconds"),
            })
            _write_json(REPORTS_FILE, rep_doc)
            return self._send_json(201, {"ok": True, "report_id": rep_id})

        if path == "/api/admin/auth":
            tok = body.get("token", "")
            if tok and hmac.compare_digest(tok, ADMIN_TOKEN):
                return self._send_json(200, {"ok": True})
            return self._send_json(401, {"ok": False, "error": "Invalid admin token"})

        if not self._is_authed():
            return self._send_json(401, {"error": "Unauthorized"})

        if path == "/api/admin/decide":
            ok, msg, rec = apply_decision(body)
            return self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "record": rec})

        if path == "/api/admin/social_add":
            links = body.get("links") or []
            ig = body.get("instagram") or []
            fb = body.get("facebook_pages") or []
            dropbox = JOBS_DIR / "social_links.txt"
            existing = dropbox.read_text() if dropbox.exists() else "# Paste Instagram/Facebook post, reel or event URLs here\n"
            lines_cur = set(l.strip() for l in existing.splitlines() if l.strip())
            added_links = 0
            with dropbox.open("a") as f:
                for u in links:
                    u = str(u).strip()
                    if u.startswith(("http://", "https://")) and u not in lines_cur:
                        f.write(u + "\n")
                        lines_cur.add(u)
                        added_links += 1
            wl_path = JOBS_DIR / "watchlist.json"
            wl = _read_json(wl_path, {"instagram": [], "facebook_pages": [], "discovered_post_urls": []})
            if ig:
                wl["instagram"] = sorted(set(wl.get("instagram", [])) | {str(x).strip().lstrip("@").lower() for x in ig if str(x).strip()})
            if fb:
                wl["facebook_pages"] = sorted(set(wl.get("facebook_pages", [])) | {str(x).strip() for x in fb if str(x).strip()})
            _write_json(wl_path, wl)
            return self._send_json(200, {"ok": True, "added_links": added_links, "watchlist": wl})

        if path == "/api/admin/run_job":
            job = body.get("job", "")
            cmd = ALLOWED_JOBS.get(job)
            if not cmd:
                return self._send_json(400, {"error": "Unknown job"})
            try:
                res = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=180)
                return self._send_json(200, {
                    "ok": res.returncode == 0,
                    "returncode": res.returncode,
                    "stdout": res.stdout[-3000:],
                    "stderr": res.stderr[-1500:],
                })
            except Exception as e:
                return self._send_json(500, {"ok": False, "error": str(e)})

        return self._send_json(404, {"error": "Not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    publish_bundle()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Utsav server running at http://{args.host}:{args.port}/")
    print(f"  Calendar UI : http://{args.host}:{args.port}/index.html")
    print(f"  Approval UI : http://{args.host}:{args.port}/admin.html  (token: {ADMIN_TOKEN})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
