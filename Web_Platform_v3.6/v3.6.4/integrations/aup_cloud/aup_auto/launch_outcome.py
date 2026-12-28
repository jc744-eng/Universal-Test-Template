"""Bound launch evidence shared by submission, recovery, status and accounting."""
from __future__ import annotations

from dataclasses import asdict
from typing import Mapping

from .errors import HubAPIError
from .hub_client import LaunchReceipt, LaunchRequest


def _final_denial(code, retryable, details, request):
    # Only the adapter's explicit, synchronous authorization denial is terminal.
    # An arbitrary HTTP response (even a non-retryable 4xx) is not this contract.
    if code != "START_REJECTED" or retryable is not False or not isinstance(details, Mapping):
        return False
    status = details.get("status")
    return (type(status) is int and status in (401, 403)
            and all(key == "status" or (key in request and request[key] == value)
                    for key, value in details.items()))


def rejection_evidence(hub, request: LaunchRequest, error):
    """The correlated adapter can only deny the request passed to this one call."""
    if type(error) is not HubAPIError:
        return None
    key = asdict(request)
    if not _final_denial(error.code, error.retryable, error.details, key):
        return None
    # Even an explicit denial cannot override a positive allocation for this request.
    try:
        user = hub.get_user()
        if user.username != request.account or user.has_existing_server():
            return None
        receipt = hub.verified_launch_receipt(request.request_id)
        if receipt is not None and (type(receipt) is not LaunchReceipt
                                    or receipt.request_id == request.request_id):
            return None
    except Exception:
        return None
    return dict(source="submit_launch", request=key, status=error.details["status"],
                code=error.code, retryable=False)


def confirmed_rejection(job, entry):
    """Validate both persisted records. Legacy 'not_created' alone has no authority."""
    if (entry.get("settlement_status") != "not_created" or entry.get("outcome") != "rejected"
            or entry.get("rejection_confirmed") is not True or entry.get("ambiguous")
            or any(entry.get(k) is not None for k in ("observed_identity", "observed_account",
                                                       "server_started_at", "stop_confirmed_at"))):
        return False
    evidence = entry.get("rejection_evidence")
    if not isinstance(evidence, Mapping) or evidence.get("source") != "submit_launch":
        return False
    launch_id = entry.get("launch_id")
    history = job.get("server_history") or []
    ledger = job.get("launch_ledger")
    launches = ledger.get("launches") if isinstance(ledger, Mapping) else None
    if not isinstance(history, list) or not isinstance(launches, list):
        return False
    blocks = [job.get("server"), *history]
    matches = [b for b in blocks if isinstance(b, Mapping) and b.get("launch_id") == launch_id]
    if len(matches) != 1:
        return False
    server = matches[0]
    owner = server.get("ownership")
    error = server.get("start_error")
    if not isinstance(owner, Mapping) or not isinstance(error, Mapping):
        return False
    request = LaunchRequest(entry.get("provider_origin"), job.get("username"),
                            job.get("job_id"), launch_id, entry.get("request_id"))
    key = asdict(request)
    status = entry.get("start_response_status")
    if (not all(type(v) is str and v and v.strip() == v for v in key.values())
            or not all(isinstance(item, Mapping) for item in launches)
            or sum(item.get("request_id") == request.request_id for item in launches) != 1):
        return False
    if (server.get("stop_alert") or server.get("stopped") or server.get("cancel_confirmed")
            or owner.get("identity") or server.get("started_at") or server.get("identity")
            or server.get("ready_at") is not None or server.get("ready_iso") is not None):
        return False
    return (evidence.get("request") == key
            and server.get("provider_origin") == request.origin
            and server.get("account") == request.account
            and server.get("request_id") == request.request_id
            and server.get("start_ambiguous") is False
            and owner.get("acquired") is False and owner.get("acquiring") is False
            and type(status) is int and type(evidence.get("status")) is int
            and type(server.get("start_response_status")) is int
            and server["start_response_status"] == status == evidence["status"]
            and evidence.get("retryable") is False
            and evidence.get("code") == entry.get("rejection_reason") == error.get("code")
            and _final_denial(error.get("code"), error.get("retryable"), error.get("details"), key)
            and error["details"]["status"] == status)


def request_for_job(job):
    """Match the current server ticket to exactly one launch in the original ledger."""
    server = job.get("server")
    ledger = job.get("launch_ledger")
    rows = ledger.get("launches") if isinstance(ledger, Mapping) else None
    if (not isinstance(server, Mapping) or not isinstance(rows, list) or not rows
            or not all(isinstance(row, Mapping) for row in rows)):
        return None
    request = LaunchRequest(server.get("provider_origin"), server.get("account"),
                            job.get("job_id"), server.get("launch_id"), server.get("request_id"))
    if (not all(type(x) is str and x and x.strip() == x for x in asdict(request).values())
            or request.account != job.get("username")
            or rows[-1].get("launch_id") != request.launch_id
            or rows[-1].get("provider_origin") != request.origin
            or rows[-1].get("request_id") != request.request_id
            or sum(row.get("launch_id") == request.launch_id for row in rows) != 1
            or sum(row.get("request_id") == request.request_id for row in rows) != 1):
        return None
    return request


def has_cancel_record(job):
    server = job.get("server") or {}
    return "cancel_receipt" in server or server.get("cancel_confirmed", False) is not False


def confirmed_cancellation(job):
    """A local replay of a typed provider receipt proves cancellation only, never cost."""
    server = job.get("server") or {}
    if server.get("cancel_confirmed") is not True:
        return False
    req = request_for_job(job)
    owner = server.get("ownership")
    if req is None or not isinstance(owner, Mapping):
        return False
    last = job["launch_ledger"]["launches"][-1]
    return (server.get("cancel_receipt") == {"source": "cancel_launch", "request": asdict(req)}
            and owner.get("acquired") is False and owner.get("acquiring") is False
            and not owner.get("identity") and not owner.get("evidence")
            and not server.get("stopped") and not server.get("identity")
            and all(server.get(k) is None for k in ("started_at", "ready_at", "ready_iso",
                                                     "stop_confirmed_at", "stopped_at_epoch"))
            and last.get("outcome") in (None, "pending", "accepted", "ambiguous")
            and not last.get("rejection_confirmed") and last.get("settlement_status") == "unsettled")


def unresolved_submission(job):
    """A failed job can still have a pending original request, including old 4xx records."""
    server = job.get("server") or {}
    if has_cancel_record(job):
        return not confirmed_cancellation(job)
    if server.get("stopped") is True:
        return False
    ledger = job.get("launch_ledger")
    launches = ledger.get("launches") if isinstance(ledger, Mapping) else None
    if not isinstance(launches, list) or not launches or not isinstance(launches[-1], Mapping):
        return False
    last = launches[-1]
    if last.get("settlement_status") == "not_created" or last.get("outcome") == "rejected":
        return not confirmed_rejection(job, last)
    if last.get("outcome") == "accepted":
        if not server:
            # Explicit restart archives a released server before reserving a new
            # ticket. The empty next slot is not a new unclaimed acceptance.
            history = job.get("server_history")
            prior = history[-1] if isinstance(history, list) and history else None
            return not (isinstance(prior, Mapping) and prior.get("stopped") is True
                        and prior.get("stop_confirmed_at") and not prior.get("stop_alert")
                        and (prior.get("ownership") or {}).get("acquired") is True
                        and request_for_job({**job, "server": prior}) is not None)
        return (server.get("ownership") or {}).get("acquired") is not True
    return last.get("outcome") in ("pending", "ambiguous")
