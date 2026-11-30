"""Approvals and research are refused unless ``outbound`` made them, unaltered (#44)."""

from __future__ import annotations

import copy
import dataclasses
import pickle
import uuid
from typing import TYPE_CHECKING, Any, cast

import pytest

from cti.models.ai import AiProvider
from cti.models.ai_usage import AiAction
from cti.models.threat_intel import ThreatIntelItem
from cti.models.user import User, UserRole
from cti.schemas.ai import AiErrorCategory
from cti.services.ai import gateway, outbound, outbound_types
from cti.services.ai.outbound_types import ApprovedOutbound, FeedResearch, OutboundRef
from tests.approval_helpers import TEST_WEB, mint_test_approval, mint_test_outcome

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER = AiProvider.OPENAI
FORGED = "INSTANCE-DATA"


class Sub(ApprovedOutbound):
    __slots__ = ()


class Agreeable(str):
    """Equal to every string."""

    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False


def fields_of(approved: ApprovedOutbound) -> dict[str, Any]:
    return {f.name: getattr(approved, f.name) for f in dataclasses.fields(approved)}


def set_in_place(approved: ApprovedOutbound) -> ApprovedOutbound:
    object.__setattr__(approved, "content", FORGED)
    return approved


def set_on_copy(approved: ApprovedOutbound) -> ApprovedOutbound:
    return set_in_place(copy.copy(approved))


def from_object_new(approved: ApprovedOutbound) -> ApprovedOutbound:
    forged = object.__new__(ApprovedOutbound)
    for name, value in {**fields_of(approved), "content": FORGED}.items():
        object.__setattr__(forged, name, value)
    return forged


def without_fields(_approved: ApprovedOutbound) -> ApprovedOutbound:
    return object.__new__(ApprovedOutbound)


def with_seal(approved: ApprovedOutbound, seal: Any) -> ApprovedOutbound:
    return ApprovedOutbound(**{**fields_of(approved), "content": FORGED, "seal": seal})


FORGERIES: dict[str, Callable[[ApprovedOutbound], Any]] = {
    "construct": lambda a: with_seal(a, "0" * 64),
    "construct-own-seal": lambda a: with_seal(a, a.seal),
    "construct-empty-seal": lambda a: with_seal(a, ""),
    "construct-none-seal": lambda a: with_seal(a, None),
    "construct-surrogate-seal": lambda a: with_seal(a, "\ud800"),
    "replace": lambda a: dataclasses.replace(a, content=FORGED),
    "type-call": lambda a: type(a)(**{**fields_of(a), "content": FORGED}),
    "dunder-class": lambda a: a.__class__(**{**fields_of(a), "content": FORGED}),
    "vars": lambda a: vars(outbound_types)["Approved" + "Outbound"](
        **{**fields_of(a), "content": FORGED}
    ),
    "subclass": lambda a: Sub(**{**fields_of(a), "content": FORGED}),
    "setattr": set_in_place,
    "copy-setattr": set_on_copy,
    "object-new": from_object_new,
    "object-new-bare": without_fields,
    "not-an-approval": lambda a: {"content": FORGED},
}


@pytest.mark.parametrize("forge", FORGERIES.values(), ids=FORGERIES)
def test_forged_approval_is_refused(forge: Callable[[ApprovedOutbound], Any]) -> None:
    forged = forge(mint_test_approval())
    with pytest.raises(gateway.GatewayRejectionError) as excinfo:
        gateway.require_approval(AiAction.REPORT_WRITE, PROVIDER, "gpt-test", FORGED, forged)
    assert excinfo.value.status_code == 403
    assert excinfo.value.error.category.value == "sharing_not_approved"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", AiProvider.ANTHROPIC),
        ("model", "gpt-other"),
        ("digest", "e" * 64),
        ("content", "other"),
        ("item_refs", ()),
        ("item_refs", (OutboundRef(type="report", id="r2"),)),
        ("item_refs", (OutboundRef(type="feed_item", id="r1"),)),
        ("item_refs", None),
        ("provider", "openai"),
        ("content", Agreeable("approved content")),
        ("content", b"approved content"),
        ("seal", "0" * 64),
        ("web_tools", True),
        ("web_tools", 0),
        ("web_tools", None),
        ("nonce", "0" * 32),
        ("nonce", None),
        ("nonce", ""),
    ],
)
def test_the_seal_covers_every_field(field: str, value: Any) -> None:
    approved = mint_test_approval()
    assert outbound.approval_is_sealed(approved)
    object.__setattr__(approved, field, value)
    assert not outbound.approval_is_sealed(approved)


