#!/usr/bin/env python3
"""Build reviewed initial catalog inputs for source-specific scholarly materials.

This is a manual/bootstrap importer, not a scheduled publisher.  It fetches the
complete source listings, validates every retained material, and atomically
writes ``/home/user/rafiq-data/<source>/items.jsonl`` for make_lib.py.  Newer
items are handled separately by official_materials.py into news/<source>.json.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from collector_common import CollectionError
from scholarly_materials import SOURCES


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("sources", nargs="*", help="qaseer and/or abbaad")
    p.add_argument("--out", default="/home/user/rafiq-data", help="catalog input root")
    args = p.parse_args()
    names = args.sources or list(SOURCES)
    bad = [x for x in names if x not in SOURCES]
    if bad:
        raise CollectionError("unknown scholarly source: " + ", ".join(bad))
    root = Path(args.out)
    for key in names:
        source = SOURCES[key]()
        if not hasattr(source, "all_materials"):
            raise CollectionError(f"{key}: no full-import implementation")
        print(f"[{key}] fetching complete approved source listings", flush=True)
        records = source.all_materials()  # type: ignore[attr-defined]
        # Validate before replacing anything; no partial catalogue can survive a
        # page-shape or attribution regression halfway through a source.
        seen: set[str] = set()
        rows: list[dict[str, str]] = []
        for item in records:
            item.validate(source_hosts=source.source_hosts)
            if item.identity in seen:
                raise CollectionError(f"{key}: duplicate imported identity {item.identity}")
            seen.add(item.identity)
            rows.append({"id": item.identity, "ty": item.kind, "t": item.title, "x": item.body,
                         "url": item.canonical_url, "author": item.author, "date": item.published})
        if not rows:
            raise CollectionError(f"{key}: importer found no answer-eligible source material")
        target = root / key
        target.mkdir(parents=True, exist_ok=True)
        tmp = target / "items.jsonl.tmp"
        with tmp.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        tmp.replace(target / "items.jsonl")
        meta_tmp = target / "source.json.tmp"
        meta_tmp.write_text(json.dumps(source.source_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        meta_tmp.replace(target / "source.json")
        counts = {"a": sum(x["ty"] == "a" for x in rows), "k": sum(x["ty"] == "k" for x in rows)}
        print(json.dumps({"source": key, "written": len(rows), "types": counts, "path": str(target)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CollectionError as exc:
        print(f"IMPORT FAILED — no catalogue replaced: {exc}", file=sys.stderr)
        raise SystemExit(2)
