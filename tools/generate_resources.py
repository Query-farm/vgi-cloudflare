#!/usr/bin/env python
"""Generate Cloudflare resource descriptors from the OpenAPI spec.

Reads spec/openapi.json and emits a compact JSON manifest to
vgi_cloudflare/resources_generated.json. Two resource shapes are produced:

  * list tables  — GET endpoints whose ``result`` is an array
  * item funcs   — get-one-by-id GETs whose ``result`` is a single object
                   (or a "wrapperless" body), exposed as singular-noun lookup functions

Each resource is assigned a schema (product family) via AREA_TO_SCHEMA, and a
name unique within that schema (shortened to drop the redundant schema prefix).
The runtime loader (generated.py) turns the manifest into VGI table functions
via the same descriptor pipeline as the hand-written resources.

Names already in the committed manifest are kept across regenerations, so a spec
update never repoints a published name; ``--rename`` names everything afresh.

Usage:
    python tools/generate_resources.py            # print stats only (dry run)
    python tools/generate_resources.py --emit     # write the JSON manifest
    python tools/generate_resources.py --emit --rename   # ...ignoring published names
"""

from __future__ import annotations

import json
import keyword
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "spec" / "openapi.json"
OUT_PATH = ROOT / "vgi_cloudflare" / "resources_generated.json"

# Query params that control paging/sorting, not filtering — never become columns.
CONTROL_PARAMS = {
    "page",
    "per_page",
    "cursor",
    "order",
    "direction",
    "match",
    "tag_match",
    "search",
    "offset",
    "limit",
}
# Dotted query-param suffixes that are operator variants of a base filter
# (name.exact, comment.contains, ...) — skip; the base param already covers it.
OPERATOR_SUFFIXES = {
    "exact",
    "contains",
    "startswith",
    "endswith",
    "present",
    "absent",
    "geo",
}

MAX_COLUMNS = 64
DEFAULT_PER_PAGE = 100  # ResourceDescriptor.per_page's default
MAX_DEPTH = 10

# The pinned OpenAPI documents these closed sets in prose rather than enum.
# Scope overrides to the exact operation and parameter; never infer enums from
# arbitrary descriptions. Explicit upstream enums take precedence on refresh.
QUERY_CHOICES = {
    ("/accounts/{account_id}/magic/advanced_tcp_protection/configs/syn_protection/filters", "mode"): (
        "enabled",
        "disabled",
        "monitoring",
    ),
    ("/accounts/{account_id}/magic/advanced_tcp_protection/configs/tcp_flow_protection/filters", "mode"): (
        "enabled",
        "disabled",
        "monitoring",
    ),
    ("/accounts/{account_id}/magic/cloud/onramps", "order_by"): ("updated_at", "id", "cloud_type", "name"),
    ("/accounts/{account_id}/magic/cloud/providers", "order_by"): ("updated_at", "id", "cloud_type", "name"),
    ("/accounts/{account_id}/magic/cloud/resources", "order_by"): ("id", "resource_type", "region"),
}


