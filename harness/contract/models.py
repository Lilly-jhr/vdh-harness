"""Factory contract v1: tool I/O models (PLAN.md D2; the contract adapter boundary).

The official JSON schemas are "to be shared" (tutor). Until then these models follow the brief plus
the tutor's clarifications, and they are deliberately **tolerant**: ``extra="allow"`` keeps unknown
fields (e.g. ``world.webhook_secret``, ``inbound_url``, ``inbound_secret``) instead of rejecting
them, and callers persist the raw payload. When ``contracts/simhours-v1/*.json`` lands, P1.6 adds
conformance tests and tightens these models. Nothing outside ``harness/contract`` should depend on
fields not modelled here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

CONTRACT_VERSION = "1"


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


# ---------------------------------------------------------------- describe ---------------------
class HarnessInfo(_Open):
    id: str
    kind: Literal["cli", "inprocess"]
    version: str | None = None


class ModelInfo(_Open):
    id: str
    provider: str
    stages: list[str] = Field(default_factory=list)


class DescribeOut(_Open):
    contract_version: Literal["1"] = CONTRACT_VERSION
    name: str
    version: str
    repo_url: str
    harnesses: list[HarnessInfo]  # OQ-2: may need to become list[str]
    models: list[ModelInfo]


# ---------------------------------------------------------------- submit_order -----------------
class World(_Open):
    mcp_url: str
    factory_token: SecretStr
    app_token: SecretStr
    expires_at: datetime | None = None
    # per tutor, also present (semantics pending the official contract, OQ-8):
    webhook_secret: SecretStr | None = None
    inbound_url: str | None = None
    inbound_secret: SecretStr | None = None


class ModelGateway(_Open):
    """Optional metered model service offered in an order. Field names are provisional."""

    openai_base_url: str | None = None
    anthropic_base_url: str | None = None
    api_key: SecretStr | None = None
    budget_usd: float | None = None


class SubmitOrderIn(_Open):
    order_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    kind: Literal["new_product", "change"]
    product_id: str | None = None
    client_name: str
    request_text: str
    world: World
    virtual_now: datetime
    model_gateway: ModelGateway | None = None


class SubmitOrderOut(_Open):
    accepted: bool
    product_id: str | None
    message: str


# ---------------------------------------------------------------- order_status -----------------
OrderState = Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]


class Release(_Open):
    product_id: str
    version: str
    repo_url: str
    commit_sha: str
    image_digest: str | None = None
    notes: str = ""


class OrderStatusIn(_Open):
    order_id: str


class OrderStatusOut(_Open):
    state: OrderState
    stage: str | None = None
    note: str = ""
    release: Release | None = None


# ---------------------------------------------------------------- deliver ----------------------
class DeliverIn(_Open):
    product_id: str
    request_id: str = Field(min_length=1)
    kind: str
    virtual_now: datetime
    payload: dict[str, Any] = Field(default_factory=dict)


DeliveryStatus = Literal["handled", "deferred", "rejected"]


class DeliverOut(_Open):
    request_id: str
    status: DeliveryStatus
    served_by_version: str | None
    summary: str
