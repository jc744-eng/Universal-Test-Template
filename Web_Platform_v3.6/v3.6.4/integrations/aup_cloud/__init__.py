"""Vendored AUP Cloud integration package (independent copy of AUP_7B aup_auto).

Importing this package itself does not import the vendored runtime dependencies;
the platform accesses ``aup_auto`` lazily so the website remains usable when the
optional AUP dependencies are absent.
"""
from __future__ import annotations

__all__ = ["SOURCE_MANIFEST"]
