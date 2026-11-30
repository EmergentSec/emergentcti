"""The only place tests mint approvals and gateway answers (#17, #44)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from cti.models.ai import AiProvider
from cti.services.ai import outbound
from cti.services.ai.gateway import InferenceOutcome
from cti.services.ai.outbound_types import OutboundRef

if TYPE_CHECKING:
    from cti.services.ai.outbound_types import ApprovedOutbound


def mint_test_approval(**overrides: Any) -> ApprovedOutbound:
    """A sealed approval for arbitrary content. Production code must not do this."""
    values: dict[str, Any] = {
        "provider": AiProvider.OPENAI,
        "model": "gpt-test",
        "digest": "d" * 64,
        "content": "approved content",
        "item_refs": (OutboundRef(type="report", id="r1"),),
    }
    return outbound._seal_approval(**{**values, **overrides})


def mint_test_outcome(
    approved: ApprovedOutbound, text: str | None, **overrides: Any
) -> InferenceOutcome:
    """The outcome the gateway would return for ``approved`` and this answer."""
    values: dict[str, Any] = {
        "ok": True,
        "error": None,
        "latency_ms": 1,
        "record_id": uuid.uuid4(),
        "text": text,
        "truncated": False,
        **overrides,
    }
    values.setdefault(
        "seal",
        outbound.seal_outcome(
            approved,
            record_id=values["record_id"],
            text=values["text"],
            truncated=values["truncated"],
        ),
    )
    return InferenceOutcome(**values)
