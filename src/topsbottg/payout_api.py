from __future__ import annotations

import logging
from collections import Counter
from typing import Literal, Protocol

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from topsbottg.access import AccessDenied
from topsbottg.config import Settings
from topsbottg.db import get_session
from topsbottg.logging_utils import log_event
from topsbottg.models import (
    PaymentReply,
    Payout,
    PayoutDeliveryFailure,
    PayoutRecipient,
    PayoutSendReceipt,
    PayoutStatus,
)
from topsbottg.schemas import (
    AddRecipientsIn,
    MarkPaidIn,
    PayoutCreate,
    PayoutLifecycleConfirmation,
    PayoutOut,
    PayoutSendPreviewIn,
    PayoutSendPreviewOut,
    PayoutSendReceiptOut,
    PayoutSendSelectedIn,
    PayoutUpdate,
    RecipientOut,
    ReplyOut,
    RetryRecipientIn,
    SendAdditionalPayoutIn,
)
from topsbottg.services import (
    AdditionalPayoutConflict,
    InvalidAdditionalRecipients,
    PayoutClosedConflict,
    PayoutCreateConflict,
    PayoutDeliveryRetryConflict,
    PayoutLifecycleConflict,
    PayoutNoticesTooLong,
    PayoutRecipientSetConflict,
    PayoutSendKeyConflict,
    SnapshotVersionConflict,
    add_recipients,
    archive_payout,
    cancel_payout,
    cancel_recipient,
    complete_payout,
    count_payout_recipients_by_status,
    create_payout,
    delete_payout,
    format_payout_period_label,
    get_latest_replies_for_recipients,
    get_payout,
    get_payout_recipients,
    list_payouts,
    mark_paid,
    payout_send_lock,
    payout_workflow_from_statuses,
    preview_payout_send,
    retry_failed_recipient,
    send_additional_payout,
    send_selected_payout,
    update_payout,
)


def serialize_payout(
    payout: Payout,
    recipients: list[PayoutRecipient] | None = None,
    *,
    counts: dict[str, int] | None = None,
) -> PayoutOut:
    if counts is None:
        counts = Counter(recipient.status for recipient in recipients or [])
    total = sum(counts.values())
    cancelled = counts.get("cancelled", 0)
    return PayoutOut(
        id=payout.id,
        period_start_day=payout.period_start_day,
        period_start_month=payout.period_start_month,
        period_end_day=payout.period_end_day,
        period_end_month=payout.period_end_month,
        period_label=format_payout_period_label(
            payout.period_start_day,
            payout.period_start_month,
            payout.period_end_day,
            payout.period_end_month,
        ),
        message_template=payout.message_template,
        message_before_period=payout.message_before_period,
        message_after_period=payout.message_after_period,
        status=payout.status,
        archived_at=payout.archived_at,
        workflow_state=payout_workflow_from_statuses(payout, set(counts)),
        paid_recipient_count=counts.get("paid", 0),
        recipient_count=total,
        active_recipient_count=total - cancelled,
        ready_for_payment_count=counts.get("payment_received", 0),
        awaiting_confirmation_count=sum(
            counts.get(status, 0) for status in ("pending", "sending", "sent", "payment_required")
        ),
        delivery_error_count=counts.get("failed", 0),
        cancelled_recipient_count=cancelled,
        created_by_telegram_id=payout.created_by_telegram_id,
        created_at=payout.created_at,
        updated_at=payout.updated_at,
    )


def serialize_payout_snapshot(
    payout: Payout, recipients: list[PayoutRecipient], replies: dict[int, PaymentReply] | None = None
) -> dict[str, object]:
    payout_out = serialize_payout(payout, recipients)
    return {
        "detail": {"payout": payout_out},
        "payout": payout_out,
        "recipients": [
            serialize_recipient(recipient, latest_reply=(replies or {}).get(recipient.id)) for recipient in recipients
        ],
    }