class Spec:
    """OpenAPI spec with a cached $ref resolver and schema-flattening helpers."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec

    def resolve(self, ref: str) -> dict[str, Any]:
        cur: Any = self.spec
        for part in ref.lstrip("#/").split("/"):
            cur = cur[part]
        return cur

    def deref(self, sch: dict[str, Any], seen: frozenset[str], depth: int) -> dict[str, Any] | None:
        if depth > MAX_DEPTH or not isinstance(sch, dict):
            return None
        if "$ref" in sch:
            ref = sch["$ref"]
            if ref in seen:
                return None
            return self.deref(self.resolve(ref), seen | {ref}, depth + 1)
        return sch

    def describe(self, sch: Any, seen: frozenset[str] = frozenset(), depth: int = 0) -> str:
        """Best documentation for a property/parameter schema.

        Follows ``$ref`` / ``allOf`` / ``oneOf`` / ``anyOf`` / array ``items`` to the
        first ``description`` (shared components carry it, not the referencing
        property), then adds enum values or an example when they say something
        the description doesn't. Empty when the spec documents nothing.
        """
        text = " ".join((self._first_description(sch, seen, depth) or "").split())
        text = re.sub(r"(?<!\.)\.\.(?!\.)", ".", text)  # "Certificate.." -> "Certificate."
        if text and text[-1] not in ".!?:)`":
            text += "."
        hints = self._hints(sch, seen, depth)
        enum = hints.get("enum")
        if enum and all(isinstance(v, bool) for v in enum):
            enum = None  # a boolean's type already says it (and "One of: True, False" reads as a list)
        if enum and not any(str(v) in text for v in enum[:3]):
            shown = ", ".join(f"`{v}`" for v in enum[:12]) + (", …" if len(enum) > 12 else "")
            text = f"{text} One of: {shown}." if text else f"One of: {shown}."
        elif not text and hints.get("example") not in (None, "", [], {}):
            ex = hints["example"]
            if not isinstance(ex, (dict, list)):
                text = f"Example: `{ex}`."
        return " ".join(text.split())

    def _first_description(self, sch: Any, seen: frozenset[str], depth: int) -> str | None:
        if depth > MAX_DEPTH or not isinstance(sch, dict):
            return None
        if sch.get("description"):
            return str(sch["description"])
        if "$ref" in sch and sch["$ref"] not in seen:
            return self._first_description(self.resolve(sch["$ref"]), seen | {sch["$ref"]}, depth + 1)
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in sch.get(key, []):
                d = self._first_description(sub, seen, depth + 1)
                if d:
                    return d
        if sch.get("type") == "array" and "items" in sch:
            return self._first_description(sch["items"], seen, depth + 1)
        return None

    def _hints(self, sch: Any, seen: frozenset[str], depth: int) -> dict[str, Any]:
        if depth > MAX_DEPTH or not isinstance(sch, dict):
            return {}
        if "enum" in sch or "example" in sch:
            return {k: sch[k] for k in ("enum", "example") if k in sch}
        if "$ref" in sch and sch["$ref"] not in seen:
            return self._hints(self.resolve(sch["$ref"]), seen | {sch["$ref"]}, depth + 1)
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in sch.get(key, []):
                h = self._hints(sub, seen, depth + 1)
                if h:
                    return h
        return {}

    def leaf_type(
        self, sch: dict[str, Any], seen: frozenset[str] = frozenset(), depth: int = 0
    ) -> tuple[str | None, str | None]:
        """Resolve a property schema to (openapi_type, format), following refs/allOf/oneOf."""
        sch = self.deref(sch, seen, depth) or {}
        if "type" in sch:
            return sch["type"], sch.get("format")
        if "enum" in sch:
            return "string", None
        # Every allOf member applies, so a bare ``{type: string}`` beside a
        # ``date-time`` ref (Access ``created_at``) is still a timestamp.
        members = [self.leaf_type(sub, seen, depth + 1) for sub in sch.get("allOf", [])]
        if typed := [m for m in members if m[0]]:
            otype = typed[0][0]
            return otype, next((f for t, f in typed if t == otype and f), None)
        for key in ("oneOf", "anyOf"):
            for sub in sch.get(key, []):
                t, f = self.leaf_type(sub, seen, depth + 1)
                if t:
                    return t, f
        if "properties" in sch:
            return "object", None
        return None, None

    def flatten_props(
        self,
        sch: dict[str, Any],
        seen: frozenset[str] = frozenset(),
        acc: dict[str, dict[str, Any]] | None = None,
        depth: int = 0,
    ) -> dict[str, dict[str, Any]]:
        """Union of top-level properties across refs/allOf/oneOf/anyOf composition."""
        if acc is None:
            acc = {}
        if depth > MAX_DEPTH or not isinstance(sch, dict):
            return acc
        if "$ref" in sch:
            ref = sch["$ref"]
            if ref in seen:
                return acc
            return self.flatten_props(self.resolve(ref), seen | {ref}, acc, depth + 1)
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in sch.get(key, []):
                self.flatten_props(sub, seen, acc, depth + 1)
        for name, prop in sch.get("properties", {}).items():
            acc.setdefault(name, prop)
        return acc

    def response_schema(self, op: dict[str, Any]) -> dict[str, Any] | None:
        """The JSON schema of an operation's 200 response, following a shared ``$ref`` response."""
        resp = op.get("responses", {}).get("200", {})
        if "$ref" in resp:
            resp = self.resolve(resp["$ref"])
        return resp.get("content", {}).get("application/json", {}).get("schema")

    def result_nodes(
        self,
        sch: dict[str, Any],
        seen: frozenset[str] = frozenset(),
        acc: list[dict[str, Any]] | None = None,
        depth: int = 0,
    ) -> list[dict[str, Any]]:
        """Every ``result`` property declared across the composed response schema.

        An endpoint's schema is usually ``allOf[<shared envelope>, {result: <typed>}]``,
        and the envelope declares its own loose ``result`` (``anyOf[object, array,
        string]``, or an array of ``{}``) first. Callers pick the typed one.
        """
        if acc is None:
            acc = []
        if depth > MAX_DEPTH or not isinstance(sch, dict):
            return acc
        if "$ref" in sch:
            ref = sch["$ref"]
            if ref in seen:
                return acc
            return self.result_nodes(self.resolve(ref), seen | {ref}, acc, depth + 1)
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in sch.get(key, []):
                self.result_nodes(sub, seen, acc, depth + 1)
        result = sch.get("properties", {}).get("result")
        if isinstance(result, dict):
            node = self.deref(result, frozenset(), 0)
            if node is not None:
                acc.append(node)
        return acc

    def array_items(self, node: dict[str, Any]) -> dict[str, Any] | None:
        """Item schema of an array node (or of a union whose every variant is an array), else None."""
        if node.get("type") == "array":
            return node.get("items", {})
        for key in ("oneOf", "anyOf"):
            subs = [self.deref(sub, frozenset(), 0) or {} for sub in node.get(key, [])]
            if subs and all(sub.get("type") == "array" for sub in subs):
                return {"anyOf": [sub.get("items", {}) for sub in subs]}
        return None

    def result_items(self, sch: dict[str, Any]) -> dict[str, Any] | None:
        """Return the schema of one item in the ``result`` array, or None if not a list."""
        untyped = None
        for node in self.result_nodes(sch):
            items = self.array_items(node)
            if items is None:
                continue
            if self.flatten_props(items):
                return items
            if untyped is None:
                untyped = items
        return untyped


def arrow_type(otype: str | None, fmt: str | None) -> str:
    if otype in ("object", "array"):
        return "string"  # JSON-encoded
    if otype == "integer":
        return "int64"
    if otype == "number":
        return "float64"
    if otype == "boolean":
        return "bool"
    if otype == "string" and fmt in ("date-time", "date"):
        return "timestamp"
    return "string"


