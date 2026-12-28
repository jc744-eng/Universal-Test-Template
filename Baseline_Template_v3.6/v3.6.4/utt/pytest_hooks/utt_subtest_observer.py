"""Passive pytest plugin. Never changes test results, hooks or the JUnit XML."""
import hashlib
import json
import os
from pathlib import Path

try:
    from _pytest.subtests import SubtestReport
except ImportError:  # pytest before native subtest support
    SubtestReport = ()

_parents = {}
_children = set()
_passed_subtests = 0
_ambiguous = False


def pytest_runtest_logreport(report):
    global _passed_subtests, _ambiguous
    if isinstance(report, SubtestReport):
        if report.when != "call" or not report.passed:
            _ambiguous = True
        else:
            _children.add(report.nodeid)
            _passed_subtests += 1
        return
    if report.when == "call" or report.skipped:
        if report.nodeid in _parents or report.outcome not in {"passed", "failed", "skipped"}:
            _ambiguous = True
        _parents[report.nodeid] = report.outcome
    elif report.failed:
        _ambiguous = True


def pytest_unconfigure(config):
    # The JUnit writer finishes in pytest_sessionfinish, before this hook.
    if _ambiguous or not _passed_subtests or not _children.issubset(_parents):
        return
    target = os.environ.get("UTT_PYTEST_OBSERVATION")
    xml = getattr(config.option, "xmlpath", None)
    if not target or not xml or hasattr(config, "workerinput"):
        return
    try:
        path = Path(xml).resolve(strict=True)
        if not path.is_relative_to(Path(config.invocation_params.dir).resolve()):
            return
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        event = {"xml_sha256": digest, "passed_subtests": _passed_subtests,
                 "parent_counts": {key: sum(value == key for value in _parents.values())
                                   for key in ("passed", "failed", "skipped")}}
        with open(target, "x", encoding="utf-8") as stream:
            json.dump(event, stream)
    except (OSError, ValueError, AttributeError):
        # No proof: leave strict XML verification in place.
        return
