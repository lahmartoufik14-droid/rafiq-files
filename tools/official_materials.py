#!/usr/bin/env python3
"""Run the separate collector for verified scholarly articles and sermons.

This intentionally does not call the fatwa collector: its output is the same
technical incremental envelope (``news/<source>.json``), but rows retain the
source's actual material type.  The app labels them as articles/sermons and
uses them only as secondary, attributed search coverage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from collector_common import CollectionError, atomic_json, atomic_state, load_json, load_state, payload_digest, snippet, today, utcnow
from scholarly_materials import SOURCES, Material, MaterialScan, ScholarlySource

ROOT = Path(__file__).resolve().parent.parent
NEWS_SCHEMA = 1
MAX_NEWS_ITEMS = 1000


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Verified scholarly-material incremental collector")
    p.add_argument("sources", nargs="*", metavar="SOURCE", help="one or more enabled source IDs")
    p.add_argument("--dry-run", action="store_true", help="validate and report; write nothing")
    p.add_argument("--bootstrap", action="store_true", help="create/replace full stable-ID baseline; publish no historical rows")
    p.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    p.add_argument("--state-dir", default="state", help=argparse.SUPPRESS)
    p.add_argument("--news-dir", default="news", help=argparse.SUPPRESS)
    return p.parse_args()


def materials_payload(source: dict[str, Any], old: dict[str, Any], fresh: list[Material]) -> dict[str, Any]:
    """Make the app's normal news envelope without pretending material is fatwa.

    In a standard library row slot 5 is both its durable app merge key and its
    source path.  For these sources it is the original absolute canonical URL,
    which is stable on the source and lets the app's Source button open exactly
    the published material.  Durable source-native identities remain in the
    collector state, where they protect future publication.
    """
    old_i, old_x = old.get("I", []), old.get("X", [])
    if not (isinstance(old_i, list) and isinstance(old_x, list) and len(old_i) == len(old_x)):
        raise CollectionError("existing material news payload has invalid I/X arrays")
    seen: set[str] = set()
    for row in old_i:
        if not isinstance(row, list) or len(row) < 6 or not isinstance(row[5], str):
            raise CollectionError("existing material news payload contains invalid item")
        seen.add(row[5])
    rows: list[list[Any]] = []
    texts: list[str] = []
    for item in fresh:
        if item.canonical_url in seen:
            continue
        seen.add(item.canonical_url)
        label = "مقال" if item.kind == "a" else "خطبة"
        source_line = f"{label} منشور — {item.author}"
        rows.append([item.kind, item.title, -1, "", -2, item.canonical_url,
                     snippet(source_line + "\n" + item.body), item.published or today()])
        texts.append(item.body)
    all_i, all_x = (rows + old_i)[:MAX_NEWS_ITEMS], (texts + old_x)[:MAX_NEWS_ITEMS]
    return {
        "v": NEWS_SCHEMA,
        "k": source["id"],
        "t": utcnow(),
        "n": len(all_i),
        "source": source,
        "I": all_i,
        "X": all_x,
    }


def plan(source: ScholarlySource, state_dir: Path, news_dir: Path, bootstrap: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    state_path = state_dir / f"{source.key}.json.gz"
    old_state = load_state(state_path, source.key)
    known = set(old_state["known"])
    scan: MaterialScan = source.scan() if bootstrap else source.scan_new(known)
    if bootstrap:
        if not scan.discovered:
            raise CollectionError(f"{source.key}: bootstrap found no stable entries")
    else:
        source.verify(scan)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    new_state = dict(old_state)
    new_state.update({"source": source.key, "known": sorted(known | scan.discovered), "updated": now, "last_scan": scan.diagnostics})
    if bootstrap:
        new_state.update({"baseline": now, "baseline_count": len(scan.discovered)})
        return old_state, new_state, {"source": source, "scan": scan, "payload": None}
    old_news = load_json(news_dir / f"{source.key}.json", {"v": 1, "k": source.key, "I": [], "X": []})
    return old_state, new_state, {"source": source, "scan": scan, "old_news": old_news,
                                   "payload": materials_payload(source.source_info, old_news, scan.records)}


def run(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    state_dir, news_dir = (root / args.state_dir).resolve(), (root / args.news_dir).resolve()
    names = args.sources or list(SOURCES)
    invalid = [x for x in names if x not in SOURCES]
    if invalid:
        raise CollectionError("scholarly source is not enabled: " + ", ".join(invalid))
    plans = []
    # Plan every source before one atomic publication phase.  Thus a malformed
    # hosted page can never advance the other source or create a partial run.
    for name in names:
        source = SOURCES[name]()
        print(f"[{name}] collecting ({source.cadence})", flush=True)
        old_state, new_state, meta = plan(source, state_dir, news_dir, args.bootstrap)
        scan: MaterialScan = meta["scan"]
        print(json.dumps({"source": name, "listed": len(scan.discovered), "new": len(scan.records), "details": scan.diagnostics}, ensure_ascii=False), flush=True)
        plans.append((name, old_state, new_state, meta))
    changed = 0
    for name, old_state, new_state, meta in plans:
        state_change = set(old_state.get("known", [])) != set(new_state["known"])
        if args.bootstrap:
            if args.dry_run:
                print(f"[{name}] would create baseline with {len(new_state['known'])} IDs")
            else:
                atomic_state(state_dir / f"{name}.json.gz", new_state)
                changed += 1
                print(f"[{name}] baseline saved: {len(new_state['known'])} IDs")
            continue
        scan: MaterialScan = meta["scan"]
        if args.dry_run:
            print(f"[{name}] would_publish={len(scan.records)} state_change={state_change}")
            continue
        if scan.records:
            atomic_json(news_dir / f"{name}.json", meta["payload"])
        if state_change:
            atomic_state(state_dir / f"{name}.json.gz", new_state)
        if scan.records or state_change:
            changed += 1
            print(f"[{name}] committed locally: new={len(scan.records)}")
        else:
            print(f"[{name}] no new eligible scholarly materials")
    print(f"done: selected={len(plans)} changed={changed} dry_run={args.dry_run}")
    return 0


def main() -> int:
    try:
        return run(parse_args())
    except CollectionError as exc:
        print(f"COLLECTION FAILED — no publication: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"UNEXPECTED COLLECTION FAILURE — no publication: {exc!r}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