def sanitize(name: str) -> str:
    """An identifier-safe name: ``.``, ``-`` and operator marks (``issue_class~neq``) become ``_``."""
    return re.sub(r"[^0-9A-Za-z_]", "_", name)


_PLACEHOLDER_DOCS = {
    "",
    "identifier",
    "uuid",
    "id",
    "the identifier",
    "unique identifier",
    "identifier of the",
}
_SCOPE_SOURCES = {
    "zone_id": "Zone id: the id column of cloudflare.zones.zones.",
    "account_id": "Account id: the id column of cloudflare.accounts.accounts.",
}


def path_param(spec: Spec, raw_name: str, pr: dict[str, Any] | None) -> dict[str, Any]:
    """A path parameter: its doc (made specific when the spec's is a placeholder) and choices."""
    name = sanitize(raw_name)
    doc = (spec.describe(pr) or spec.describe(pr.get("schema"))) if pr else ""
    if name in _SCOPE_SOURCES:
        doc = _SCOPE_SOURCES[name]  # says where valid ids come from, unlike the spec's "Account ID."
    elif re.sub(r"[^a-z ]+", "", doc.lower()).strip() in _PLACEHOLDER_DOCS or re.sub(
        r"[^a-z0-9]", "", doc.lower()
    ) == re.sub(r"[^a-z0-9]", "", name.lower()):
        noun = name
        for suf in ("_identifier", "_id", "_tag", "_name"):
            noun = noun.removesuffix(suf)
        doc = _SCOPE_SOURCES.get(name) or f"Identifier of the {noun.replace('_', ' ')}."
    out: dict[str, Any] = {"name": name, "doc": truncate(doc)}
    enum = spec._hints(pr.get("schema") if pr else None, frozenset(), 0).get("enum") if pr else None
    if enum and all(isinstance(v, str) for v in enum):
        out["choices"] = list(enum)
    schema = spec.deref(pr.get("schema") or {}, frozenset(), 0) if pr else None
    if schema and isinstance(schema.get("pattern"), str):
        out["pattern"] = schema["pattern"]
    return out


def column_doc(spec: Spec, prop: Any, col: str, type_name: str) -> str:
    """A column's doc from the spec — dropped when it only restates the column name."""
    doc = spec.describe(prop)
    if re.sub(r"[^a-z0-9]", "", doc.lower()) == re.sub(r"[^a-z0-9]", "", col.lower()):
        return ""
    if type_name == "bool":
        # Dashboard checkbox wording ("Select to prevent ...") -> what the boolean means.
        doc = re.sub(r"^Select (to|for) ", r"True \1 ", doc)
    return truncate(doc, 400)


#: DuckDB reserved words (``duckdb_keywords()``), unusable as bare argument names.
SQL_RESERVED = set(
    "all analyse analyze and any array as asc asymmetric both case cast check collate column constraint "
    "create default deferrable desc describe distinct do else end except false fetch for foreign from group "
    "having in initially intersect into lambda lateral leading limit not null offset on only or order pivot "
    "pivot_longer pivot_wider placing primary qualify references returning select show some summarize "
    "symmetric table then to trailing true union unique unpivot using variadic when where window with".split()
)

#: Query parameters a lookup never exposes: paging, and ``format`` (CSV would not parse).
#: ``limit``/``offset`` stay: on a get endpoint they size a report (Radar's top-N), not pages.
_ITEM_SKIP_QUERY = (CONTROL_PARAMS - {"limit", "offset"}) | {"format"}


