#!/usr/bin/env python3
"""CLI entry point for the AMD AUP Cloud automatic inference module.

Examples::

    python aup.py status
    python aup.py quota
    python aup.py run --input requests.jsonl --max-credits 80 --dry-run
    python aup.py run --input requests.jsonl --max-credits 80 --execute
    python aup.py recover --job-id <job_id>
    python aup.py stop --job-id <job_id>
"""

from __future__ import annotations

from aup_auto.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
