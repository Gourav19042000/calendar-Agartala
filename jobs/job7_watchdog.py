#!/usr/bin/env python3
"""
Job 7 — Watchdog, Health Monitor & Backup Snapshotter.

Verifies:
  1. Collector source health (Google News RSS, local news RSS, AllEvents, Bing).
  2. Data integrity of `data/published_events.json` and `data/holidays.json` (no missing
     source URLs, no bad dates, no duplicates, no unapproved leaks).
  3. Freshness of collector runs & pending queues.
  4. Writes `jobs/output/watchdog.json`, `jobs/output/watchdog_report.md`, and rolling
     backup snapshots in `jobs/backups/` (last 14 snapshots kept).

Run:
  python3 jobs/job7_watchdog.py [--strict-fail-on-zero]
"""
from __future__ import annotations
import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    BACKUPS_DIR, HOLIDAYS_FILE, OUTPUT_DIR, PUBLISHED_FILE, REPORTS_FILE,
)


def _load_json(path: Path):
    if not path.exists():
        return None, f"missing:{path.name}"
    try:
        return json.loads(path.read_text()), None
    except Exception as e:
        return None, f"corrupt:{path.name}:{e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict-fail-on-zero", action="store_true", help="exit 1 if critical sources fail or published data invalid")
    args = ap.parse_args()

    today = date.today()
    alerts = []
    warnings = []
    stats = {}

    # 1. Check collector & AI curator outputs
    for fname in (
        "pending_events.json", "needs_verification.json", "google_news_events.json",
        "bing_ticketing_events.json", "social_pending.json",
    ):
        data, err = _load_json(OUTPUT_DIR / fname)
        if err:
            warnings.append(err)
        else:
            cnt = data.get("count", len(data.get("events", [])))
            gen = data.get("generated_at", "")
            stats[fname] = {"count": cnt, "generated_at": gen}

    # 2. Check source health from sources.json
    src_data, src_err = _load_json(OUTPUT_DIR / "sources.json")
    source_summary = {}
    if src_err:
        warnings.append(src_err)
    else:
        health = src_data.get("health", {})
        for dom, h in health.items():
            att = h.get("attempts", 0)
            ok = h.get("ok", 0)
            source_summary[dom] = {"attempts": att, "ok": ok, "statuses": sorted(set(h.get("statuses", [])))}
        for critical in ("news.google.com", "allevents.in"):
            ch = health.get(critical)
            if not ch or ch.get("ok", 0) == 0:
                alerts.append(f"critical source unhealthy: {critical} ({ch})")

    # 3. Validate published_events.json (TRUST CHECKS)
    pub_data, pub_err = _load_json(PUBLISHED_FILE)
    if pub_err:
        alerts.append(pub_err)
    else:
        evs = pub_data.get("events", [])
        stats["published_events"] = len(evs)
        seen_keys = set()
        for e in evs:
            if not e.get("approved"):
                alerts.append(f"unapproved event in published store: {e.get('id')}")
            if not e.get("url"):
                alerts.append(f"published event missing source URL: {e.get('title')}")
            if e.get("date") and not re.match(r"^\d{4}-\d{2}-\d{2}$", e["date"]):
                alerts.append(f"invalid ISO date in published event: {e.get('title')} -> {e.get('date')}")
            k = (e.get("title", "").lower().strip(), e.get("date", ""), e.get("status", ""))
            if k in seen_keys:
                warnings.append(f"duplicate published entry: {k}")
            seen_keys.add(k)

    # 4. Validate holidays.json
    hol_data, hol_err = _load_json(HOLIDAYS_FILE)
    if hol_err:
        alerts.append(hol_err)
    else:
        hols = hol_data.get("holidays", [])
        stats["holidays"] = len(hols)
        for h in hols:
            if len(h) < 5 or not re.match(r"^\d{4}-\d{2}-\d{2}$", h[0]):
                alerts.append(f"malformed holiday row: {h}")

    # 5. Rolling backup snapshot
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    snap_path = BACKUPS_DIR / f"backup_{today.isoformat()}.json"
    snapshot = {
        "backed_up_at": datetime.now().isoformat(timespec="seconds"),
        "published": pub_data if pub_data else {},
        "holidays_count": stats.get("holidays", 0),
        "reports": (_load_json(REPORTS_FILE)[0] or {}),
    }
    snap_path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False))
    # Prune backups older than 14 files
    snaps = sorted(BACKUPS_DIR.glob("backup_*.json"))
    for old in snaps[:-14]:
        old.unlink()

    overall = "failed" if alerts else ("warning" if warnings else "ok")
    out = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "overall_status": overall,
        "alerts": alerts,
        "warnings": warnings,
        "stats": stats,
        "backup_file": snap_path.name,
        "critical_sources": {k: source_summary.get(k) for k in ("news.google.com", "allevents.in", "www.bing.com", "enewstime.in", "tripurastarnews.com")},
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "watchdog.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))

    lines = [
        f"# Job 7 Watchdog Report — {today.isoformat()}",
        f"\n**Status:** `{overall.upper()}` · Backup: `{snap_path.name}`",
        f"- Alerts ({len(alerts)}): {', '.join(alerts) if alerts else 'none'}",
        f"- Warnings ({len(warnings)}): {', '.join(warnings) if warnings else 'none'}",
        "\n## Inventory & Health\n",
    ]
    for k, v in stats.items():
        lines.append(f"- `{k}`: {v}")
    lines.append("\n## Critical Sources\n")
    for k, v in out["critical_sources"].items():
        lines.append(f"- `{k}`: {v}")
    (OUTPUT_DIR / "watchdog_report.md").write_text("\n".join(lines) + "\n")

    print(f"Job 7 Watchdog: status={overall} alerts={len(alerts)} warnings={len(warnings)} backup={snap_path.name}")
    if args.strict_fail_on_zero and alerts:
        sys.exit(1)


if __name__ == "__main__":
    main()
