#!/usr/bin/env python3
"""Compatibility entry point for the existing rafiq-files `news.yml` workflow.

The workflow sparse-checks out `bot` and `news`; this wrapper keeps its durable
state in `bot/state` and delegates all collection policy to the validated
source-specific runner.  No arbitrary site or books are ingested here.
"""
from __future__ import annotations

from pathlib import Path
import sys

BOT = Path(__file__).resolve().parent
REPO = BOT.parent
sys.path.insert(0, str(BOT))
from official_fatwas import main  # noqa: E402

legacy = [x for x in sys.argv[1:] if x]
force_weekly = "--all-oth" in legacy
legacy = [x for x in legacy if x != "--all-oth"]
# The old manual workflow field is a space-separated source list.  The new
# runner validates it and rejects non-enabled/archive source names.
sys.argv = [
    sys.argv[0], "--root", str(REPO), "--state-dir", "bot/state",
    "--news-dir", "news", "--scheduled",
] + (["--force-weekly"] if force_weekly else []) + legacy
raise SystemExit(main())
