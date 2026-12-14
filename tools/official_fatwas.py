#!/usr/bin/env python3
"""Run source-specific official-fatwa collectors.

Examples (from the rafiq-files repository root):
  python3 tools/official_fatwas.py --dry-run muqbil hajuri rabee
  python3 tools/official_fatwas.py --bootstrap othaimeen
  python3 tools/official_fatwas.py --scheduled

No output/state is written until every selected source completes validation.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from collector_common import CollectionError, atomic_json, atomic_state, load_json, load_state, news_payload, payload_digest
from official_sources import EXCLUDED, SOURCES, OfficialSource, Scan

ROOT = Path(__file__).resolve().parent.parent


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Official-source incremental fatwa collector")
    p.add_argument("sources", nargs="*", metavar="SOURCE", help="one or more enabled source IDs")
    p.add_argument("--dry-run", action="store_true", help="validate and report; write nothing")
    p.add_argument("--bootstrap", action="store_true", help="create/replace baseline known-ID state; publish no fatwas")
    p.add_argument("--scheduled", action="store_true", help="honour source cadence (used by the daily Action)")
    p.add_argument("--force-weekly", action="store_true", help="also run weekly sources now")
    p.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    # Kept relative to --root so the legacy GitHub workflow can continue to
    # keep state in bot/state while publishing to the repository's news/.
    p.add_argument("--state-dir", default="state", help=argparse.SUPPRESS)
    p.add_argument("--news-dir", default="news", help=argparse.SUPPRESS)
    return p.parse_args()


def choose(args: argparse.Namespace) -> list[str]:
    names = args.sources or list(SOURCES)
    invalid = [x for x in names if x not in SOURCES]
    if invalid:
        blocked = {x: EXCLUDED[x] for x in invalid if x in EXCLUDED}
        detail = "; ".join(f"{k}: {v}" for k, v in blocked.items()) or ", ".join(invalid)
        raise CollectionError(f"source not enabled for this delivery: {detail}")
    # A scheduled run is daily.  Weekly full scans run every Monday UTC unless
    # manually forced; bootstraps are always explicit and never cadence-skipped.
    if args.scheduled and not args.bootstrap and not args.force_weekly and datetime.now(timezone.utc).weekday() != 0:
        names = [x for x in names if SOURCES[x].cadence != "weekly"]
    return names


def _plan_collect(source: OfficialSource, root: Path, state_dir: Path, news_dir: Path, bootstrap: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    state_path = state_dir / f"{source.key}.json.gz"
    old_state = load_state(state_path, source.key)
    known = set(old_state["known"])
    scan: Scan = source.scan() if bootstrap else source.scan_new(known)  # type: ignore[attr-defined]
    # Only records intended for publication need text/audio validation.  During
    # bootstrap we create an ID snapshot from an already-present official library,
    # never publish its historical entries again.
    if not bootstrap:
        source.verify(scan)
    elif not scan.discovered:
        raise CollectionError(f"{source.key}: bootstrap found no stable entries")

    new_state = dict(old_state)
    new_state.update({
        "source": source.key,
        "known": sorted(known | scan.discovered),
        "updated": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "last_scan": scan.diagnostics,
    })
    if bootstrap:
        new_state["baseline"] = new_state["updated"]
        new_state["baseline_count"] = len(scan.discovered)
        return old_state, new_state, {"source": source, "scan": scan, "payload": None}

    news_path = news_dir / f"{source.key}.json"
    old_news = load_json(news_path, {"v": 1, "k": source.key, "I": [], "X": []})
    payload = news_payload(source.source_info, old_news, scan.records)
    return old_state, new_state, {"source": source, "scan": scan, "payload": payload, "old_news": old_news}


def run(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    state_dir = (root / args.state_dir).resolve()
    news_dir = (root / args.news_dir).resolve()
    selected = choose(args)
    if not selected:
        print("scheduled run: no source due today")
        return 0

    plans: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    # Plan first.  If any source fails, no source's local files are changed.
    for name in selected:
        source = SOURCES[name]()
        print(f"[{name}] collecting ({source.cadence})", flush=True)
        old_state, new_state, meta = _plan_collect(source, root, state_dir, news_dir, args.bootstrap)
        scan: Scan = meta["scan"]
        print(json.dumps({"source": name, "listed": len(scan.discovered), "new": len(scan.records), "details": scan.diagnostics}, ensure_ascii=False), flush=True)
        plans.append((name, old_state, new_state, meta))

    changed = 0
    for name, old_state, new_state, meta in plans:
        source: OfficialSource = meta["source"]
        scan: Scan = meta["scan"]
        state_change = set(old_state.get("known", [])) != set(new_state["known"])
        if args.bootstrap:
            if args.dry_run:
                print(f"[{name}] would create baseline with {len(new_state['known'])} IDs")
            else:
                atomic_state(state_dir / f"{name}.json.gz", new_state)
                print(f"[{name}] baseline saved: {len(new_state['known'])} IDs")
                changed += 1
            continue

        payload = meta["payload"]
        old_news = meta["old_news"]
        news_change = payload_digest(payload) != payload_digest(old_news)
        # `t` changes every run, but a no-new run must not churn Git history.
        has_new = bool(scan.records)
        if args.dry_run:
            print(f"[{name}] would_publish={len(scan.records)} state_change={state_change} news_change={has_new}")
            continue
        if has_new:
            atomic_json(news_dir / f"{name}.json", payload)
            news_change = True
        if state_change:
            atomic_state(root / "state" / f"{name}.json.gz", new_state)
        if has_new or state_change:
            print(f"[{name}] committed locally: new={len(scan.records)}")
            changed += 1
        else:
            print(f"[{name}] no new official fatwas")

    print(f"done: selected={len(selected)} changed={changed} dry_run={args.dry_run}")
    return 0


def main() -> int:
    args = parse_args()
    try:
        return run(args)
    except CollectionError as exc:
        # Non-zero is intentional: the workflow must not publish a partial scan.
        print(f"COLLECTION FAILED — no publication: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # defensive outer guard, still non-zero/no commit
        print(f"UNEXPECTED COLLECTION FAILURE — no publication: {exc!r}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
