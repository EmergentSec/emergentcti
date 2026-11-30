"""Types shared by the outbound-content guard and the AI gateway (#17).

An ``ApprovedOutbound`` can only be produced by ``cti.services.ai.outbound``:

* ``approve``, after the server has rebuilt the exact content, re-checked TLP
  and verified the digest the user saw in the preview; or
* ``approve_feed_research`` / ``approve_feed_writer``, the narrow one-click
  exception for server-fetched feed items (#44).

The gateway refuses content-bearing actions without one. Both types carry an
HMAC over all their other fields, made in ``outbound`` with a key that exists
only in this process, so an instance built or altered elsewhere is refused at
runtime. ``tests/test_approved_outbound_rule.py`` also fails if another module
constructs them; its docstring states what neither check can stop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import uuid

    from cti.models.ai import AiProvider

#: Items the generic preview/approve path accepts.
PreviewItemType = Literal["report", "observable"]
#: Items an approval may name. ``feed_item`` only ever comes from the feed path.
OutboundItemType = Literal["report", "observable", "feed_item"]


@dataclass(frozen=True, slots=True)
class OutboundRef:
    type: OutboundItemType
    id: str


@dataclass(frozen=True, slots=True)
class ApprovedOutbound:
    provider: AiProvider
    model: str
    digest: str
    content: str
    item_refs: tuple[OutboundRef, ...]
    #: Whether the provider may search the web for this call. Only feed research.
    web_tools: bool
    #: Random, so each approval is its own and the gateway can spend it once.
    nonce: str = field(repr=False)
    seal: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class FeedResearch:
    """Research output for one feed item, held in memory for one request.

    Built only by ``outbound.feed_research`` from an approved research call. It
    is model output derived from untrusted text, so it stays untrusted.
    """

    actor_id: str
    item_id: uuid.UUID
    #: The item as it was sent; the writer stage refuses a changed item.
    item_fingerprint: str
    text: str = field(repr=False)
    #: From the provider's tool results, never from what the model wrote.
    sources: tuple[str, ...] = field(repr=False)
    #: The server's own KEV result, as sent (JSON).
    kev: str = field(repr=False)
    seal: str = field(repr=False)
