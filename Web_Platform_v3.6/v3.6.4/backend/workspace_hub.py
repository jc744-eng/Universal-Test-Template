"""Manual JupyterHub workspace. Only a user observation and one explicit permissions query."""
from dataclasses import dataclass
from decimal import Decimal
import os
import time
from urllib.parse import quote
from . import aup_directory, aup_readonly as ro, cloud_accounts as accounts
from . import workspace_permissions
from .workspace_plan import fingerprint, label, origin, require


@dataclass(frozen=True)
class Attestation:
    """A trusted site integration must prove all fields, never infer them from form inputs.

    generation is globally unique within site and tenant. The data plane must reject
    stale-generation requests even if the Hub alias is reused. No automatic wakeup.
    ceiling covers the entire manual session including wait, other work and shutdown.
    """
    subject_key: str
    generation: str
    immutable_no_wake: bool
    charge_begin: int
    enforced_end: int
    ceiling: Decimal
    unit: str
    source: str
    isolated: bool


def attest(site, user, server, route):
    # No verified generation-pinned routes or enforceable total on the current site.
    # In particular, server.started, user.name, URL and a client timer prove none of these.
    return None


def enabled():
    return os.getenv("UTT_MANUAL_WORKSPACE_READ") == "1"


def local_profile(plan):
    profile = accounts.profiles().get(plan["profile"])
    require(profile and profile["platform"] == "aup" and profile["tenant"] == plan["tenant"], "profile")
    config, proof, token_proof = aup_directory._context(plan)
    site = origin(config.cloud.base_url.rstrip("/"))
    require(site == plan["site"] and ro.endpoint(config).startswith(site + "/"), "site")
    return config, proof, token_proof


def check_target(plan, user):
    who, name = plan["owner"], plan["server"]
    require(user["name"] == who, "owner")
    tenants = [user[k] for k in ro.TENANT_FIELDS if k in user]
    require(tenants and all(t == plan["tenant"] for t in tenants), "tenant")
    servers = user.get("servers")
    require(type(servers) is dict and type(servers.get(name)) is dict, "target")
    server = servers[name]
    require(server.get("name") == name and server.get("ready") is True
            and "pending" in server and server["pending"] is None
            and server.get("stopped", False) is False, "not_ready")
    # Compare a canonical route to the returned URL. Never substitute a guessed route.
    path = server.get("url")
    expected = "/user/" + quote(who, safe="") + "/" + (quote(name, safe="") + "/" if name else "")
    require(path == expected, "route")
    scopes = user.get("scopes")
    allowed = {"access:servers", "access:servers!user=" + who,
               "access:servers!server=" + who + "/" + name}
    require(type(scopes) is list and all(type(s) is str for s in scopes)
            and allowed.intersection(scopes), "permission")
    grant = attest(plan["site"], user, server, path)
    require(type(grant) is Attestation and grant.immutable_no_wake is True and
            all(label(k) for k in (grant.subject_key, grant.generation, grant.source)), "generation")
    key = fingerprint([plan["site"], plan["tenant"], grant.generation])
    binding = fingerprint([key, ro.continuity(user), path, sorted(scopes),
                           grant.subject_key, server.get("started"), grant.charge_begin, grant.source])
    return path, key, binding, grant


def budget(plan, grant):
    require(grant.isolated is True and grant.unit == plan["unit"]
            and type(grant.ceiling) is Decimal and grant.ceiling.is_finite()
            and 0 <= grant.ceiling <= Decimal(plan["budget"])
            and type(grant.charge_begin) is int and type(grant.enforced_end) is int
            and plan["begin"] <= grant.charge_begin <= time.time() < plan["cutoff"]
            < grant.enforced_end <= plan["end"], "unproven_limit")


class Connection:
    def __init__(self, session):
        self.session = session
        self.plan = session.plan
        session.check()
        self.cfg, self.proof, token_proof = local_profile(self.plan)
        require(self.proof == session.proof, "profile")
        token = ro.load_token(self.cfg)
        require(accounts._proof(token) == token_proof, "profile")
        self.client = ro.HttpTransport(self.cfg, token)
        self.client.response_limit = ro.LIMIT
        self.client.set_monotonic_deadline(session.deadline)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def local(self):
        self.session.check()
        require(enabled() and local_profile(self.plan)[1] == self.proof, "profile")

    def verify(self, *, writing=True):
        self.local()
        info = ro.read_user(self.client, ro.endpoint(self.cfg))
        path, key, binding, grant = check_target(self.plan, info)
        self.local()
        if self.session.binding is None:
            require(not writing, "generation")
            self.session.binding, self.session.key = binding, key
            self.session.path = path
        require(binding == self.session.binding and key == self.session.key and path == self.session.path,
                "changed")
        if writing:
            budget(self.plan, grant)
        return grant

    def inspect(self):
        self.verify(writing=False)
        spec = workspace_permissions.permission_query()
        url = self.plan["site"] + self.session.path + spec["relative_path"]
        response = self.client.request("GET", url, params=spec["params"])
        result = workspace_permissions.describe(response.status_code, response.content_type,
                                               response.body, expected_username=self.plan["owner"])
        require(result["observation"] == "declared_only", "permission")
        grant = self.verify(writing=False)
        if self.plan["level"] == "read":
            return dict(permissions=result["declared"], execution_granted=False)
        budget(self.plan, grant)
        return dict(permissions=result["declared"], ceiling=str(grant.ceiling),
                    source=grant.source, enforced_end=grant.enforced_end)
