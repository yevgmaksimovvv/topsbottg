"""PostgreSQL snapshot, concurrent campaign creation and outbox consistency."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from topsbottg.api import create_app
from topsbottg.chat_outbox import MAX_CHAT_ATTEMPTS, claim_chat_outbox, settle_chat_outbox
from topsbottg.conversations import get_or_create_conversation, lock_conversation_for_message
from topsbottg.models import (
    AdminGrant,
    Base,
    CampaignRecipient,
    ChatMessage,
    ChatMessageOutbox,
    Conversation,
    MessageCampaign,
    Payout,
    PayoutRecipient,
    StudyGroup,
    User,
)
from topsbottg.worker import deliver_chat_outbox


@pytest.fixture
async def postgres_campaign(settings):
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL required")
    schema = f"ci_campaign_{uuid4().hex}"
    admin_engine = create_async_engine(url)
    engine = None
    try:
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema}},
        )
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        app = create_app(settings.model_copy(update={"database_url": url}), factory)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
        ) as client, factory() as session:
            a = StudyGroup(display_code="Группа A", normalized_code="GROUP-A")
            b = StudyGroup(display_code="Группа B", normalized_code="GROUP-B")
            session.add_all([a, b])
            await session.flush()
            users = [
                User(
                    telegram_id=88000 + index, full_name=f"Recipient {index}",
                    study_group_id=a.id if index <= 10 else b.id if index <= 19 else None,
                    registration_completed_at=datetime.now(UTC),
                )
                for index in range(1, 21)
            ]
            session.add_all(users)
            await session.commit()
            yield client, factory, [u.id for u in users], a.id, b.id
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin_engine.dispose()


def _headers(init_data, key="concurrent-post"):
    return {"X-Telegram-Init-Data": init_data, "Idempotency-Key": key}


def _digest(ids):
    return hashlib.sha256(json.dumps(sorted(set(ids)), separators=(",", ":")).encode()).hexdigest()


def _body(ids, a, b, *, text="Всем зарегистрированным"):
    return {
        "user_ids": [ids[0], ids[19], ids[0]], "study_group_ids": [a, b, a], "text": text,
        "recipient_set_sha256": _digest(ids),
    }


@pytest.mark.postgres
async def test_pg_parallel_campaign_post_has_one_frozen_snapshot(postgres_campaign, admin_init_data):
    client, factory, ids, a, b = postgres_campaign
    body = _body(ids, a, b)
    headers = _headers(admin_init_data)
    results = await asyncio.wait_for(asyncio.gather(*[
        client.post("/api/admin/message-campaigns", json=body, headers=headers)
        for _ in range(8)
    ]), timeout=35)
    assert [r.status_code for r in results] == [202] * 8, [r.text for r in results]
    campaign_ids = {r.json()["id"] for r in results}
    assert len(campaign_ids) == 1
    campaign_id = next(iter(campaign_ids))
    assert all(r.json()["recipient_count"] == 20 for r in results)

    async with factory() as session:
        assert await session.scalar(select(func.count(MessageCampaign.id))) == 1
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 20
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 20
        assert await session.scalar(select(func.count(ChatMessage.id))) == 20
        assert await session.scalar(select(func.count(Conversation.id))) == 20
        assert await session.scalar(select(func.count(Payout.id))) == 0
        assert await session.scalar(select(func.count(PayoutRecipient.id))) == 0
        recipients = (await session.scalars(
            select(CampaignRecipient).order_by(CampaignRecipient.user_id)
        )).all()
        assert [rec.user_id for rec in recipients] == ids
        assert len({rec.outbox_id for rec in recipients}) == 20
        user = await session.get(User, ids[0])
        user.study_group_id = b
        await session.commit()

    detail = await client.get(f"/api/admin/message-campaigns/{campaign_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["recipients"][0]["study_group_name"] == "Группа A"
    assert detail.json()["recipient_count"] == 20
    repeat = await client.post("/api/admin/message-campaigns", json=body, headers=headers)
    assert repeat.status_code == 202 and repeat.json()["id"] == campaign_id
    conflict = await client.post("/api/admin/message-campaigns", json=_body(ids, a, b, text="Другой текст"),
                                 headers=headers)
    assert conflict.status_code == 409

    # Different actor, same operation key, is independent.
    async with factory() as session:
        session.add(AdminGrant(telegram_id=555, granted_by_telegram_id=123,
                               granted_at=datetime.now(UTC)))
        await session.commit()


@pytest.mark.postgres
async def test_pg_claims_are_exclusive_and_statuses_come_from_outbox(
    postgres_campaign, admin_init_data
):
    client, factory, ids, a, b = postgres_campaign
    headers = _headers(admin_init_data, key="claim-test")
    response = await client.post("/api/admin/message-campaigns", json={
        "user_ids": ids[:2], "study_group_ids": [], "text": "Отправка",
        "recipient_set_sha256": _digest(ids[:2]),
    }, headers=headers)
    assert response.status_code == 202
    cid = response.json()["id"]
    async with factory() as first:
        [claim] = await claim_chat_outbox(first, limit=1)
        async with factory() as second:
            other = await asyncio.wait_for(claim_chat_outbox(second, limit=1), timeout=5)
            assert len(other) == 1 and other[0].id != claim.id
            # Neither session has yet committed the claims.
            await second.commit()
        await first.commit()
    async with factory() as session:
        statuses = (await session.scalars(
            select(CampaignRecipient.status).where(CampaignRecipient.campaign_id == cid)
        )).all()
        assert statuses == ["sending", "sending"]

    async with factory() as session:
        assert await settle_chat_outbox(
            session, claim, error_code="timeout", outcome_uncertain=True,
        )
        job = await session.get(ChatMessageOutbox, claim.id)
        retry_at = job.retry_at
        await session.commit()
    async with factory() as session:
        recipient = await session.scalar(
            select(CampaignRecipient).where(CampaignRecipient.outbox_id == claim.id)
        )
        assert (recipient.status, recipient.error_code) == ("queued", "timeout")
        [retry] = await claim_chat_outbox(session, now=retry_at)
        assert retry.id == claim.id
        assert retry.attempts == 2
        await session.commit()
    async with factory() as session:
        assert await settle_chat_outbox(session, retry, telegram_message_id=901)
        await session.commit()
    async with factory() as session:
        detail = await session.scalar(
            select(CampaignRecipient).where(CampaignRecipient.outbox_id == claim.id)
        )
        assert detail.status == "sent" and detail.error_code is None
        second_claim = other[0]
        assert await settle_chat_outbox(
            session, second_claim, error_code="blocked", permanent=True
        )
        await session.commit()

    # Simulate previously stored mirror values disagreeing with the durable jobs.
    async with factory() as session:
        sent_recipient, failed_recipient = [await session.scalar(
            select(CampaignRecipient).where(CampaignRecipient.outbox_id == job_id)
        ) for job_id in (claim.id, second_claim.id)]
        sent_recipient.status = "queued"
        sent_recipient.error_code = "mirror_only_error"
        failed_recipient.status = "sent"
        failed_recipient.error_code = None
        user = await session.get(User, sent_recipient.user_id)
        user.full_name = "Updated after campaign creation"
        user.study_group_id = b
        await session.commit()

    detail_url = f"/api/admin/message-campaigns/{cid}"
    detail_response = await client.get(detail_url, headers=headers)
    assert detail_response.status_code == 200
    mixed = detail_response.json()
    assert mixed["status"] == "partially_failed"
    assert mixed["recipient_count"] == 2
    assert mixed["queued_count"] == mixed["sending_count"] == 0
    assert mixed["sent_count"] == mixed["failed_count"] == 1
    assert mixed["delivery_outcome_uncertain_count"] == 1
    recipients = mixed.pop("recipients")
    retry_snapshot = {"retry_failed_sha256": mixed.pop("retry_failed_sha256")}
    assert [r["user_id"] for r in recipients] == ids[:2]
    assert recipients[0]["full_name"] == "Recipient 1"
    assert recipients[0]["study_group_name"] == "Группа A"
    assert {
        r["user_id"]: (r["status"], r["error_code"], r["delivery_outcome_uncertain"]) for r in recipients
    } == {
        sent_recipient.user_id: ("sent", None, True), failed_recipient.user_id: ("failed", "blocked", False),
    }
    history = await client.get("/api/admin/message-campaigns", headers=headers)
    assert history.status_code == 200
    assert history.json()["items"] == [mixed]

    # Two simultaneous retry requests must never create two jobs.
    retried = await asyncio.wait_for(asyncio.gather(
        client.post(f"{detail_url}/retry-failed", headers=headers, json=retry_snapshot),
        client.post(f"{detail_url}/retry-failed", headers=headers, json=retry_snapshot),
    ), timeout=15)
    assert sorted(r.status_code for r in retried) == [200, 409]
    async with factory() as session:
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 2
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 2
        assert await session.scalar(select(func.count(ChatMessage.id))) == 2
        recipient = await session.scalar(
            select(CampaignRecipient).where(CampaignRecipient.outbox_id == second_claim.id)
        )
        assert recipient.retry_count == 1
        assert recipient.status == "queued" and recipient.error_code is None
        sent = await session.get(ChatMessageOutbox, claim.id)
        assert sent.status == "sent" and sent.telegram_message_id == 901
    after = (await client.get(detail_url, headers=headers)).json()
    assert after["queued_count"] == 1 and after["sent_count"] == 1

    async with factory() as stopped_worker:
        [abandoned] = await claim_chat_outbox(stopped_worker)
        assert abandoned.id == second_claim.id and abandoned.attempts == 1
        job = await stopped_worker.get(ChatMessageOutbox, abandoned.id)
        lease_end = job.claimed_until
        await stopped_worker.commit()
    async with factory() as restarted_worker:
        [recovered] = await claim_chat_outbox(restarted_worker, now=lease_end)
        assert recovered.id == abandoned.id and recovered.attempts == 2
        assert recovered.claim_token != abandoned.claim_token
        await restarted_worker.commit()
    async with factory() as session:
        assert not await settle_chat_outbox(session, abandoned, telegram_message_id=902)
        assert await settle_chat_outbox(session, recovered, telegram_message_id=903)
        await session.commit()

    recovered_detail = (await client.get(detail_url, headers=headers)).json()
    assert recovered_detail["status"] == "sent"
    assert recovered_detail["recipient_count"] == recovered_detail["sent_count"] == 2
    assert recovered_detail["delivery_outcome_uncertain_count"] == 2
    assert [r["user_id"] for r in recovered_detail["recipients"]] == ids[:2]
    assert all(r["status"] == "sent" and r["error_code"] is None for r in recovered_detail["recipients"])


@pytest.mark.postgres
async def test_pg_expired_last_campaign_claim_updates_mirror_atomically(postgres_campaign, admin_init_data):
    client, factory, ids, _, _ = postgres_campaign
    headers = _headers(admin_init_data, key="expired-last-claim")
    response = await client.post("/api/admin/message-campaigns", json={
        "user_ids": ids[:1], "study_group_ids": [], "text": "Отправка",
        "recipient_set_sha256": _digest(ids[:1]),
    }, headers=headers)
    assert response.status_code == 202
    campaign_id = response.json()["id"]

    async with factory() as session:
        job = await session.scalar(select(ChatMessageOutbox))
        job.attempts = MAX_CHAT_ATTEMPTS - 1
        [claim] = await claim_chat_outbox(session)
        assert claim.attempts == MAX_CHAT_ATTEMPTS
        lease_end = job.claimed_until
        await session.commit()

    async with factory() as worker, factory() as observer:
        assert await claim_chat_outbox(worker, now=lease_end) == []
        assert await observer.scalar(select(ChatMessageOutbox.status)) == "sending"
        assert await observer.scalar(select(CampaignRecipient.status)) == "sending"
        await worker.rollback()

    async with factory() as worker:
        assert await claim_chat_outbox(worker, now=lease_end) == []
        await worker.commit()
    async with factory() as observer:
        job = await observer.get(ChatMessageOutbox, claim.id)
        recipient = await observer.scalar(select(CampaignRecipient))
        assert (job.status, job.error_code) == (recipient.status, recipient.error_code) == (
            "failed", "attempts_exhausted",
        )
        assert job.outcome_uncertain is True
        assert job.claim_token is None and job.claimed_until is None
        assert recipient.retry_count == 0

    response = await client.get(f"/api/admin/message-campaigns/{campaign_id}", headers=headers)
    assert response.status_code == 200
    detail = response.json()
    assert detail["status"] == "failed"
    assert detail["recipient_count"] == detail["failed_count"] == detail["delivery_outcome_uncertain_count"] == 1
    assert detail["recipients"][0]["error_code"] == "attempts_exhausted"


@pytest.mark.postgres
async def test_pg_campaign_failed_creation_rolls_back_every_outbox(
    postgres_campaign, admin_init_data, monkeypatch
):
    import topsbottg.campaigns as campaigns

    client, factory, ids, a, b = postgres_campaign
    original = campaigns.insert_campaign_messages

    async def fail_after_writing_outbox(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("simulated outbox insert failure")

    monkeypatch.setattr(campaigns, "insert_campaign_messages", fail_after_writing_outbox)
    with pytest.raises(RuntimeError, match="simulated outbox"):
        await client.post("/api/admin/message-campaigns", json={
            "user_ids": ids[:10], "study_group_ids": [], "text": "rollback",
            "recipient_set_sha256": _digest(ids[:10]),
        }, headers=_headers(admin_init_data, key="atomic-rollback"))
    async with factory() as session:
        for table in (MessageCampaign, CampaignRecipient, ChatMessageOutbox, ChatMessage, Conversation):
            assert await session.scalar(select(func.count()).select_from(table)) == 0
    monkeypatch.setattr(campaigns, "insert_campaign_messages", original)
    good = await client.post("/api/admin/message-campaigns", json={
        "user_ids": ids[:10], "study_group_ids": [], "text": "rollback",
        "recipient_set_sha256": _digest(ids[:10]),
    }, headers=_headers(admin_init_data, key="atomic-rollback"))
    assert good.status_code == 202 and good.json()["recipient_count"] == 10


@pytest.mark.postgres
async def test_pg_revoked_admin_between_preview_and_create(
    postgres_campaign, dynamic_admin_init_data
):
    client, factory, ids, a, b = postgres_campaign
    criteria = {"user_ids": [ids[19]], "study_group_ids": [a]}
    payload = {**criteria, "text": "Привет"}
    headers = _headers(dynamic_admin_init_data, "revoked-actor")
    async with factory() as session:
        grant = AdminGrant(telegram_id=555, granted_by_telegram_id=123,
                           granted_at=datetime.now(UTC))
        session.add(grant)
        await session.commit()
        grant_id = grant.id
    assert (await client.post("/api/admin/message-campaigns/preview",
                              json=criteria, headers=headers)).status_code == 200
    async with factory() as session:
        grant = await session.get(AdminGrant, grant_id)
        grant.revoked_at = datetime.now(UTC)
        await session.commit()
    assert (await client.post("/api/admin/message-campaigns", json=payload,
                              headers=headers)).status_code == 403
    assert (await client.get("/api/admin/message-campaigns", headers=headers)).status_code == 403
    async with factory() as session:
        assert await session.scalar(select(func.count(MessageCampaign.id))) == 0


@pytest.mark.postgres
async def test_pg_20_recipients_deliver_to_20_permanent_conversations(
    postgres_campaign, admin_init_data,
):
    client, factory, ids, a, b = postgres_campaign
    headers = _headers(admin_init_data, "twenty-deliveries")
    response = await client.post(
        "/api/admin/message-campaigns",
        headers=headers, json=_body(ids, a, b),
    )
    assert response.status_code == 202
    campaign_id = response.json()["id"]

    class Delivered:
        def __init__(self):
            self.destinations = []
            self.counter = 4000

        async def send_message(self, chat_id, text, **kwargs):
            self.destinations.append((chat_id, text))
            self.counter += 1
            return SimpleNamespace(message_id=self.counter)

    bot = Delivered()
    for _ in range(20):
        await deliver_chat_outbox(bot, factory)
    assert len(bot.destinations) == 20
    assert len({chat_id for chat_id, _ in bot.destinations}) == 20
    assert set(bot.destinations) == {
        (88000 + i, "Всем зарегистрированным") for i in range(1, 21)
    }
    detail = (await client.get(
        f"/api/admin/message-campaigns/{campaign_id}", headers=headers,
    )).json()
    assert detail["status"] == "sent" and detail["sent_count"] == 20
    assert detail["queued_count"] == detail["sending_count"] == detail["failed_count"] == 0
    async with factory() as session:
        assert await session.scalar(select(func.count(ChatMessage.id))) == 20
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 20
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 20
        assert await session.scalar(select(func.count(Conversation.id))) == 20
        assert await session.scalar(select(func.count(Payout.id))) == 0
        assert await session.scalar(select(func.count(PayoutRecipient.id))) == 0


@pytest.mark.postgres
async def test_pg_same_key_is_scoped_to_admin_not_globally(
    postgres_campaign, admin_init_data, dynamic_admin_init_data,
):
    client, factory, ids, a, b = postgres_campaign
    body = {"user_ids": ids[:1], "study_group_ids": [], "text": "Администраторы",
            "recipient_set_sha256": _digest(ids[:1])}
    async with factory() as session:
        session.add(AdminGrant(
            telegram_id=555, granted_by_telegram_id=123, granted_at=datetime.now(UTC),
        ))
        await session.commit()
    one = await client.post(
        "/api/admin/message-campaigns",
        headers=_headers(admin_init_data, "shared-key"), json=body,
    )
    two = await client.post(
        "/api/admin/message-campaigns",
        headers=_headers(dynamic_admin_init_data, "shared-key"), json=body,
    )
    assert one.status_code == two.status_code == 202
    assert one.json()["id"] != two.json()["id"]
    async with factory() as session:
        assert await session.scalar(select(func.count(MessageCampaign.id))) == 2
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 2
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 2
        assert await session.scalar(select(func.count(Conversation.id))) == 1


@pytest.mark.postgres
async def test_pg_campaign_list_batches_counts_without_loading_recipients(
    postgres_campaign, admin_init_data,
):
    """A hundred campaign summaries must cost two SQL queries, not N+1 or collection hydration."""
    client, factory, user_ids, _, _ = postgres_campaign
    campaign_count = 105
    statuses = ("queued", "sending", "sent", "failed")
    async with factory() as session:
        await session.execute(
            insert(Conversation),
            [{"user_id": uid} for uid in user_ids],
        )
        conversation_ids = dict((await session.execute(
            select(Conversation.user_id, Conversation.id)
        )).all())
        campaign_ids = (await session.scalars(
            insert(MessageCampaign).returning(MessageCampaign.id),
            [
                {
                    "admin_telegram_id": 123, "idempotency_key": f"batch-{i}",
                    "payload_fingerprint": "a" * 64, "text": "Объявление",
                    "user_ids": user_ids, "study_group_ids": [],
                    "recipient_count": len(user_ids),
                }
                for i in range(campaign_count)
            ],
        )).all()
        items = [
            (cid, uid, conversation_ids[uid], statuses[i % len(statuses)])
            for i, cid in enumerate(campaign_ids)
            for uid in user_ids
        ]
        await session.execute(insert(ChatMessage), [
            {
                "conversation_id": conversation_id,
                "direction": "outgoing", "kind": "text", "text": "Объявление",
                "author_admin_telegram_id": 123, "source": "campaign",
            }
            for _, _, conversation_id, _ in items
        ])
        message_ids = (await session.scalars(
            select(ChatMessage.id).order_by(ChatMessage.id)
        )).all()
        assert len(message_ids) == campaign_count * len(user_ids)
        await session.execute(insert(ChatMessageOutbox), [
            {
                "message_id": message_id,
                "conversation_id": conversation_id, "admin_telegram_id": 123,
                "idempotency_key": f"batch-{cid}-{uid}",
                "payload_fingerprint": "b" * 64, "status": status,
            }
            for message_id, (cid, uid, conversation_id, status)
            in zip(message_ids, items, strict=True)
        ])
        outbox_ids = (await session.scalars(
            select(ChatMessageOutbox.id).order_by(ChatMessageOutbox.id)
        )).all()
        assert len(outbox_ids) == len(items)
        await session.execute(insert(CampaignRecipient), [
            {
                "campaign_id": cid, "user_id": uid,
                "full_name": f"Recipient {uid}", "study_group_name": None,
                "conversation_id": conversation_id, "message_id": message_id,
                "outbox_id": outbox_id, "status": status,
            }
            for (cid, uid, conversation_id, status), message_id, outbox_id
            in zip(items, message_ids, outbox_ids, strict=True)
        ])
        await session.commit()

    sql_statements = []
    loaded_recipients = []

    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith("select "):
            sql_statements.append(" ".join(statement.lower().split()))

    def capture_load(session, instance):
        if isinstance(instance, CampaignRecipient):
            loaded_recipients.append(instance.id)

    engine = factory.kw["bind"]
    event.listen(engine.sync_engine, "before_cursor_execute", capture_sql)
    event.listen(Session, "loaded_as_persistent", capture_load)
    try:
        page = await client.get(
            "/api/admin/message-campaigns?limit=100",
            headers=_headers(admin_init_data),
        )
        first_sql = list(sql_statements)
        assert page.status_code == 200, page.text
        assert len(page.json()["items"]) == 100
        assert page.json()["next_cursor"]
        assert not loaded_recipients, "List endpoint hydrated campaign recipients"
        assert len([sql for sql in first_sql if "from message_campaigns" in sql]) == 1
        batches = [
            sql for sql in first_sql
            if "from campaign_recipients join chat_message_outbox" in sql
        ]
        assert len(batches) == 1, first_sql
        assert (
            "group by campaign_recipients.campaign_id, chat_message_outbox.status"
            in batches[0]
        )
        assert len(first_sql) <= 4, first_sql
        expected_by_id = {
            cid: statuses[i % len(statuses)] for i, cid in enumerate(campaign_ids)
        }
        for summary in page.json()["items"]:
            expected = expected_by_id[summary["id"]]
            assert summary["status"] == expected
            assert summary[f"{expected}_count"] == len(user_ids)
            assert sum(summary[f"{s}_count"] for s in statuses) == len(user_ids)
            assert "recipients" not in summary

        sql_statements.clear()
        cursor = page.json()["next_cursor"]
        next_page = await client.get(
            "/api/admin/message-campaigns",
            params={"cursor": cursor, "limit": 100},
            headers=_headers(admin_init_data),
        )
        assert next_page.status_code == 200
        assert len(next_page.json()["items"]) == 5
        assert next_page.json()["next_cursor"] is None
        assert len([sql for sql in sql_statements if "from message_campaigns" in sql]) == 1
        assert len([
            sql for sql in sql_statements
            if "from campaign_recipients join chat_message_outbox" in sql
        ]) == 1
        assert not loaded_recipients
    finally:
        event.remove(Session, "loaded_as_persistent", capture_load)
        event.remove(engine.sync_engine, "before_cursor_execute", capture_sql)



@pytest.mark.postgres
@pytest.mark.parametrize("change", ["add", "remove", "replace", "registration", "empty"])
async def test_pg_confirmed_recipient_set_change_rolls_back(
    postgres_campaign, admin_init_data, change,
):
    client, factory, ids, a, b = postgres_campaign
    headers = _headers(admin_init_data, "changed")
    criteria = {"study_group_ids": [a]}
    url = "/api/admin/message-campaigns"
    preview = await client.post(url + "/preview", headers=headers, json=criteria)
    assert preview.status_code == 200
    digest = preview.json()["recipient_set_sha256"]
    assert digest == _digest(ids[:10])
    async with factory() as session:
        if change in ("add", "replace"):
            (await session.get(User, ids[10])).study_group_id = a
        if change in ("remove", "replace"):
            (await session.get(User, ids[0])).study_group_id = b
        if change == "registration":
            (await session.get(User, ids[0])).registration_completed_at = None
        if change == "empty":
            for uid in ids[:10]:
                (await session.get(User, uid)).study_group_id = b
        await session.commit()
    body = {**criteria, "text": "Confirmed"}
    for payload in [
        body, {**body, "recipient_set_sha256": "bad"},
        {**body, "recipient_set_sha256": None},
    ]:
        response = await client.post(url, headers=headers, json=payload)
        assert response.status_code == 422, response.text
    response = await client.post(url, headers=headers, json={**body, "recipient_set_sha256": digest})
    assert response.status_code == 409
    assert response.json()["detail"] == "campaign_recipient_set_changed"
    async with factory() as session:
        for table in (MessageCampaign, CampaignRecipient, ChatMessage, ChatMessageOutbox, Conversation):
            assert await session.scalar(select(func.count()).select_from(table)) == 0
    fresh = (await client.post(url + "/preview", headers=headers, json=criteria)).json()
    response = await client.post(url, headers=headers, json={
        **body, "recipient_set_sha256": fresh["recipient_set_sha256"],
    })
    if change == "empty":
        assert fresh["recipient_set_sha256"] == _digest([])
        assert response.status_code == 422
        async with factory() as session:
            for table in (MessageCampaign, CampaignRecipient, ChatMessage, ChatMessageOutbox, Conversation):
                assert await session.scalar(select(func.count()).select_from(table)) == 0
        return
    assert response.status_code == 202, response.text
    cid = response.json()["id"]
    saved_ids = [row["user_id"] for row in fresh["recipients"]]
    async with factory() as session:
        (await session.get(User, saved_ids[0])).study_group_id = b
        await session.commit()
    for payload in (body, {**body, "recipient_set_sha256": fresh["recipient_set_sha256"]}):
        replay = await client.post(url, headers=headers, json=payload)
        assert replay.status_code == 202 and replay.json()["id"] == cid
    detail = (await client.get(f"{url}/{cid}", headers=headers)).json()
    assert [row["user_id"] for row in detail["recipients"]] == saved_ids
    for payload in (
        {**body, "recipient_set_sha256": digest},
        {**body, "text": "different", "recipient_set_sha256": fresh["recipient_set_sha256"]},
    ):
        conflict = await client.post(url, headers=headers, json=payload)
        assert conflict.status_code == 409
        assert conflict.json()["detail"] == "idempotency key reused with different payload"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(MessageCampaign)) == 1
        for table in (CampaignRecipient, ChatMessage, ChatMessageOutbox, Conversation):
            assert await session.scalar(select(func.count()).select_from(table)) == len(saved_ids)


@pytest.mark.postgres
async def test_pg_all_registered_campaign_validates_snapshot_and_replays(
    postgres_campaign, admin_init_data, non_admin_init_data,
):
    client, factory, ids, a, _ = postgres_campaign
    preview_url = "/api/admin/message-campaigns/preview"
    create_url = "/api/admin/message-campaigns"
    criteria = {"scope": "all_registered"}
    headers = _headers(admin_init_data, "all-registered")

    async with factory() as session:
        extra = [
            User(
                telegram_id=88100 + index, full_name=f"Recipient {index + 21}",
                study_group_id=None, registration_completed_at=datetime.now(UTC),
            )
            for index in range(34)
        ]
        replacement = User(telegram_id=88200, full_name="Incomplete registration")
        session.add_all([
            *extra, replacement,
            User(telegram_id=88201, full_name=" Без ФИО ", registration_completed_at=datetime.now(UTC)),
            User(telegram_id=88202, full_name=" ", registration_completed_at=datetime.now(UTC)),
        ])
        await session.commit()
        expected = ids + [user.id for user in extra]
        replacement_id = replacement.id

    assert (await client.post(preview_url, json=criteria,
                              headers=_headers(non_admin_init_data))).status_code == 403
    assert (await client.post(preview_url, json={**criteria, "user_ids": ids[:1]},
                              headers=headers)).status_code == 422
    assert (await client.post(preview_url, json={**criteria, "study_group_ids": [a]},
                              headers=headers)).status_code == 422
    empty = await client.post(preview_url, json={}, headers=headers)
    assert empty.json()["recipient_count"] == 0
    preview = await client.post(preview_url, json=criteria, headers=headers)
    audience = preview.json()
    assert audience["recipient_count"] == 54
    assert [row["user_id"] for row in audience["recipients"]] == expected
    assert audience["recipients"][50]["study_group_name"] is None
    body = {**criteria, "text": "Расписание", "recipient_set_sha256": audience["recipient_set_sha256"]}

    async with factory() as session:
        old_user = await session.get(User, ids[0])
        old_user.registration_completed_at = None
        new_user = await session.get(User, replacement_id)
        new_user.registration_completed_at = datetime.now(UTC)
        await session.commit()
    assert (await client.post(create_url, headers=headers, json=body)).json() == {
        "detail": "campaign_recipient_set_changed",
    }
    async with factory() as session:
        assert await session.scalar(select(func.count(MessageCampaign.id))) == 0

    expected = expected[1:] + [replacement_id]
    body["recipient_set_sha256"] = _digest(expected)
    results = await asyncio.wait_for(asyncio.gather(*[
        client.post(create_url, headers=headers, json=body) for _ in range(4)
    ]), timeout=35)
    assert all(result.status_code == 202 for result in results)
    assert len({result.json()["id"] for result in results}) == 1
    campaign_id = results[0].json()["id"]

    async with factory() as session:
        assert await session.scalar(select(func.count(MessageCampaign.id))) == 1
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 54
        assert await session.scalar(
            select(func.count(ChatMessage.id)).where(ChatMessage.source == "campaign")
        ) == 54
        assert await session.scalar(select(func.count(PayoutRecipient.id))) == 0
        new_user = await session.get(User, replacement_id)
        new_user.registration_completed_at = None
        await session.commit()
    again = await client.post(create_url, headers=headers, json=body)
    assert again.status_code == 202 and again.json()["id"] == campaign_id
    manual = {**body, "scope": "manual"}
    assert (await client.post(create_url, headers=headers, json=manual)).status_code == 409
    no_digest = {field: value for field, value in body.items() if field != "recipient_set_sha256"}
    assert (await client.post(create_url, headers=headers, json=no_digest)).status_code == 422
    detail = await client.get(f"{create_url}/{campaign_id}", headers=headers)
    assert [row["user_id"] for row in detail.json()["recipients"]] == expected


@pytest.mark.postgres
async def test_pg_large_campaign_notifies_once_and_retry_rejects_stale_failed_set(
    postgres_campaign, admin_init_data,
):
    client, factory, ids, _, _ = postgres_campaign
    async with factory() as session:
        extra = [
            User(
                telegram_id=190000 + index, full_name=f"Recipient {index + 21}",
                registration_completed_at=datetime.now(UTC),
            )
            for index in range(110)
        ]
        session.add_all(extra)
        await session.commit()
        ids.extend(user.id for user in extra)
    assert len(ids) == 130
    headers = _headers(admin_init_data, "large-campaign")
    notifications = []
    statements = []
    engine = factory.kw["bind"].sync_engine

    def capture_notify(_conn, _cursor, statement, params, _context, _many):
        statements.append(statement)
        if "pg_notify(" in statement:
            notifications.append(params[-1])

    event.listen(engine, "before_cursor_execute", capture_notify)
    try:
        created = await client.post("/api/admin/message-campaigns", headers=headers, json={
            "scope": "all_registered", "text": "Расписание",
            "recipient_set_sha256": _digest(ids),
        })
        assert created.status_code == 202
        assert created.json()["recipient_count"] == 130
        assert len(statements) <= 15, statements
        assert notifications == ['["chat.changed",{}]']

        url = f"/api/admin/message-campaigns/{created.json()['id']}"
        retry_url = url + "/retry-failed"
        async with factory() as session:
            jobs = list((await session.scalars(select(ChatMessageOutbox).order_by(ChatMessageOutbox.id))).all())
            final_job_id = jobs[-1].id
            for job in jobs[:-1]:
                job.status = "failed"
            await session.commit()
        stale = (await client.get(url, headers=headers)).json()["retry_failed_sha256"]

        async with factory() as session:
            final_job = await session.get(ChatMessageOutbox, final_job_id)
            final_job.status = "failed"
            final_job.outcome_uncertain = True
            await session.commit()
        assert (await client.post(retry_url, headers=headers, json={
            "retry_failed_sha256": stale,
        })).status_code == 409
        assert (await client.post(retry_url, headers=headers)).status_code == 409
        current = (await client.get(url, headers=headers)).json()
        assert current["failed_count"] == 130
        assert notifications == ['["chat.changed",{}]']

        confirmation = {"retry_failed_sha256": current["retry_failed_sha256"]}
        retried = await client.post(retry_url, headers=headers, json=confirmation)
        assert retried.status_code == 200 and retried.json()["queued_count"] == 130
        assert notifications == ['["chat.changed",{}]', '["chat.changed",{}]']

        async with factory() as session:
            final_job = await session.get(ChatMessageOutbox, final_job_id)
            final_job.status = "failed"
            await session.commit()
        assert (await client.post(retry_url, headers=headers, json=confirmation)).status_code == 409
        assert len(notifications) == 2
    finally:
        event.remove(engine, "before_cursor_execute", capture_notify)


@pytest.mark.postgres
async def test_pg_overlapping_campaigns_wait_for_the_shared_message_lock(
    postgres_campaign, admin_init_data,
):
    client, factory, ids, _, _ = postgres_campaign
    engine = factory.kw["bind"].sync_engine
    both_attempted = asyncio.Event()
    lock_statements = []
    message_inserts = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        if "FOR NO KEY UPDATE" in statement:
            lock_statements.append(statement)
            if len(lock_statements) == 2:
                both_attempted.set()
        if statement.startswith("INSERT INTO chat_messages"):
            message_inserts.append(statement)

    async with factory() as session:
        conversations = [
            await get_or_create_conversation(session, user_id=user_id)
            for user_id in ids[:3]
        ]
        await session.commit()
        await lock_conversation_for_message(session, conversation_id=conversations[1].id)
        body = {"user_ids": ids[:3], "text": "Расписание", "recipient_set_sha256": _digest(ids[:3])}
        event.listen(engine, "before_cursor_execute", observe)
        requests = asyncio.gather(*[
            client.post("/api/admin/message-campaigns", headers=_headers(admin_init_data, key), json=body)
            for key in ("first-overlap", "second-overlap")
        ])
        try:
            await asyncio.wait_for(both_attempted.wait(), timeout=10)
            assert not message_inserts
        finally:
            await session.rollback()
            event.remove(engine, "before_cursor_execute", observe)
            responses = await asyncio.wait_for(requests, timeout=15)

    assert [response.status_code for response in responses] == [202, 202]
    async with factory() as session:
        assert await session.scalar(select(func.count(ChatMessage.id))) == 6
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 6
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 6


@pytest.mark.postgres
async def test_pg_different_batch_boundaries_provision_before_locking(
    postgres_campaign, admin_init_data, monkeypatch,
):
    import topsbottg.campaigns as campaigns

    client, factory, ids, _, _ = postgres_campaign
    async with factory() as session:
        extra = [
            User(telegram_id=91000 + i, full_name=f"Extra {i}", registration_completed_at=datetime.now(UTC))
            for i in range(481)
        ]
        session.add_all(extra)
        await get_or_create_conversation(session, user_id=ids[0])
        await session.commit()
        everyone = ids + [user.id for user in extra]

    original = campaigns.lock_campaign_conversations
    provision = campaigns.provision_campaign_conversations
    locked = asyncio.Event()
    overlap = asyncio.Event()

    async def lock_first_batch(session, user_ids):
        rows = await original(session, user_ids)
        if len(user_ids) == 500:
            # The other transaction must wait on the new conversation, not hold
            # its unique key while waiting on our first conversation.
            assert await session.scalar(select(Conversation.id).where(Conversation.user_id == everyone[-1]))
            locked.set()
            await asyncio.wait_for(overlap.wait(), timeout=10)
        return rows

    async def start_provision(session, user_ids):
        if len(user_ids) == 2:
            await asyncio.wait_for(locked.wait(), timeout=10)
            overlap.set()
        await provision(session, user_ids)

    monkeypatch.setattr(campaigns, "lock_campaign_conversations", lock_first_batch)
    monkeypatch.setattr(campaigns, "provision_campaign_conversations", start_provision)
    pair = [everyone[0], everyone[-1]]
    responses = await asyncio.wait_for(asyncio.gather(*[
        client.post("/api/admin/message-campaigns", headers=_headers(admin_init_data, key), json={
            **criteria, "text": "Расписание", "recipient_set_sha256": _digest(expected),
        })
        for key, criteria, expected in (
            ("large-overlap", {"scope": "all_registered"}, everyone),
            ("small-overlap", {"user_ids": pair}, pair),
        )
    ]), timeout=30)
    assert [response.status_code for response in responses] == [202, 202]
    async with factory() as session:
        assert await session.scalar(select(func.count(Conversation.id))) == 501
        assert await session.scalar(select(func.count(ChatMessageOutbox.id))) == 503
        assert await session.scalar(select(func.count(CampaignRecipient.id))) == 503