def test_the_prompt_must_be_a_plain_string() -> None:
    with pytest.raises(gateway.GatewayRejectionError):
        gateway.require_approval(
            AiAction.REPORT_WRITE, PROVIDER, "gpt-test", Agreeable(FORGED), mint_test_approval()
        )


def test_a_genuine_approval_is_accepted_and_copies_stay_genuine() -> None:
    approved = mint_test_approval()
    for same in (approved, copy.copy(approved), pickle.loads(pickle.dumps(approved))):
        gateway.require_approval(
            AiAction.REPORT_WRITE, PROVIDER, "gpt-test", "approved content", same
        )


@pytest.mark.parametrize("action", list(AiAction))
@pytest.mark.parametrize("web_tools", [False, True])
def test_web_tools_belong_to_research_and_nothing_else(action: AiAction, web_tools: bool) -> None:
    approved = mint_test_approval(web_tools=web_tools)

    def check() -> None:
        gateway.require_approval(action, PROVIDER, "gpt-test", "approved content", approved)

    if action is AiAction.INFERENCE_TEST or web_tools != (action is AiAction.THREAT_RESEARCH):
        with pytest.raises(gateway.GatewayRejectionError) as caught:
            check()
        assert caught.value.error.category.value == "sharing_not_approved"
    else:
        check()


def test_an_approval_cannot_be_given_web_tools() -> None:
    for forged in (
        dataclasses.replace(mint_test_approval(), web_tools=True),
        with_web(mint_test_approval()),
    ):
        with pytest.raises(gateway.GatewayRejectionError):
            gateway.require_approval(
                AiAction.THREAT_RESEARCH, PROVIDER, "gpt-test", "approved content", forged
            )


def with_web(approved: ApprovedOutbound) -> ApprovedOutbound:
    object.__setattr__(approved, "web_tools", True)
    return approved


def test_equal_approvals_are_still_two_approvals() -> None:
    first, second = mint_test_approval(), mint_test_approval()
    assert first.nonce != second.nonce and first.seal != second.seal
    assert first.nonce not in repr(first)


def test_existing_checks_still_apply_to_sealed_approvals() -> None:
    for approved in (
        mint_test_approval(provider=AiProvider.XAI),
        mint_test_approval(model="gpt-other"),
        mint_test_approval(content="other"),
    ):
        with pytest.raises(gateway.GatewayRejectionError):
            gateway.require_approval(
                AiAction.REPORT_WRITE, PROVIDER, "gpt-test", "approved content", approved
            )


async def test_a_forgery_is_refused_before_admission() -> None:
    """Nothing is read, reserved, audited or sent: the factory must not be used."""

    def unused() -> Any:
        raise AssertionError("admission was reached")

    with pytest.raises(gateway.GatewayRejectionError):
        await gateway.run_inference(
            unused,
            actor=cast("Any", None),
            action=AiAction.REPORT_WRITE,
            provider=PROVIDER,
            model="gpt-test",
            prompt=FORGED,
            approved=dataclasses.replace(mint_test_approval(), content=FORGED),
            retry_of=None,
            before_dispatch=unused,
        )


def test_the_key_is_not_the_jwt_secret_and_seals_are_kept_out_of_repr() -> None:
    assert len(outbound._SEAL_KEY) == 32
    assert outbound._hmac_secret() != outbound._SEAL_KEY
    approved = mint_test_approval()
    assert approved.seal not in repr(approved)
    outcome = mint_test_outcome(approved, "text")
    assert outcome.seal is not None and outcome.seal not in repr(outcome)


# ── Research ───────────────────────────────────────────────────────────────


@pytest.fixture
async def admin(db_session: AsyncSession) -> User:
    user = User(username="seal-admin", password_hash="x", role=UserRole.admin)
    db_session.add(user)
    await db_session.commit()
    return user


@pytest.fixture
async def approved(db_session: AsyncSession, admin: User) -> ApprovedOutbound:
    item = ThreatIntelItem(
        dedupe_key="seal", source_name="NVD", item_type="cve", title="t", description="d",
        tlp="clear",
    )  # fmt: skip
    db_session.add(item)
    await db_session.commit()
    return await outbound.approve_feed_research(db_session, admin, PROVIDER, "gpt-r", item.id)


