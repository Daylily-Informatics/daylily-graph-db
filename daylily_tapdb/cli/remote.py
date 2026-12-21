"""Explicit HTTPS transport for authenticated service commands."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from http.client import HTTPSConnection
from typing import Any, Mapping, cast
from urllib.parse import quote, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from daylily_tapdb.federation import (
    DagServiceTarget,
    DagV2FederationClient,
    FederationContractError,
    FederationLimits,
    StaleContinuationError,
)
from daylily_tapdb.services.combined_search import CombinedSearchRequest


class ServiceEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    service_id: str
    base_url: str
    token_env: str = Field(pattern=r"^TAPDB_SERVICE_[A-Z0-9_]+$")
    prefix: str = Field(default="", pattern=r"^(/[a-zA-Z0-9_-]+)*$")

    @model_validator(mode="after")
    def origin(self):
        self.target()
        return self

    def target(self) -> DagServiceTarget:
        return DagServiceTarget(self.service_id, self.base_url)

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        """Send one request to the specified origin. Redirects are errors."""
        token = os.environ.get(self.token_env)
        if not token or not token.isprintable() or token.strip() != token:
            raise ValueError(f"Missing or invalid service token in {self.token_env}")
        origin = urlsplit(self.base_url)
        connection = HTTPSConnection(
            cast(str, origin.hostname),
            origin.port,
            timeout=FederationLimits().deadline_seconds,
        )
        try:
            connection.request(
                method,
                self.prefix + path,
                body=None
                if payload is None
                else json.dumps(payload, allow_nan=False).encode(),
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            response = connection.getresponse()
            if response.status in (401, 403):
                raise PermissionError("owner access restricted")
            if response.status == 404:
                if path in (
                    "/api/dag/manifest",
                    "/api/dag/combined/v1/capabilities",
                    "/api/dag/federation/v1/reverse",
                ):
                    raise FederationContractError("owner contract not supported")
                raise FileNotFoundError("owner resource not visible")
            if (
                response.status == 409
                or response.status == 422
                and payload
                and payload.get("cursor")
            ) and path in (
                "/api/dag/combined/v1/search",
                "/api/dag/federation/v1/reverse",
            ):
                raise StaleContinuationError("owner traversal changed between pages")
            if not 200 <= response.status < 300:
                if (
                    response.status == 409
                    and response.getheader("X-TapDB-Error") == "template_version"
                ):
                    from daylily_tapdb.factory import TemplateVersionError

                    raise TemplateVersionError(json.load(response)["detail"])
                raise RuntimeError(f"{self.service_id} returned HTTP {response.status}")
            return cast(dict, json.load(response))
        finally:
            connection.close()


class FleetTransport:
    """One process, one authenticated walk. No per-user continuation store."""

    def __init__(self, endpoints: list[ServiceEndpoint]):
        self.endpoints = {e.service_id: e for e in endpoints}
        self.scope = secrets.token_urlsafe()

    def combined_scope(self, target: DagServiceTarget) -> str:
        # Process-local only. A credential change retires buffered results.
        endpoint = self.endpoints[target.service_id]
        token = os.environ.get(endpoint.token_env)
        return hashlib.sha256(
            json.dumps([self.scope, endpoint.prefix, token]).encode()
        ).hexdigest()

    async def _call(self, target: DagServiceTarget, path: str, payload=None):
        endpoint = self.endpoints[target.service_id]
        if endpoint.target() != target:
            raise ValueError("Wrong service origin")
        return await asyncio.to_thread(
            endpoint.request, "GET" if payload is None else "POST", path, payload
        )

    async def manifest(self, target):
        return await self._call(target, "/api/dag/manifest")

    async def search(self, target, *, params):
        return await self._call(target, "/api/dag/v2/search?" + urlencode(params))

    async def object(self, target, *, euid):
        return await self._call(target, "/api/dag/v2/object/" + quote(euid, safe=""))

    async def graph(self, target, *, euid, depth, max_nodes):
        return await self._call(
            target,
            "/api/dag/v2/data?"
            + urlencode(
                dict(
                    start_euid=euid,
                    depth=depth,
                    max_nodes=max_nodes,
                    include_revisions="true",
                )
            ),
        )

    async def combined_capabilities(self, target):
        return await self._call(target, "/api/dag/combined/v1/capabilities")

    async def combined_search(
        self, target: DagServiceTarget, *, request: Mapping[str, Any]
    ):
        return await self._call(target, "/api/dag/combined/v1/search", dict(request))

    async def reverse_references(
        self, target: DagServiceTarget, *, request: Mapping[str, Any]
    ):
        return await self._call(target, "/api/dag/federation/v1/reverse", dict(request))


async def federated_pages(
    endpoints: list[ServiceEndpoint],
    service_id: str,
    query: CombinedSearchRequest,
    *,
    partial: bool,
) -> dict:
    """Consume all owner cursors within the requested traversal budget."""
    client = DagV2FederationClient(
        [e.target() for e in endpoints], FleetTransport(endpoints)
    )
    return await client.combined_export(
        service_id=service_id,
        request=query,
        mode="partial" if partial else "strict",
    )