def serialize_recipient(recipient: PayoutRecipient, *, latest_reply: PaymentReply | None = None) -> RecipientOut:
    reply = None
    if latest_reply is None and "payment_replies" not in inspect(recipient).unloaded and recipient.payment_replies:
        latest_reply = max(recipient.payment_replies, key=lambda item: item.id)
    if latest_reply is not None:
        reply = ReplyOut(
            id=latest_reply.id,
            raw_text=latest_reply.raw_text,
            parsed=latest_reply.parsed,
            created_at=latest_reply.created_at,
        )
    failure = recipient.delivery_failure
    return RecipientOut(
        id=recipient.id,
        user_id=recipient.user_id,
        full_name=recipient.user.full_name,
        telegram_user_id=recipient.user.telegram_id,
        telegram_id=recipient.user.telegram_id,
        status=recipient.status,
        sent_at=recipient.sent_at,
        failed_at=recipient.failed_at,
        failure_reason=failure.message if failure else None,
        failure_code=failure,
        delivery_retry_count=recipient.delivery_retry_count,
        retry_not_before=(
            recipient.delivery_retry_not_before if failure is PayoutDeliveryFailure.rate_limited else None
        ),
        replied_at=recipient.replied_at,
        paid_at=recipient.paid_at,
        paid_by_admin_id=recipient.paid_by_admin_id,
        paid_note=recipient.paid_note,
        payment_profile_snapshot=recipient.payment_profile_snapshot,
        payment_snapshot_version=recipient.payment_snapshot_version,
        payment_snapshot_updated_at=recipient.payment_snapshot_updated_at,
        reply=reply,
    )


class _RequireAdmin(Protocol):
    async def __call__(
        self, init_data: str | None, settings: Settings, session: AsyncSession, *, lock_grant: bool = False,
    ) -> int: ...


