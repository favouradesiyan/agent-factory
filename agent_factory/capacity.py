"""Operator-selected capacity profiles and the worker-only v1 lease client."""

import json
import os
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, Field, TypeAdapter

from .forge import Blocked
from .plan import Name, Strict


class Profile(Strict):
    profile: Name
    revision: Name
    max_wait_seconds: int = Field(ge=1, le=3600)


class Evidence(Strict):
    state: Literal["queued", "warming", "ready", "expired", "failed", "cancelled"]
    profile: Name
    revision: Name
    expires_at: AwareDatetime
    retry_after_seconds: int = Field(default=5, ge=1, le=30)


_profiles = TypeAdapter(dict[Name, Profile])


def selected(routes):
    try:
        config = _profiles.validate_json(os.environ.get("CAPACITY_PROFILES", "{}"))
    except ValueError:
        raise Blocked("invalid capacity configuration") from None
    if config:
        grants = json.loads(os.getenv("FACTORY_ROLES", "{}"))
        permitted = set(grants.get("implementer", [])) | set(grants.get("reviewer", []))
        if config.keys() - permitted:
            raise Blocked("unknown capacity alias")
    return {alias: config[alias].model_dump() for route in routes
            for alias in (route["implementer"], route["reviewer"])
            if alias in config}


def request(method: str, lease: UUID, binding: dict, transport=None):
    """Return verified evidence or raise a fixed safe error. Only transport faults retry."""
    try:
        url = httpx.URL(os.environ.get("CAPACITY_URL", ""))
        token = os.environ.get("CAPACITY_TOKEN")
        if (url.scheme != "https" or not url.host or url.userinfo or url.query
                or url.fragment or url.path != "/" or not token or not token.strip()):
            raise Blocked("capacity service not configured")
        payload = None
        if method == "PUT":
            payload = {"profile": binding["profile"], "revision": binding["revision"],
                       "ttl_seconds": 180}
        with httpx.Client(transport=transport, trust_env=False, timeout=4,
                          follow_redirects=False) as client:
            response = client.request(method, url.join(f"/v1/leases/{lease}"),
                                      headers={"Authorization": f"Bearer {token}"}, json=payload)
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise httpx.TransportError("capacity service unavailable")
        if method == "DELETE" and response.status_code in {200, 204, 404, 410}:
            return None
        if response.status_code not in {200, 201, 202} or method == "DELETE":
            raise Blocked("capacity request denied")
        result = Evidence.model_validate_json(response.content)
        if result.profile != binding["profile"] or result.revision != binding["revision"]:
            raise Blocked("capacity binding mismatch")
        return result
    except (ValueError, httpx.InvalidURL, httpx.DecodingError):
        raise Blocked("invalid capacity configuration or response") from None