def query_param_typing(spec: Spec, pr: dict[str, Any]) -> dict[str, Any]:
    """A query param's argument type and the constraints its spec declares.

    Spec enums, numeric bounds, and regex patterns become machine-readable argument
    constraints (``choices`` / ``ge`` / ``le`` / ``pattern``). An enumerated array
    parameter takes one value per call.
    """
    schema = spec.deref(pr.get("schema") or {}, frozenset(), 0) or {}
    is_array = schema.get("type") == "array"
    leaf = (spec.deref(schema.get("items") or {}, frozenset(), 0) or {}) if is_array else schema
    ot, _fmt = spec.leaf_type(leaf)
    kinds = {"integer": "int64", "number": "float64", "boolean": "bool"}
    out: dict[str, Any] = {"type": "string" if is_array else kinds.get(ot or "", "string")}
    enum = spec._hints(leaf, frozenset(), 0).get("enum")
    if enum and all(isinstance(v, str) for v in enum):
        out["choices"] = list(enum)
    if out["type"] in ("int64", "float64"):
        for key, bound in (("ge", "minimum"), ("le", "maximum")):
            if isinstance(leaf.get(bound), (int, float)):
                out[key] = leaf[bound]
        numeric_enum = [v for v in (enum or []) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if numeric_enum:  # an enumerated number is bounded by its smallest and largest value
            out.setdefault("ge", min(numeric_enum))
            out.setdefault("le", max(numeric_enum))
    if isinstance(leaf.get("pattern"), str):
        out["pattern"] = leaf["pattern"]
    return out


def item_query_params(spec: Spec, params: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Optional query parameters of a get endpoint, exposed as named function arguments."""
    out = []
    for pr in params:
        nm = pr.get("name")
        if pr.get("in") != "query" or not nm or nm in _ITEM_SKIP_QUERY:
            continue
        if "." in nm and nm.rsplit(".", 1)[1] in OPERATOR_SUFFIXES:
            continue
        arg = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", sanitize(nm)).lower()
        # A Python keyword can't be a dataclass field, and a SQL reserved word can't be a
        # named argument (`limit := 10` doesn't parse): both get a trailing underscore.
        if keyword.iskeyword(arg) or arg in SQL_RESERVED or not arg.isidentifier():
            arg += "_"
        out.append(
            {
                "name": arg,
                "doc": truncate(spec.describe(pr) or spec.describe(pr.get("schema")), 300),
                "api_name": nm if arg != nm else None,
                **query_param_typing(spec, pr),
            }
        )
    return out


def operation_doc(op: dict[str, Any]) -> str:
    """The operation's long-form ``description`` (Markdown kept), when it adds to the summary."""
    text = (op.get("description") or "").strip()
    if not text or text == (op.get("summary") or "").strip():
        return ""
    return text if len(text) <= 2000 else text[:1999] + "…"


def truncate(text: str | None, n: int = 200) -> str:
    if not text:
        return ""
    text = " ".join(text.split())
    return text[: n - 1] + "…" if len(text) > n else text


def derive_segments(path: str) -> list[str]:
    return [sanitize(s) for s in path.strip("/").split("/") if not (s.startswith("{") and s.endswith("}"))]


def detect_pagination(param_names: set[str]) -> str:
    if "cursor" in param_names:
        return "cursor"
    if "page" in param_names:
        return "page"
    return "none"


# Curated mapping of OpenAPI product areas (the path segment after the zone/account
# id) into ~20 schema families. Unmapped areas fall through to "misc".
AREA_TO_SCHEMA: dict[str, str] = {
    # DNS
    "dns_records": "dns",
    "dns_settings": "dns",
    "dns_firewall": "dns",
    "dnssec": "dns",
    "secondary_dns": "dns",
    "dns_analytics": "dns",
    "custom_ns": "dns",
    # Zones & zone-level config
    "zones": "zones",
    "settings": "zones",
    "custom_hostnames": "zones",
    "hostnames": "zones",
    "pagerules": "zones",
    "rules": "zones",
    "cache": "zones",
    "argo": "zones",
    "origin": "zones",
    "custom_pages": "zones",
    "page_shield": "zones",
    "waiting_rooms": "zones",
    "flagship": "zones",
    "cloud_connector": "zones",
    "speed_api": "zones",
    "rum": "zones",
    "analytics": "zones",
    "diagnostics": "zones",
    "spectrum": "zones",
    "snippets": "zones",
    "smart_shield": "zones",
    "healthchecks": "zones",
    "web3": "zones",
    "hold": "zones",
    "managed_headers": "zones",
    "url_normalization": "zones",
    "precursor": "zones",
    # Accounts, org, IAM
    "accounts": "accounts",
    "members": "accounts",
    "roles": "accounts",
    "iam": "accounts",
    "tokens": "accounts",
    "invites": "accounts",
    "memberships": "accounts",
    "user": "accounts",
    "organizations": "accounts",
    "tenants": "accounts",
    "sso_connectors": "accounts",
    "oauth_clients": "accounts",
    "oauth": "accounts",
    "tags": "accounts",
    "profile": "accounts",
    "system": "accounts",
    "resource-library": "accounts",
    "subscriptions": "accounts",
    "shares": "accounts",
    "api": "accounts",
    "reporting": "accounts",
    # SSL / TLS / certificates
    "ssl": "ssl",
    "certificates": "ssl",
    "certificate_authorities": "ssl",
    "ct": "ssl",
    "custom_certificates": "ssl",
    "client_certificates": "ssl",
    "keyless_certificates": "ssl",
    "mtls_certificates": "ssl",
    "origin_tls_client_auth": "ssl",
    "custom_csrs": "ssl",
    "acm": "ssl",
    "dcv_delegation": "ssl",
    # Zero Trust Access
    "access": "access",
    # Zero Trust gateway / WARP / device posture
    "gateway": "zero_trust",
    "dlp": "zero_trust",
    "dex": "zero_trust",
    "devices": "zero_trust",
    "dls": "zero_trust",
    "zt_risk_scoring": "zero_trust",
    "connectivity": "zero_trust",
    "warp_connector": "zero_trust",
    "cfd_tunnel": "zero_trust",
    "infrastructure": "zero_trust",
    "teamnet": "zero_trust",
    "zerotrust": "zero_trust",
    "tunnels": "zero_trust",
    "one": "zero_trust",
    "browser-extension": "zero_trust",
    "data-security": "zero_trust",
    # Threat intelligence / security products
    "cloudforce-one": "security",
    "intel": "security",
    "security-center": "security",
    "vuln_scanner": "security",
    "brand-protection": "security",
    "abuse-reports": "security",
    "bot_management": "security",
    "fraud_detection": "security",
    "botnet_feed": "security",
    "urlscanner": "security",
    "pay-per-crawl": "security",
    "challenges": "security",
    "cws": "security",
    "managed-defense": "security",
    "ai-audit": "security",
    "pay-per-use": "security",
    "monetization": "security",
    # WAF / firewall
    "firewall": "waf",
    "rulesets": "waf",
    "filters": "waf",
    "rate_limits": "waf",
    "leaked_credential_checks": "waf",
    "content-upload-scan": "waf",
    "ai-security": "waf",
    "rate_limit_analytics": "waf",
    # Workers platform
    "workers": "workers",
    "workflows": "workers",
    "pipelines": "workers",
    "queues": "workers",
    "builds": "workers",
    "containers": "workers",
    "secrets_store": "workers",
    "environments": "workers",
    "analytics_engine": "workers",
    "artifacts": "workers",
    "k2": "workers",
    "triggers": "workers",
    "slurper": "workers",
    # AI
    "ai": "ai",
    "ai-gateway": "ai",
    "ai-search": "ai",
    "autorag": "ai",
    "vectorize": "ai",
    "agent-memory": "ai",
    # Storage / data
    "r2": "storage",
    "r2-catalog": "storage",
    "d1": "storage",
    "hyperdrive": "storage",
    "storage": "storage",
    "event_notifications": "storage",
    "basin-catalog": "storage",
    # Magic / network
    "magic": "magic",
    "addressing": "magic",
    "cni": "magic",
    "ips": "magic",
    "mnm": "magic",
    "pcaps": "magic",
    # Email
    "email": "email",
    "email-security": "email",
    # Media / realtime
    "stream": "stream",
    "calls": "stream",
    "realtime": "stream",
    "moq": "stream",
    "images": "stream",
    "media": "stream",
    # Load balancing
    "load_balancers": "load_balancing",
    "load_balancing_analytics": "load_balancing",
    # Radar
    "radar": "radar",
    # Logs
    "logs": "logs",
    "logpush": "logs",
    "field_extractors": "logs",
    "observability": "logs",
    "audit_logs": "logs",
    # Alerting
    "alerting": "alerting",
    "event_subscriptions": "alerting",
    # Billing
    "billing": "billing",
    "billable": "billing",
    "paygo-usage": "billing",
    "available_plans": "billing",
    "available_rate_plans": "billing",
    "subscription": "billing",
    "billable-usage": "billing",
    "payment-methods": "billing",
    "entitlements": "billing",
    # Standalone families
    "api_gateway": "api_gateway",
    "schema_validation": "api_gateway",
    "token_validation": "api_gateway",
    "pages": "pages",
    "registrar": "registrar",
    "registrar-sandbox": "registrar",
    "browser-rendering": "browser_rendering",
    "stream_live": "stream",
}

# Areas arrive sanitized (``-`` → ``_``), so normalize the mapping keys to match.
AREA_TO_SCHEMA = {sanitize(k): v for k, v in AREA_TO_SCHEMA.items()}

_GROUPING_PARENTS = ("zones", "accounts")


def classify(path: str) -> tuple[str, str, int, list[str]]:
    """Return (schema, area, area_index, non_param_segments) for an endpoint path."""
    raw = path.strip("/").split("/")
    nonparam = [sanitize(s) for s in raw if not (s.startswith("{") and s.endswith("}"))]
    if not nonparam:
        return "misc", "misc", 0, []
    area_idx = 1 if (nonparam[0] in _GROUPING_PARENTS and len(nonparam) > 1) else 0
    area = nonparam[area_idx]
    return AREA_TO_SCHEMA.get(area, "misc"), area, area_idx, nonparam


def shorten(name: str, schema: str) -> str:
    """Drop a redundant leading ``<schema>_``."""
    if name.startswith(schema + "_") and len(name) > len(schema) + 1:
        return name[len(schema) + 1 :]
    return name


def with_path_item_params(spec: Spec, path_item: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    """Merge path-item-level ``parameters`` into the operation's (OpenAPI 3 inheritance).

    The spec declares many shared params (``{account_id}``, paging) once on the path
    item; an operation-level param with the same ``(in, name)`` overrides it.
    """
    inherited = path_item.get("parameters") or []
    if not inherited:
        return op

    def key(pr: dict[str, Any]) -> tuple[str, str]:
        resolved = spec.resolve(pr["$ref"]) if "$ref" in pr else pr
        return (resolved.get("in", ""), resolved.get("name", ""))

    own = op.get("parameters") or []
    own_keys = {key(pr) for pr in own}
    return {**op, "parameters": [pr for pr in inherited if key(pr) not in own_keys] + list(own)}


def build_descriptor(spec: Spec, path: str, op: dict[str, Any]) -> dict[str, Any] | None:
    schema = spec.response_schema(op)
    if not schema:
        return None
    item = spec.result_items(schema)
    if item is None:
        return None  # not a list endpoint

    # Parameters
    raw_path_params: dict[str, dict[str, Any]] = {}
    query_params: list[dict[str, Any]] = []
    raw_param_names: set[str] = set()
    per_page: int | None = None
    for pr in op.get("parameters", []):
        if "$ref" in pr:
            pr = spec.resolve(pr["$ref"])
        loc, nm = pr.get("in"), pr.get("name")
        if not nm:
            continue
        raw_param_names.add(nm)
        if loc == "path":
            raw_path_params[nm] = pr
        elif loc == "query":
            if nm == "per_page":
                # Some endpoints reject (not clamp) a page size over their maximum.
                limit = (spec.deref(pr.get("schema", {}), frozenset(), 0) or {}).get("maximum")
                if isinstance(limit, int) and 0 < limit < DEFAULT_PER_PAGE:
                    per_page = limit
            if nm in CONTROL_PARAMS:
                continue
            if "." in nm and nm.rsplit(".", 1)[1] in OPERATOR_SUFFIXES:
                continue
            query_params.append(
                {
                    "name": sanitize(nm),
                    "doc": truncate(spec.describe(pr) or spec.describe(pr.get("schema")), 300),
                    "api_name": nm if sanitize(nm) != nm else None,
                    **({"choices": list(QUERY_CHOICES[(path, nm)])} if (path, nm) in QUERY_CHOICES else {}),
                    **query_param_typing(spec, pr),
                }
            )

    # Path params in URL order; every {placeholder} must be one, documented or not.
    path_params = [path_param(spec, p, raw_path_params.get(p)) for p in _URL_PARAM_RE.findall(path)]

    # Columns from the flattened item schema
    path_param_names = {p["name"] for p in path_params}
    columns: list[dict[str, Any]] = []
    seen_cols: set[str] = set()
    for name, prop in spec.flatten_props(item).items():
        col = sanitize(name)
        if col in seen_cols or col in path_param_names:
            continue
        ot, fmt = spec.leaf_type(prop)
        columns.append(
            {
                "name": col,
                "type": arrow_type(ot, fmt),
                "doc": column_doc(spec, prop, col, arrow_type(ot, fmt)),
                "source": name if name != col else None,
            }
        )
        seen_cols.add(col)
        if len(columns) >= MAX_COLUMNS:
            break

    if not columns:
        return None

    schema, area, area_idx, nonparam = classify(path)
    tail = nonparam[area_idx + 1 :]
    tags = op.get("tags") or []
    return {
        "schema": schema,
        "_name_parts": tail or [area],
        "path": path,
        "pagination": detect_pagination(raw_param_names),
        **({"per_page": per_page} if per_page else {}),
        "path_params": path_params,
        "query_params": query_params,
        "columns": columns,
        "description": truncate(op.get("summary") or (tags[0] if tags else "")),
        "doc": operation_doc(op),
        "api_tag": tags[0] if tags else "",
        "area": area,
        "categories": ["cloudflare", "generated"]
        + ([re.sub(r"[ .-]", "_", tags[0].lower())] if tags else []),
    }


_GENERIC_PARAM = {"id", "identifier", "param", "tag", "key", "name", "slug", "value"}
_STRIP_SUFFIXES = ("_id", "_identifier", "_param", "_tag")
_URL_PARAM_RE = re.compile(r"\{([^}]+)\}")


def _item_name_parts(path: str, area: str, area_idx: int, nonparam: list[str]) -> list[str]:
    """Name fragments (general→specific) for a get-by-id endpoint, relative to its area.

    Fragments exclude the leading area/parent segments (the schema already names
    those). If the path ends in ``{param}`` the singular base comes from the param
    (``zone_id`` → ``zone``); otherwise the trailing segments are the name.
    """
    parts = list(nonparam[area_idx + 1 :])  # segments after the area
    last = path.rstrip("/").split("/")[-1]
    if last.startswith("{") and last.endswith("}"):
        # A segment may hold several placeholders ("{event_t}_{event_n}"): name by the last.
        base = sanitize(_URL_PARAM_RE.findall(last)[-1]).strip("_")
        for suf in _STRIP_SUFFIXES:
            if base.endswith(suf):
                base = base[: -len(suf)]
                break
        if base and base not in _GENERIC_PARAM:
            parts = parts + [base]
    return parts or [area]


#: First path segments that set a resource's scope, as the noun used in a qualified name.
SCOPE_ROOTS = {
    "zones": "zone",
    "accounts": "account",
    "user": "user",
    "organizations": "organization",
    "tenants": "tenant",
}


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()


def _scope_and_area(path: str) -> tuple[str | None, str | None]:
    """The segments a name drops: the scope noun (``zone``) and the product area."""
    segs = [sanitize(s) for s in path.strip("/").split("/") if not s.startswith("{")]
    if len(segs) > 1 and segs[0] in SCOPE_ROOTS:
        return SCOPE_ROOTS[segs[0]], segs[1]
    return None, segs[0] if segs else None


def _generic_item_noun(path: str) -> str | None:
    """For a lookup ending in a generic ``{id}``/``{slug}``: the singular of the segment before it."""
    raw = path.rstrip("/").split("/")
    if len(raw) < 2 or not raw[-1].startswith("{") or raw[-2].startswith("{"):
        return None
    param = sanitize(_URL_PARAM_RE.findall(raw[-1])[-1]).strip("_")
    for suf in _STRIP_SUFFIXES:
        param = param.removesuffix(suf)
    if param and param not in _GENERIC_PARAM:
        return None
    prev = sanitize(raw[-2])
    if prev.endswith("ies"):
        return prev[:-3] + "y"
    return prev[:-1] if prev.endswith("s") and not prev.endswith("ss") else None


def _finish_name(d: dict[str, Any], candidate: str, lists: set[str]) -> str:
    """Final form of a candidate name (applied before the uniqueness check)."""
    candidate = _snake(candidate)
    for verb in ("list_", "get_"):  # retrieval verbs add nothing (vgi-lint VGI142)
        if candidate.startswith(verb) and len(candidate) > len(verb):
            candidate = candidate[len(verb) :]
    if d["kind"] == "item":
        if candidate in lists:
            candidate += "_by_id"
        if not d["path_params"] and candidate.endswith("version"):
            # Parameterless ``*_version`` endpoints are breakdowns *across* versions
            # (radar ``http/summary/tls_version``); the plural says so and avoids
            # reading as a diagnostic version() function (vgi-lint VGI328).
            candidate += "s"
    return candidate


def _take_name(d: dict[str, Any], name: str, used: set[str], lists: set[str]) -> None:
    used.add(name)
    if d["kind"] == "list":
        lists.add(name)
    d["name"] = name


def assign_names_per_schema(
    descriptors: list[dict[str, Any]], published: dict[str, tuple[str, str, str]] | None = None
) -> None:
    """Assign names unique *within each schema*, shortened to drop the schema prefix.

    Lists are plural nouns and are named first, shallowest path first, so the most
    general endpoint gets the bare name (``workers.scripts``). Items (lookups) are the
    singular noun (``record``); one whose noun is already a list name becomes
    ``<noun>_by_id``. A name that would otherwise collide is qualified by what tells
    it apart — the noun before a generic ``{id}``, its scope (``zone_apps`` beside
    ``apps``), or its product area (``iam_permission_groups``) — and only as a last
    resort numbered.

    ``published`` maps a path to the ``(schema, kind, name)`` it already has in the
    committed manifest. Those names are kept and everything new is named around
    them: a spec update must not repoint a name users already query to a different
    endpoint (``registrar.registrations`` to the registrar sandbox's).
    """
    from collections import defaultdict

    by_schema: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in descriptors:
        by_schema[d["schema"]].append(d)

    for schema, group in by_schema.items():
        used: set[str] = set()
        lists: set[str] = set()

        group.sort(key=lambda d: (d["kind"] == "item", d["path"].count("/"), d["path"]))
        for d in group:
            was = (published or {}).get(d["path"])
            if was and was[:2] == (schema, d["kind"]) and was[2] not in used:
                _take_name(d, was[2], used, lists)
        deferred: list[dict[str, Any]] = []
        for d in group:
            if "name" in d:
                continue
            parts = d["_name_parts"] = d.pop("_name_parts") or ["item"]
            for n in range(1, len(parts) + 1):
                if "_".join(parts[-n:]) == "list" and n < len(parts):
                    continue  # "list" alone reads as a verb (list_by_id); take more of the path
                candidate = _finish_name(d, shorten("_".join(parts[-n:]), schema), lists)
                if candidate and candidate not in used:
                    _take_name(d, candidate, used, lists)
                    break
            else:
                deferred.append(d)

        # Second pass: qualify what collided instead of numbering it.
        for d in deferred:
            parts = d["_name_parts"]
            base = shorten("_".join(parts), schema) or "item"
            scope, area = _scope_and_area(d["path"])
            area_q = shorten(area or "", schema) if area and area != schema else ""
            candidates = []
            if d["kind"] == "item" and (noun := _generic_item_noun(d["path"])):
                param = sanitize(_URL_PARAM_RE.findall(d["path"])[-1]).strip("_")
                candidates += [noun, f"{noun}_by_{param}"]
            if scope:
                candidates.append(f"{scope}_{base}")
            if area_q and area_q not in base:
                candidates.append(f"{area_q}_{base}")
                if scope:
                    candidates.append(f"{scope}_{area_q}_{base}")
            if scope and area:
                candidates.append(f"{scope}_{area}_{base}")  # the area even when it is the schema's own
            for c in candidates:
                c = _finish_name(d, c, lists)
                if c not in used:
                    _take_name(d, c, used, lists)
                    break
            else:
                stem, k = _finish_name(d, base, lists), 2
                while f"{stem}_{k}" in used:
                    k += 1
                _take_name(d, f"{stem}_{k}", used, lists)
        for d in group:
            d.pop("_name_parts", None)


def _result_object_node(spec: Spec, schema: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Classify a single-object 200 schema: ('object'|'wrapperless'|'skip', item_node)."""
    nodes = spec.result_nodes(schema)
    if not nodes:
        # No envelope — the body itself is the object (if it has properties).
        return ("wrapperless", schema) if spec.flatten_props(schema) else ("skip", None)
    if any(spec.array_items(node) is not None for node in nodes):
        return ("skip", None)  # actually a list — handled elsewhere
    for node in nodes:
        if spec.flatten_props(node):
            return ("object", node)
    return ("skip", None)  # scalar / free-form / unresolved


def build_item_descriptor(spec: Spec, path: str, op: dict[str, Any]) -> dict[str, Any] | None:
    """Build a get-one-by-id ('item') descriptor: path params become required args."""
    schema = spec.response_schema(op)
    if not schema:
        return None
    kind, item_node = _result_object_node(spec, schema)
    if kind == "skip" or item_node is None:
        return None
    result_path = "result" if kind == "object" else ""

    # Path params in URL order, with docs from the operation parameters.
    raw: dict[str, dict[str, Any]] = {}
    resolved = [spec.resolve(pr["$ref"]) if "$ref" in pr else pr for pr in op.get("parameters", [])]
    for pr in resolved:
        if pr.get("in") == "path" and pr.get("name"):
            raw[pr["name"]] = pr
    path_params = [path_param(spec, p, raw.get(p)) for p in _URL_PARAM_RE.findall(path)]
    query_params = item_query_params(spec, resolved)
    path_param_names = {p["name"] for p in path_params}

    columns: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, prop in spec.flatten_props(item_node).items():
        col = sanitize(name)
        if col in seen or col in path_param_names:
            continue
        ot, fmt = spec.leaf_type(prop)
        columns.append(
            {
                "name": col,
                "type": arrow_type(ot, fmt),
                "doc": column_doc(spec, prop, col, arrow_type(ot, fmt)),
                "source": name if name != col else None,
            }
        )
        seen.add(col)
        if len(columns) >= MAX_COLUMNS:
            break
    if not columns:
        return None

    sch, area, area_idx, nonparam = classify(path)
    tags = op.get("tags") or []
    return {
        "schema": sch,
        "_name_parts": _item_name_parts(path, area, area_idx, nonparam),
        "kind": "item",
        "path": path,
        "pagination": "none",
        "result_path": result_path,
        "path_params": path_params,
        "query_params": query_params,
        # Radar reports reject a request without a time window: default to the last week.
        **(
            {"default_query": {"dateRange": "7d"}}
            if any(q.get("api_name") == "dateRange" for q in query_params)
            else {}
        ),
        "columns": columns,
        "description": truncate(op.get("summary") or (tags[0] if tags else "")),
        "doc": operation_doc(op),
        "api_tag": tags[0] if tags else "",
        "area": area,
        "categories": ["cloudflare", "generated", "item"],
    }


def served_by_client_api(spec: Spec, path_item: dict[str, Any], op: dict[str, Any]) -> bool:
    """Whether the operation is served from the Client API base the worker calls.

    OpenAPI lets an operation (or path item) override the document's ``servers``.
    K2's data-plane endpoints (``/subscriptions``, ``/produce``) are served from
    ``https://{stream_id}.k2.cloudflarestorage.com``, so generating them would
    point a function at ``api.cloudflare.com/client/v4/subscriptions`` — a path
    that does not exist there — and steal names from real endpoints. An override
    that still lists the Client API (zero trust ``region`` adds staging) is fine.
    """
    servers = op.get("servers") or path_item.get("servers")
    if not servers:
        return True
    base = {s.get("url", "").rstrip("/") for s in spec.spec.get("servers") or []}
    base = base or {"https://api.cloudflare.com/client/v4"}
    return any(s.get("url", "").rstrip("/") in base for s in servers)


def generate_manifest(spec: Spec, previous: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Generate in memory, retaining published names; return skipped GET paths too."""
    paths = spec.spec["paths"]

    descriptors: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    skipped: list[str] = []
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        op = item.get("get")
        if not op:
            continue
        if not served_by_client_api(spec, item, op):
            skipped.append(path)
            continue
        op = with_path_item_params(spec, item, op)
        try:
            desc = build_descriptor(spec, path, op)
        except KeyError, RecursionError:
            desc = None
        if desc is not None:
            desc["kind"] = "list"
            descriptors.append(desc)
            continue
        # Not a list — try a get-one-by-id item.
        try:
            it = build_item_descriptor(spec, path, op)
        except KeyError, RecursionError:
            it = None
        if it is not None:
            items.append(it)
        else:
            skipped.append(path)

    descriptors.extend(items)
    published: dict[str, tuple[str, str, str]] = {}
    for r in previous.get("resources", []):
        published[r["path"]] = (r["schema"], r["kind"], r["name"])
    assign_names_per_schema(descriptors, published)  # names unique within each schema
    manifest = {
        "_generated_from": "spec/openapi.json",
        "_spec_version": spec.spec.get("info", {}).get("version"),
        "resources": descriptors,
    }
    return manifest, sorted(skipped)


def main() -> int:
    emit = "--emit" in sys.argv
    spec = Spec(json.loads(SPEC_PATH.read_bytes()))
    previous = json.loads(OUT_PATH.read_text()) if "--rename" not in sys.argv and OUT_PATH.exists() else {}
    manifest, skipped = generate_manifest(spec, previous)
    descriptors = manifest["resources"]
    paths = spec.spec["paths"]
    published = {r["path"]: (r["schema"], r["kind"], r["name"]) for r in previous.get("resources", [])}
    kept = sum(1 for d in descriptors if published.get(d["path"], ("", "", ""))[2] == d["name"])

    # Stats
    list_descs = [d for d in descriptors if d["kind"] == "list"]
    item_descs = [d for d in descriptors if d["kind"] == "item"]
    print(f"GET paths considered: {sum(1 for p in paths.values() if isinstance(p, dict) and 'get' in p)}")
    print(f"List (collection) tables:   {len(list_descs)}")
    print(f"Item (get-by-id) functions: {len(item_descs)}")
    print(f"  wrapperless (result_path=''): {sum(1 for d in item_descs if d['result_path'] == '')}")
    print(f"Skipped (no usable schema): {len(skipped)}")
    print(f"TOTAL descriptors: {len(descriptors)}")
    print(f"Published names kept: {kept} of {len(published)} (new: {len(descriptors) - kept})")
    col_counts = [len(d["columns"]) for d in descriptors]
    print(
        f"Columns/resource: min={min(col_counts, default=0)} max={max(col_counts, default=0)} "
        f"avg={sum(col_counts) // max(len(col_counts), 1)}"
    )
    from collections import Counter

    schema_counts = Counter(d["schema"] for d in descriptors)
    print(f"Schemas: {len(schema_counts)}")
    for s, c in schema_counts.most_common():
        print(f"   {c:4}  {s}")
    misc = sorted({classify(d["path"])[1] for d in descriptors if d["schema"] == "misc"})
    print(f"Unmapped areas → misc ({len(misc)}): {misc[:30]}")
    print("Sample dns names:", sorted(d["name"] for d in descriptors if d["schema"] == "dns"))

    if emit:
        OUT_PATH.write_text(json.dumps(manifest, indent=1, sort_keys=True))
        print(f"\nWrote {len(descriptors)} descriptors to {OUT_PATH.relative_to(ROOT)}")
    else:
        print("\n(dry run — pass --emit to write the manifest)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