def register_payout_routes(
    app: FastAPI, settings: Settings, _require_admin: _RequireAdmin, *, logger: logging.Logger,
) -> None:
    @app.get("/api/admin/payouts")
    async def admin_payouts(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
        limit: int | None = Query(default=None, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        before_id: int | None = Query(default=None, ge=1),
    ) -> list[PayoutOut]:
        actor_telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "admin_payouts_list_requested",
            "Админ запросил список выплат",
            actor_telegram_id=actor_telegram_id,
        )
        payout_rows = await list_payouts(session, limit=limit, offset=offset, before_id=before_id)
        counts = await count_payout_recipients_by_status(session, [payout.id for payout in payout_rows])
        payouts = [serialize_payout(payout, counts=counts.get(payout.id, {})) for payout in payout_rows]
        log_event(
            logger,
            "INFO",
            "admin_payouts_list_completed",
            "Список выплат сформирован",
            actor_telegram_id=actor_telegram_id,
            result_count=len(payouts),
        )
        return payouts

    @app.post("/api/admin/payouts")
    async def admin_create_payout(
        payload: PayoutCreate,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> PayoutOut:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        if payload.require_idempotency and idempotency_key is None:
            raise HTTPException(status_code=400, detail="payout_create_key_required")
        if idempotency_key is not None and (
            not 1 <= len(idempotency_key) <= 128
            or any(not 33 <= ord(char) <= 126 for char in idempotency_key)
        ):
            raise HTTPException(status_code=400, detail="invalid_payout_create_key")
        log_event(
            logger,
            "INFO",
            "payout_create_requested",
            "Админ запросил создание выплаты",
            actor_telegram_id=telegram_id,
            recipients_count=0,
        )
        try:
            payout = await create_payout(
                session,
                actor_telegram_id=telegram_id,
                payload=payload.model_dump(exclude={"require_idempotency"}),
                idempotency_key=idempotency_key,
            )
        except PayoutCreateConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            log_event(
                logger,
                "ERROR",
                "payout_create_failed",
                "Не удалось создать выплату",
                actor_telegram_id=telegram_id,
                reason="validation_error",
            )
            log_event(
                logger,
                "ERROR",
                "admin_api_request_failed",
                "Ошибка обработки админского API",
                route="/api/admin/payouts",
                action="payout_create_requested",
                status_code=400,
                reason="validation_error",
                actor_telegram_id=telegram_id,
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        await session.refresh(payout)
        if payout.deleted_at is not None:
            raise HTTPException(status_code=410, detail="payout_create_hidden")
        log_event(
            logger,
            "INFO",
            "payout_create_completed",
            "Запрос создания выплаты обработан",
            actor_telegram_id=telegram_id,
            payout_id=payout.id,
        )
        recipients = await get_payout_recipients(session, payout.id) if idempotency_key is not None else []
        return serialize_payout(payout, recipients)

    @app.get("/api/admin/payouts/{payout_id}")
    async def admin_payout_detail(
        payout_id: int,
        include_replies: bool = True,
        check_recipient_id: int | None = Query(default=None, gt=0),
        check_status: Literal["sent", "partially_failed"] | None = None,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        await _require_admin(x_telegram_init_data, settings, session)
        payout = await get_payout(session, payout_id)
        if payout is None:
            raise HTTPException(status_code=404, detail="payout not found")
        # A single expanded card needs only its current snapshot. Fall back to the
        # complete response on any lifecycle change, missing row or payment.
        if check_recipient_id and check_status and payout.status == check_status and not include_replies:
            row = (await session.execute(
                select(PayoutRecipient.payment_profile_snapshot, PayoutRecipient.payment_snapshot_version)
                .join(Payout, Payout.id == PayoutRecipient.payout_id)
                .where(
                    Payout.id == payout_id, Payout.deleted_at.is_(None), Payout.archived_at.is_(None),
                    Payout.status == check_status, PayoutRecipient.id == check_recipient_id,
                    PayoutRecipient.status == "payment_received",
                )
            )).one_or_none()
            if row is not None:
                return {"payout_id": payout_id, "status": check_status, "checked_recipient": {
                    "id": check_recipient_id, "payment_profile_snapshot": row.payment_profile_snapshot,
                    "payment_snapshot_version": row.payment_snapshot_version,
                }}
            await session.refresh(payout)
            if payout.deleted_at is not None:
                raise HTTPException(status_code=404, detail="payout not found")
        recipients = await get_payout_recipients(session, payout_id)
        replies = (await get_latest_replies_for_recipients(
            session, [recipient.id for recipient in recipients]
        )) if include_replies else {}
        return {
            "payout": serialize_payout(payout, recipients),
            "recipients": [
                serialize_recipient(recipient, latest_reply=replies.get(recipient.id)) for recipient in recipients
            ],
        }

    @app.get("/api/admin/payouts/{payout_id}/summary")
    async def admin_payout_summary(
        payout_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PayoutOut:
        await _require_admin(x_telegram_init_data, settings, session)
        payout = await get_payout(session, payout_id)
        if payout is None:
            raise HTTPException(status_code=404, detail="payout not found")
        counts = await count_payout_recipients_by_status(session, [payout_id])
        return serialize_payout(payout, counts=counts.get(payout_id, {}))

    # Check administration rights before validating lifecycle confirmation data.
    async def require_payout_lifecycle_admin(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> int:
        return await _require_admin(x_telegram_init_data, settings, session)

    @app.delete("/api/admin/payouts/{payout_id}", status_code=204)
    async def admin_delete_payout(
        payout_id: int,
        expected_status: PayoutStatus = Query(description="Payout status shown at confirmation."),
        actor_id: int = Depends(require_payout_lifecycle_admin),
        session: AsyncSession = Depends(get_session),
    ) -> None:
        async with payout_send_lock(payout_id, session):
            payout = await get_payout(session, payout_id)
            if payout is None:
                raise HTTPException(status_code=404, detail="payout not found")
            try:
                await delete_payout(session, payout, actor_telegram_id=actor_id, expected_status=expected_status)
            except PayoutLifecycleConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/admin/payouts/{payout_id}")
    async def admin_update_payout(
        payout_id: int,
        payload: PayoutUpdate,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PayoutOut:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_update_requested",
            "Админ запросил обновление выплаты",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
        )
        payout = await get_payout(session, payout_id)
        if payout is None:
            log_event(
                logger,
                "WARNING",
                "admin_api_request_failed",
                "Ошибка обработки админского API",
                route="/api/admin/payouts/{payout_id}",
                action="payout_update_requested",
                status_code=404,
                reason="payout_not_found",
                actor_telegram_id=telegram_id,
                payout_id=payout_id,
            )
            raise HTTPException(status_code=404, detail="payout not found")
        try:
            payout = await update_payout(
                session,
                payout,
                actor_telegram_id=telegram_id,
                payload=payload.model_dump(exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        await session.refresh(payout)
        log_event(
            logger,
            "INFO",
            "payout_update_completed",
            "Выплата обновлена",
            actor_telegram_id=telegram_id,
            payout_id=payout.id,
        )
        return serialize_payout(payout, await get_payout_recipients(session, payout_id))

    @app.post("/api/admin/payouts/{payout_id}/recipients")
    async def admin_add_recipients(
        payout_id: int,
        payload: AddRecipientsIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, int]:
        actor_telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_recipients_requested",
            "Админ запросил добавление получателей",
            actor_telegram_id=actor_telegram_id,
            payout_id=payout_id,
            recipients_count=len(payload.user_ids),
        )
        payout = await session.scalar(
            select(Payout)
            .where(Payout.id == payout_id, Payout.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payout is None:
            raise HTTPException(status_code=404, detail="payout not found")
        if payout.status != PayoutStatus.draft.value:
            raise HTTPException(status_code=409, detail="Добавлять получателей можно только в черновик")
        try:
            created = await add_recipients(session, payout, payload.user_ids)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await session.commit()
        log_event(
            logger,
            "INFO",
            "payout_recipients_completed",
            "Получатели добавлены",
            actor_telegram_id=actor_telegram_id,
            payout_id=payout_id,
            result_count=len(created),
        )
        return {"created": len(created)}

    @app.delete("/api/admin/payouts/{payout_id}/recipients/{recipient_id}")
    async def admin_delete_recipient(
        payout_id: int,
        recipient_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, str]:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_delete_requested",
            "Админ запросил удаление получателя",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
        )
        async with payout_send_lock(payout_id, session):
            payout = await get_payout(session, payout_id)
            if payout is None:
                raise HTTPException(status_code=404, detail="payout not found")
            recipient = await session.scalar(
                select(PayoutRecipient).where(
                    PayoutRecipient.id == recipient_id, PayoutRecipient.payout_id == payout_id
                )
            )
            if recipient is None:
                raise HTTPException(status_code=404, detail="recipient not found")
            try:
                await cancel_recipient(session, recipient, actor_telegram_id=telegram_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        log_event(
            logger,
            "INFO",
            "payout_delete_completed",
            "Получатель удалён",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
        )
        return {"status": "ok"}

    @app.post("/api/admin/payouts/{payout_id}/send")
    async def admin_send_payout(
        payout_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> None:
        await _require_admin(x_telegram_init_data, settings, session)
        if await get_payout(session, payout_id) is None:
            raise HTTPException(status_code=404, detail="payout not found")
        raise HTTPException(status_code=409, detail="Откройте актуальную версию приложения и подтвердите получателей.")

    @app.post("/api/admin/payouts/{payout_id}/send-preview")
    async def admin_preview_payout_send(
        payout_id: int,
        payload: PayoutSendPreviewIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PayoutSendPreviewOut:
        await _require_admin(x_telegram_init_data, settings, session)
        payout = await get_payout(session, payout_id)
        if payout is None:
            raise HTTPException(status_code=404, detail="payout not found")
        if payout.status != PayoutStatus.draft.value:
            raise HTTPException(status_code=409, detail="payout can only be sent from draft")
        return await preview_payout_send(session, payout_id, payload.user_ids)

    async def perform_selected_payout_send(
        payout_id: int,
        payload: PayoutSendSelectedIn,
        session: AsyncSession,
        x_telegram_init_data: str | None,
        idempotency_key: str | None,
        *,
        versioned: bool,
    ) -> PayoutSendReceiptOut | dict[str, object]:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        if versioned and idempotency_key is None:
            raise HTTPException(status_code=400, detail="payout_send_key_required")
        if idempotency_key is not None and (
            not 1 <= len(idempotency_key) <= 128
            or any(not 33 <= ord(char) <= 126 for char in idempotency_key)
        ):
            raise HTTPException(status_code=400, detail="invalid_payout_send_key")
        if versioned and payload.confirmed_user_ids is None:
            raise HTTPException(status_code=422, detail="payout_send_confirmation_required")
        log_event(
            logger,
            "INFO",
            "payout_send_selected_requested",
            "Админ запросил отправку выплаты с выбранными получателями",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipients_count=len(payload.user_ids),
        )
        if not 1 <= payout_id <= 2**31 - 1:
            raise HTTPException(status_code=404, detail="payout not found")
        try:
            result = await send_selected_payout(
                session,
                payout_id,
                actor_telegram_id=telegram_id,
                user_ids=payload.user_ids,
                confirmed_user_ids=payload.confirmed_user_ids,
                owner_ids=settings.admin_ids_set,
                idempotency_key=idempotency_key,
            )
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except PayoutSendKeyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="payout not found") from exc
        except PayoutRecipientSetConflict as exc:
            raise HTTPException(
                status_code=409, detail={"code": str(exc), "preview": exc.preview.model_dump()}
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        if isinstance(result, PayoutSendReceipt):
            return PayoutSendReceiptOut(payout_id=payout_id, recipient_count=result.recipient_count)
        payout = result
        await session.refresh(payout)
        recipients = await get_payout_recipients(session, payout_id)
        log_event(
            logger,
            "INFO",
            "payout_send_selected_completed",
            "Выплата отправлена с выбранными получателями",
            actor_telegram_id=telegram_id,
            payout_id=payout.id,
            result_status=payout.status,
            result_count=len(recipients),
        )
        replies = await get_latest_replies_for_recipients(session, [recipient.id for recipient in recipients])
        return serialize_payout_snapshot(payout, recipients, replies)

    @app.post("/api/admin/payouts/{payout_id}/send-selected")
    async def admin_send_selected_payout(
        payout_id: int,
        payload: PayoutSendSelectedIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> PayoutSendReceiptOut | dict[str, object]:
        return await perform_selected_payout_send(
            payout_id, payload, session, x_telegram_init_data, idempotency_key, versioned=False
        )

    @app.post("/api/admin/payouts/{payout_id}/send-selected-v2", response_model=PayoutSendReceiptOut)
    async def admin_send_selected_payout_v2(
        payout_id: int,
        payload: PayoutSendSelectedIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> PayoutSendReceiptOut | dict[str, object]:
        return await perform_selected_payout_send(
            payout_id, payload, session, x_telegram_init_data, idempotency_key, versioned=True
        )

    @app.post("/api/admin/payouts/{payout_id}/send-additional")
    async def admin_send_additional_payout(
        payout_id: int,
        payload: SendAdditionalPayoutIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            payout, added, already_present = await send_additional_payout(
                session, payout_id, actor_telegram_id=telegram_id, user_ids=payload.user_ids
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AdditionalPayoutConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except InvalidAdditionalRecipients as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except PayoutNoticesTooLong as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.refresh(payout)
        recipients = await get_payout_recipients(session, payout_id)
        replies = await get_latest_replies_for_recipients(session, [recipient.id for recipient in recipients])
        return {
            **serialize_payout_snapshot(payout, recipients, replies),
            "added_count": len(added),
            "added_user_ids": added,
            "already_present_user_ids": already_present,
        }

    async def update_payout_lifecycle(
        payout_id: int,
        session: AsyncSession,
        telegram_id: int,
        operation: Literal["close", "cancel"],
        *,
        confirmation: PayoutLifecycleConfirmation | None = None,
        init_data: str | None = None,
    ) -> PayoutOut:
        closing = operation == "close"
        log_event(
            logger,
            "INFO",
            f"payout_{operation}_requested",
            "Админ запросил закрытие выплаты" if closing else "Админ запросил отмену выплаты",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
        )

        async def change() -> Payout:
            payout = await get_payout(session, payout_id, for_update=confirmation is not None)
            if confirmation is not None:
                # Wait for the payout first, then hold the grant through the commit.
                await _require_admin(init_data, settings, session, lock_grant=True)
            if payout is None:
                raise HTTPException(status_code=404, detail="payout not found")
            transition = complete_payout if closing else cancel_payout
            try:
                return await transition(session, payout, actor_telegram_id=telegram_id, confirmation=confirmation)
            except PayoutLifecycleConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not closing or confirmation is not None:
            async with payout_send_lock(payout_id, session):
                payout = await change()
        else:
            payout = await change()
            await session.commit()
        await session.refresh(payout)
        log_event(
            logger,
            "INFO",
            f"payout_{operation}_completed",
            "Выплата закрыта" if closing else "Выплата отменена",
            actor_telegram_id=telegram_id,
            payout_id=payout.id,
            result_status=payout.status,
        )
        return serialize_payout(payout, await get_payout_recipients(session, payout_id))

    @app.post("/api/admin/payouts/{payout_id}/close")
    async def admin_close_payout(
        payout_id: int,
        session: AsyncSession = Depends(get_session),
        telegram_id: int = Depends(require_payout_lifecycle_admin),
    ) -> PayoutOut:
        return await update_payout_lifecycle(payout_id, session, telegram_id, "close")

    @app.post("/api/admin/payouts/{payout_id}/cancel")
    async def admin_cancel_payout(
        payout_id: int,
        session: AsyncSession = Depends(get_session),
        telegram_id: int = Depends(require_payout_lifecycle_admin),
    ) -> PayoutOut:
        return await update_payout_lifecycle(payout_id, session, telegram_id, "cancel")

    @app.post("/api/admin/payouts/{payout_id}/lifecycle/archive")
    async def admin_archive_payout(
        payout_id: int,
        confirmation: PayoutLifecycleConfirmation,
        session: AsyncSession = Depends(get_session),
        telegram_id: int = Depends(require_payout_lifecycle_admin),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PayoutOut:
        async with payout_send_lock(payout_id, session):
            payout = await get_payout(session, payout_id, for_update=True)
            await _require_admin(x_telegram_init_data, settings, session, lock_grant=True)
            if payout is None:
                raise HTTPException(status_code=404, detail="payout not found")
            try:
                payout = await archive_payout(
                    session, payout, actor_telegram_id=telegram_id, confirmation=confirmation,
                )
            except PayoutLifecycleConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        await session.refresh(payout)
        counts = await count_payout_recipients_by_status(session, [payout.id])
        return serialize_payout(payout, counts=counts.get(payout.id, {}))

    @app.post("/api/admin/payouts/{payout_id}/lifecycle/{operation}")
    async def admin_confirm_payout_lifecycle(
        payout_id: int,
        operation: Literal["close", "cancel"],
        confirmation: PayoutLifecycleConfirmation,
        session: AsyncSession = Depends(get_session),
        telegram_id: int = Depends(require_payout_lifecycle_admin),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PayoutOut:
        # An older API rejects this route instead of accepting an unguarded transition.
        return await update_payout_lifecycle(
            payout_id, session, telegram_id, operation,
            confirmation=confirmation, init_data=x_telegram_init_data,
        )

    async def queue_recipient_retry(
        payout_id: int,
        recipient_id: int,
        expected_retry_count: int | None,
        session: AsyncSession,
        init_data: str | None,
    ) -> RecipientOut:
        telegram_id = await _require_admin(init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_retry_requested",
            "Админ запросил повторную отправку получателя",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
        )
        async with payout_send_lock(payout_id, session):
            # Match the payout lifecycle lock order. Revocation can finish while this row is busy.
            await session.scalar(select(Payout.id).where(Payout.id == payout_id).with_for_update())
            await _require_admin(init_data, settings, session, lock_grant=True)
            recipient = await session.scalar(
                select(PayoutRecipient)
                .where(PayoutRecipient.id == recipient_id, PayoutRecipient.payout_id == payout_id)
            )
            if recipient is None:
                raise HTTPException(status_code=404, detail="recipient not found")
            try:
                recipient = await retry_failed_recipient(
                    session,
                    recipient,
                    actor_telegram_id=telegram_id,
                    expected_retry_count=expected_retry_count,
                )
            except PayoutDeliveryRetryConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        log_event(
            logger,
            "INFO",
            "payout_retry_completed",
            "Получатель поставлен в очередь на повторную отправку",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
            result_status=recipient.status,
        )
        return serialize_recipient(recipient)

    @app.post("/api/admin/payouts/{payout_id}/recipients/{recipient_id}/retry")
    async def admin_retry_recipient(
        payout_id: int,
        recipient_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> RecipientOut:
        return await queue_recipient_retry(payout_id, recipient_id, None, session, x_telegram_init_data)

    # A previous API version must reject the new path without ignoring its confirmation snapshot.
    @app.post("/api/admin/payouts/{payout_id}/recipients/{recipient_id}/retry-delivery")
    async def admin_retry_recipient_with_confirmation(
        payout_id: int,
        recipient_id: int,
        payload: RetryRecipientIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> RecipientOut:
        return await queue_recipient_retry(
            payout_id, recipient_id, payload.expected_retry_count, session, x_telegram_init_data,
        )

    @app.get("/api/admin/payouts/{payout_id}/recipients")
    async def admin_payout_recipients(
        payout_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> list[RecipientOut]:
        actor_telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_recipients_list_requested",
            "Админ запросил список получателей выплаты",
            actor_telegram_id=actor_telegram_id,
            payout_id=payout_id,
        )
        if await get_payout(session, payout_id) is None:
            raise HTTPException(status_code=404, detail="payout not found")
        recipients = await get_payout_recipients(session, payout_id)
        replies = await get_latest_replies_for_recipients(session, [recipient.id for recipient in recipients])
        result = [serialize_recipient(recipient, latest_reply=replies.get(recipient.id)) for recipient in recipients]
        log_event(
            logger,
            "INFO",
            "payout_recipients_list_completed",
            "Список получателей сформирован",
            actor_telegram_id=actor_telegram_id,
            payout_id=payout_id,
            result_count=len(result),
        )
        return result

    @app.post("/api/admin/payouts/{payout_id}/recipients/{recipient_id}/mark-paid")
    async def admin_mark_paid(
        payout_id: int,
        recipient_id: int,
        payload: MarkPaidIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> RecipientOut:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "payout_status_change_requested",
            "Админ запросил отметку выплаты получателю",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
        )
        recipient = await session.scalar(
            select(PayoutRecipient)
            .options(selectinload(PayoutRecipient.user))
            .options(selectinload(PayoutRecipient.payment_replies))
            .where(PayoutRecipient.id == recipient_id, PayoutRecipient.payout_id == payout_id)
        )
        if recipient is None:
            raise HTTPException(status_code=404, detail="recipient not found")
        try:
            recipient = await mark_paid(
                session,
                recipient,
                actor_telegram_id=telegram_id,
                paid_at=payload.paid_at,
                paid_note=payload.paid_note,
                expected_snapshot_version=payload.expected_snapshot_version,
            )
        except SnapshotVersionConflict as exc:
            raise HTTPException(status_code=409, detail="payment_details_changed") from exc
        except PayoutClosedConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()
        log_event(
            logger,
            "INFO",
            "payout_status_change_completed",
            "Статус получателя обновлён",
            actor_telegram_id=telegram_id,
            payout_id=payout_id,
            recipient_id=recipient_id,
            result_status=recipient.status,
        )
        return serialize_recipient(recipient)
