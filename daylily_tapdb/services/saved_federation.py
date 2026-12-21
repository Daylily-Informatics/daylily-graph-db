"""Host-registered, read-only saved recall. Credentials stay in the host."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Literal

from pydantic import Field, model_validator

from daylily_tapdb.federation import (
    DagV2FederationClient,
    FederationContractError,
    FederationOperationError,
)
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.combined_search import CombinedSearchRequest
from daylily_tapdb.services.saved_queries import (
    DefinitionModel,
    QueryExecutor,
    SavedQueryPrincipal,
)

RECALL = "tapdb.federated-recall/v1"


class RecallDefinition(DefinitionModel):
    service_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$"
    )
    request: CombinedSearchRequest

    @model_validator(mode="after")
    def start_at_root(self):
        if self.request.cursor is not None:
            raise ValueError("a saved recall starts at the root")
        return self


class RecallParameters(DefinitionModel):
    # Each execution must opt in to partial coverage, even for shared definitions.
    mode: Literal["strict", "partial"] = "strict"


async def recall(
    client: DagV2FederationClient, query: RecallDefinition, params: RecallParameters
):
    """Use the same complete bounded traversal for saved and direct callers."""
    try:
        result = await client.combined_export(
            service_id=query.service_id, request=query.request, mode=params.mode
        )
    except (FederationOperationError, FederationContractError):
        raise RevisionConflict(
            "a required owner or its evidence is unavailable"
        ) from None
    complete = result["coverage"]["complete"]
    if not complete and params.mode == "strict":
        raise RevisionConflict("the requested impact cannot be established")
    return {**result, "count_kind": "total" if complete else "visible_subtotal"}


def recall_executor(
    open_client: Callable[
        [SavedQueryPrincipal, str], AbstractAsyncContextManager[DagV2FederationClient]
    ],
) -> QueryExecutor:
    """The synchronous saved-query surface invokes the owner in its worker thread.

    Construct a fresh per-caller client in the context manager, on the event loop
    that owns it. The asynchronous interface for other hosts is recall().
    """

    def execute(session, specification, parameters, principal, owner):
        query = RecallDefinition.model_validate(specification)
        params = RecallParameters.model_validate(parameters)

        async def run():
            async with open_client(principal, owner) as client:
                return await recall(client, query, params)

        return asyncio.run(run())

    return QueryExecutor(RecallDefinition, RecallParameters, execute)