@pytest.mark.parametrize(
    "forge",
    [
        lambda o: dataclasses.replace(o, text=FORGED),
        lambda o: dataclasses.replace(o, record_id=uuid.uuid4()),
        lambda o: dataclasses.replace(o, record_id=None),
        lambda o: dataclasses.replace(o, web=None),
        lambda o: dataclasses.replace(o, web=dataclasses.replace(o.web, sources=("https://x/",))),
        lambda o: dataclasses.replace(o, web=dataclasses.replace(o.web, searches=9)),
        lambda o: dataclasses.replace(o, web=dataclasses.replace(o.web, fetches=9)),
        lambda o: dataclasses.replace(o, seal=None),
        lambda o: dataclasses.replace(o, seal=""),
        lambda o: gateway.InferenceOutcome(
            ok=True, error=None, latency_ms=1, record_id=uuid.uuid4(), text=FORGED
        ),
    ],
)
def test_forged_outcome_is_not_research(
    admin: User, approved: ApprovedOutbound, forge: Callable[[Any], Any]
) -> None:
    genuine = mint_test_outcome(approved, "Summary")
    assert outbound.feed_research(admin, approved, genuine).text == "Summary\n"
    with pytest.raises(outbound.SharingNotApprovedError):
        outbound.feed_research(admin, approved, forge(genuine))


def test_truncation_cannot_be_hidden(admin: User, approved: ApprovedOutbound) -> None:
    cut = mint_test_outcome(approved, "Summary", truncated=True)
    for outcome in (cut, dataclasses.replace(cut, truncated=False)):
        with pytest.raises(outbound.SharingNotApprovedError):
            outbound.feed_research(admin, approved, outcome)


def test_an_incomplete_answer_is_not_research(admin: User, approved: ApprovedOutbound) -> None:
    category = AiErrorCategory.RESEARCH_NOT_PERFORMED
    incomplete = mint_test_outcome(approved, "Summary", incomplete=category)
    unresearched = mint_test_outcome(approved, "Summary", web=None)
    empty = mint_test_outcome(
        approved, "Summary", web=dataclasses.replace(TEST_WEB, retrieved=False)
    )
    for outcome in (
        incomplete,
        dataclasses.replace(incomplete, incomplete=None),
        unresearched,
        empty,
    ):
        with pytest.raises(outbound.SharingNotApprovedError):
            outbound.feed_research(admin, approved, outcome)


def test_research_carries_what_the_tools_returned(admin: User, approved: ApprovedOutbound) -> None:
    research = outbound.feed_research(admin, approved, mint_test_outcome(approved, "Summary"))
    assert research.sources == TEST_WEB.sources
    assert approved.web_tools is True


async def test_the_writer_approval_never_has_web_tools(
    db_session: AsyncSession, admin: User, approved: ApprovedOutbound
) -> None:
    research = outbound.feed_research(admin, approved, mint_test_outcome(approved, "Summary"))
    writer = await outbound.approve_feed_writer(
        db_session, admin, PROVIDER, "gpt-w", research, environment="homelab"
    )
    assert writer.web_tools is False
    assert "https://vendor.example/advisory" in writer.content


def test_an_answer_to_another_approval_is_not_research(
    admin: User, approved: ApprovedOutbound
) -> None:
    other = mint_test_outcome(mint_test_approval(), "Summary")
    with pytest.raises(outbound.SharingNotApprovedError):
        outbound.feed_research(admin, approved, other)


def test_an_altered_approval_holds_no_research(admin: User, approved: ApprovedOutbound) -> None:
    altered = dataclasses.replace(approved, model="gpt-other")
    with pytest.raises(outbound.SharingNotApprovedError):
        outbound.feed_research(admin, altered, mint_test_outcome(altered, "Summary"))


@pytest.mark.parametrize(
    "change",
    [
        {"text": FORGED},
        {"actor_id": "user:x"},
        {"item_id": uuid.uuid4()},
        {"item_fingerprint": "0" * 64},
        {"sources": ("https://invented.example/",)},
        {"sources": ()},
        {"kev": '{"status":"not_listed"}'},
        {"kev": ""},
        {"seal": ""},
        {"seal": None},
    ],
)
async def test_altered_research_never_reaches_the_writer(
    db_session: AsyncSession, admin: User, approved: ApprovedOutbound, change: dict[str, Any]
) -> None:
    research = outbound.feed_research(admin, approved, mint_test_outcome(approved, "Summary"))
    for forged in (
        dataclasses.replace(research, **change),
        FeedResearch(
            **{f.name: getattr(research, f.name) for f in dataclasses.fields(research)} | change
        ),
    ):
        with pytest.raises(outbound.SharingNotApprovedError):
            await outbound.approve_feed_writer(
                db_session, admin, PROVIDER, "gpt-w", forged, environment="homelab"
            )
