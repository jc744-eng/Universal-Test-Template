"""Read-only projection of permissions, never a grant."""
import json
from . import aup_readonly as ro


# Current worker stages files, checks its own kernel and uses a WebSocket channel.
# No grant for server shutdown, terminal access or user management is requested.
CHECKS = {"contents": ("read", "write"), "kernels": ("read", "write", "execute")}


def permission_query():
    return {"method": "GET", "relative_path": "api/me",
            "params": {"permissions": json.dumps(CHECKS, separators=(",", ":"))}}


def describe(status, content_type, body, *, expected_username):
    """For a direct response from an already bound service. Never expose identity values."""
    def report(state, **safe):
        return dict(observation=state, can_execute=False, can_take_over=False, **safe)

    if type(status) is not int:
        return report("invalid_status")
    if status == 403:
        return report("query_forbidden")
    if status == 401:
        return report("authentication_required")
    if 300 <= status < 400:
        return report("redirect_refused")
    if status != 200:
        return report("not_verified")
    if not (type(content_type) is str and content_type.split(";")[0].strip().lower() == "application/json"
            and type(body) is bytes and ro.valid_label(expected_username)):
        return report("invalid_context")
    try:
        data = ro.decode(body)
        ro.check(data.get("ok", True) is True and data.get("success", True) is True)
        identity = data.get("identity")
        if not isinstance(identity, dict) or not ro.valid_label(identity.get("username")):
            return report("identity_not_comparable")
        if identity["username"] != expected_username:
            return report("identity_mismatch")
        perms = data.get("permissions")
        if perms is None:
            return report("not_disclosed")
        ro.check(type(perms) is dict)
        # Current upstream may include ancillary fields such as updatable_fields.
        # Only requested actions are projected.
        declared, missing, unspecified = [], [], []
        for resource, actions in CHECKS.items():
            if resource not in perms:
                unspecified.append(resource)
                continue
            allowed = perms[resource]
            ro.check(type(allowed) is list and all(type(k) is str and k in actions for k in allowed))
            ro.check(len(set(allowed)) == len(allowed))
            for action in actions:
                (declared if action in allowed else missing).append(resource + "." + action)
        label = "incomplete" if unspecified else "subset" if missing else "declared_only"
        return report(label, declared=declared, not_granted=missing, undisclosed=unspecified)
    except (ValueError, TypeError, RecursionError, ArithmeticError):
        return report("invalid_response")
