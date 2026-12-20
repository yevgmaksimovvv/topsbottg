from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from typing import Literal

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from topsbottg.access import AccessDenied, require_admin, require_owner, revoke_admin
from topsbottg.admin_events import (
    ADMIN_EVENT_PING,
    ADMIN_EVENTS_TOKEN_TTL_SECONDS,
    PostgresAdminEvents,
    consume_postgres_token,
    issue_postgres_token,
)
from topsbottg.attachment_api import register_attachment_routes
from topsbottg.campaign_api import register_campaign_routes
from topsbottg.chat_api import register_conversation_routes
from topsbottg.config import Settings
from topsbottg.db import get_session
from topsbottg.invitations import (
    InvitationConflict,
    cancel_invitation,
    create_invitation,
    find_candidate,
    list_invitations,
    search_candidates,
)
from topsbottg.logging_utils import log_event
from topsbottg.models import (
    AdminGrant,
    PaymentProfile,
    PaymentReply,
    Payout,
    PayoutDeliveryFailure,
    PayoutRecipient,
    PayoutSendReceipt,
    PayoutStatus,
    StudyGroup,
    User,
)
from topsbottg.schemas import (
    AddRecipientsIn,
    AdminEventsTokenOut,
    AdminInvitationCreateIn,
    MarkPaidIn,
    PaymentProfileRevealOut,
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
    StudyGroupOut,
    UserOut,
    UserPageOut,
)
from topsbottg.security import InitDataError, validate_telegram_init_data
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
    cancel_payout,
    cancel_recipient,
    complete_payout,
    configure_admin_events,
    consume_admin_events_token,
    create_payout,
    delete_payout,
    format_payout_period_label,
    get_latest_replies_for_recipients,
    get_payment_profile_for_admin_reveal,
    get_payout,
    get_payout_recipients,
    get_payout_recipients_for_payouts,
    get_user_by_id,
    issue_admin_events_token,
    list_payouts,
    list_users,
    log_audit,
    mark_paid,
    payout_send_lock,
    payout_workflow_state,
    preview_payout_send,
    retry_failed_recipient,
    send_additional_payout,
    send_selected_payout,
    update_payout,
)
from topsbottg.worker import worker_heartbeat_status

logger = logging.getLogger(__name__)


async def _require_admin(
    init_data: str | None, settings: Settings, session: AsyncSession, *, lock_grant: bool = False,
) -> int:
    if not init_data:
        log_event(
            logger,
            "WARNING",
            "admin_api_access_denied",
            "Доступ к админскому API отклонён",
            reason="missing_init_data",
            status_code=401,
        )
        raise HTTPException(status_code=401, detail="initData required")
    try:
        data = validate_telegram_init_data(
            init_data,
            settings.bot_token,
            max_age_seconds=settings.mini_app_init_data_max_age_seconds,
        )
    except InitDataError as exc:
        log_event(
            logger,
            "WARNING",
            "admin_api_access_denied",
            "Доступ к админскому API отклонён",
            reason="invalid_init_data",
            status_code=401,
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    try:
        await require_admin(session, data.user_id, settings.admin_ids_set, lock_grant=lock_grant)
    except AccessDenied as exc:
        log_event(
            logger,
            "WARNING",
            "admin_api_access_denied",
            "Доступ к админскому API отклонён",
            reason="non_admin",
            status_code=403,
            actor_telegram_id=data.user_id,
        )
        raise HTTPException(status_code=403, detail="admin only") from exc
    except SQLAlchemyError as exc:
        log_event(
            logger,
            "ERROR",
            "admin_api_access_denied",
            "Не удалось проверить роль администратора",
            reason="database_unavailable",
            status_code=503,
            actor_telegram_id=data.user_id,
        )
        raise HTTPException(status_code=503, detail="authorization unavailable") from exc
    log_event(
        logger,
        "INFO",
        "admin_api_access_allowed",
        "Доступ к админскому API разрешён",
        actor_telegram_id=data.user_id,
    )
    return data.user_id


def serialize_user(user: User, profile: PaymentProfile | None) -> UserOut:
    has_payment_profile = bool(profile and profile.raw_payment_details and profile.raw_payment_details.strip())
    return UserOut(
        id=user.id,
        telegram_user_id=user.telegram_id,
        telegram_id=user.telegram_id,
        full_name=user.full_name,
        study_group=(
            StudyGroupOut(id=user.study_group.id, code=user.study_group.display_code)
            if user.study_group is not None
            else None
        ),
        has_payment_profile=has_payment_profile,
        payment_profile_id=getattr(profile, "id", None) if has_payment_profile else None,
    )


def serialize_payment_reveal(user: User, profile: PaymentProfile) -> PaymentProfileRevealOut:
    return PaymentProfileRevealOut(
        user_id=user.id,
        telegram_user_id=user.telegram_id,
        full_name=user.full_name,
        raw_payment_details=profile.raw_payment_details,
    )


def serialize_payout(payout: Payout, recipients: list[PayoutRecipient] | None = None) -> PayoutOut:
    recipients = recipients or []
    active = [recipient for recipient in recipients if recipient.status != "cancelled"]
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
        workflow_state=payout_workflow_state(payout, recipients),
        paid_recipient_count=sum(recipient.status == "paid" for recipient in recipients),
        recipient_count=len(recipients),
        active_recipient_count=len(active),
        ready_for_payment_count=sum(recipient.status == "payment_received" for recipient in active),
        awaiting_confirmation_count=sum(
            recipient.status in {"pending", "sending", "sent", "payment_required"} for recipient in active
        ),
        delivery_error_count=sum(recipient.status == "failed" for recipient in active),
        cancelled_recipient_count=len(recipients) - len(active),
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


def _sse_frame(event_type: str, payload: dict[str, object]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _sse_permission_valid(telegram_id: int, settings: Settings, session_factory) -> bool:
    try:
        async with session_factory() as session:
            await require_admin(session, telegram_id, settings.admin_ids_set)
        return True
    except (AccessDenied, SQLAlchemyError):
        return False


async def _admin_events_stream(
    *, telegram_id: int, settings: Settings, session_factory, broadcaster
):
    queue = broadcaster.subscribe()
    try:
        if isinstance(broadcaster, PostgresAdminEvents) and not broadcaster.ready.is_set():
            return
        if not await _sse_permission_valid(telegram_id, settings, session_factory):
            return
        yield _sse_frame(ADMIN_EVENT_PING, {})
        while True:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=5)
                if message is None:
                    return
                frame = _sse_frame(message["event"], message["payload"])
            except TimeoutError:
                frame = _sse_frame(ADMIN_EVENT_PING, {})
            # Перепроверяем роль перед каждым SSE-событием, чтобы отзыв прав закрывал активный поток.
            if not await _sse_permission_valid(telegram_id, settings, session_factory):
                return
            yield frame
    finally:
        broadcaster.unsubscribe(queue)


async def check_database_ready(session_factory) -> bool:
    try:
        async with session_factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        return False
    return True


def _check_telegram_ready_sync(bot_token: str, timeout_seconds: float) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
            if getattr(response, "status", None) != 200:
                return False
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    return payload.get("ok") is True


async def check_telegram_ready(bot_token: str, timeout_seconds: float = 3.0) -> bool:
    return await asyncio.to_thread(_check_telegram_ready_sync, bot_token, timeout_seconds)


async def get_readiness_checks(settings: Settings, session_factory) -> dict[str, str]:
    database_ok = await check_database_ready(session_factory)
    telegram_ok = await check_telegram_ready(settings.bot_token)
    return {
        "database": "ok" if database_ok else "failed",
        "telegram": "ok" if telegram_ok else "failed",
    }


def create_app(settings: Settings, session_factory, *, broadcaster=None, lifespan=None) -> FastAPI:
    app = FastAPI(title="topsbottg", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = session_factory
    postgres = session_factory.kw["bind"].dialect.name == "postgresql"
    app.state.admin_events_broadcaster = broadcaster or configure_admin_events()[0]
    app.state.telegram_health_checked_until = 0.0
    app.state.telegram_health_ok = False
    app.state.telegram_health_lock = asyncio.Lock()

    @app.middleware("http")
    async def admin_cache_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/admin/"):
            response.headers["Cache-Control"] = "no-cache" if request.url.path == "/api/admin/events" else "no-store"
            response.headers["Pragma"] = "no-cache"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        if role_healthz := getattr(app.state, "role_healthz", None):
            return await role_healthz()
        bot_task = getattr(app.state, "bot_task", None)
        if bot_task is None:
            checks = await get_readiness_checks(settings, session_factory)
        else:
            # Кэшируем Telegram getMe на 60 секунд, чтобы не вызывать Bot API на каждом healthcheck.
            async with app.state.telegram_health_lock:
                now = asyncio.get_running_loop().time()
                if now >= app.state.telegram_health_checked_until:
                    app.state.telegram_health_ok = await check_telegram_ready(settings.bot_token)
                    app.state.telegram_health_checked_until = now + 60
                telegram_ready = app.state.telegram_health_ok and not bot_task.done()
            worker_task = getattr(app.state, "worker_task", None)
            worker_alive = (
                worker_task is not None and not worker_task.done()
                and worker_heartbeat_status(
                    getattr(app.state, "worker_heartbeat", None), now, getattr(app.state, "worker_progress", None),
                ) != "heartbeat_stale"
            )
            checks = {
                "database": "ok" if await check_database_ready(session_factory) else "failed",
                "telegram": "ok" if telegram_ready else "failed",
                "worker": "ok" if worker_alive else "failed",
            }
        status = "ok" if all(value == "ok" for value in checks.values()) else "error"
        return JSONResponse({"status": status, "checks": checks}, status_code=200 if status == "ok" else 503)

    @app.get("/api/admin/me")
    async def admin_me(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        return {
            "telegram_user_id": telegram_id,
            "telegram_id": telegram_id,
            "is_admin": True,
            "role": "owner" if telegram_id in settings.admin_ids_set else "admin",
        }

    @app.post("/api/admin/events-token", response_model=AdminEventsTokenOut)
    async def admin_events_token(
        response: Response,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> AdminEventsTokenOut:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        if postgres:
            try:
                token = await issue_postgres_token(session, telegram_id)
            except SQLAlchemyError as exc:
                raise HTTPException(status_code=503, detail="events unavailable") from exc
        else:
            token = issue_admin_events_token(telegram_id).token
        response.set_cookie(
            "topsbottg_events", token, max_age=ADMIN_EVENTS_TOKEN_TTL_SECONDS,
            path="/api/admin/events", httponly=True, secure=True, samesite="strict",
        )
        return AdminEventsTokenOut(expires_in=ADMIN_EVENTS_TOKEN_TTL_SECONDS)

    @app.get("/api/admin/events")
    async def admin_events(
        token: str | None = Cookie(default=None, alias="topsbottg_events"),
    ) -> StreamingResponse:
        if not token:
            raise HTTPException(status_code=401, detail="token required")
        async with session_factory() as session:
            try:
                if postgres:
                    telegram_id = await consume_postgres_token(session, token)
                else:
                    consumed = consume_admin_events_token(token)
                    telegram_id = consumed.telegram_id if consumed else None
                if telegram_id is None:
                    raise HTTPException(status_code=403, detail="invalid token")
                # The administrator may have lost access since the token was issued.
                await require_admin(session, telegram_id, settings.admin_ids_set)
            except AccessDenied as exc:
                raise HTTPException(status_code=403, detail="admin only") from exc
            except SQLAlchemyError as exc:
                raise HTTPException(status_code=503, detail="authorization unavailable") from exc
        response = StreamingResponse(
            _admin_events_stream(
                telegram_id=telegram_id,
                settings=settings,
                session_factory=session_factory,
                broadcaster=app.state.admin_events_broadcaster,
            ),
            media_type="text/event-stream",
        )
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Accel-Buffering"] = "no"
        response.headers["Connection"] = "keep-alive"
        return response

    @app.get("/api/admin/admin-directory")
    async def admin_directory(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> list[dict[str, object]]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            require_owner(actor_id, settings.admin_ids_set)
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc

        active = list(
            await session.scalars(
                select(AdminGrant).where(AdminGrant.revoked_at.is_(None))
                .order_by(AdminGrant.telegram_id)
            )
        )
        owner_ids = settings.admin_ids_set
        all_ids = owner_ids | {grant.telegram_id for grant in active}
        users = list(
            await session.scalars(select(User).where(User.telegram_id.in_(all_ids)))
        ) if all_ids else []
        known = {user.telegram_id: user for user in users}
        def card(telegram_id: int, role: str) -> dict[str, object]:
            user = known.get(telegram_id)
            return {
                "telegram_id": telegram_id,
                "role": role,
                "full_name": user.full_name if user and user.full_name != "Без ФИО" else None,
            }

        return [
            *(card(telegram_id, "owner") for telegram_id in sorted(owner_ids)),
            *(card(grant.telegram_id, "admin") for grant in active if grant.telegram_id not in owner_ids),
        ]

    @app.get("/api/admin/admin-grants")
    async def admin_grants(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> list[dict[str, object]]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            require_owner(actor_id, settings.admin_ids_set)
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        grants = await session.scalars(
            select(AdminGrant).where(AdminGrant.revoked_at.is_(None)).order_by(AdminGrant.telegram_id)
        )
        return [
            {"telegram_id": grant.telegram_id, "granted_at": grant.granted_at}
            for grant in grants
            if grant.telegram_id not in settings.admin_ids_set
        ]

    @app.delete("/api/admin/admin-grants/{telegram_id}", status_code=204)
    async def admin_revoke_grant(
        telegram_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> None:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            await revoke_admin(
                session,
                actor_telegram_id=actor_id,
                target_telegram_id=telegram_id,
                owner_ids=settings.admin_ids_set,
            )
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await session.commit()

    @app.get("/api/admin/admin-candidates")
    async def admin_candidates(
        search: str | None = Query(default=None, max_length=128),
        telegram_id: int | None = Query(default=None, gt=0),
        study_group_id: int | None = Query(default=None, gt=0),
        limit: int = Query(default=30, ge=1, le=50),
        offset: int = Query(default=0, ge=0),
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            require_owner(actor_id, settings.admin_ids_set)
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        if search is not None and telegram_id is not None:
            raise HTTPException(status_code=422, detail="Укажите ФИО или Telegram ID.")
        if search is None and telegram_id is None and study_group_id is None:
            raise HTTPException(status_code=422, detail="Укажите ФИО, Telegram ID или группу.")

        if search is not None:
            name = " ".join(search.split())
            if not name:
                raise HTTPException(status_code=422, detail="Введите ФИО или Telegram ID.")
            if name.isascii() and name.isdecimal():
                telegram_id = int(name)
                if not 0 < telegram_id < 2**63:
                    raise HTTPException(status_code=422, detail="Неверный Telegram ID.")
            else:
                if len(name) < 2:
                    raise HTTPException(status_code=422, detail="Укажите хотя бы два символа ФИО.")
                users, has_more = await search_candidates(
                    session, name=name, study_group_id=study_group_id, limit=limit, offset=offset,
                )
        elif telegram_id is None:
            users, has_more = await search_candidates(
                session, name="", study_group_id=study_group_id, limit=limit, offset=offset,
            )
        if telegram_id is not None:
            # Exact ID search works even when a user's name or study group is not filled in.
            user = await find_candidate(session, telegram_id=telegram_id)
            users, has_more = ([user] if user else []), False

        active_ids = set()
        if users:
            active_ids = set((await session.scalars(
                select(AdminGrant.telegram_id).where(
                    AdminGrant.telegram_id.in_(user.telegram_id for user in users),
                    AdminGrant.revoked_at.is_(None),
                )
            )).all())

        return {
            "items": [
                {
                    "telegram_id": user.telegram_id,
                    "full_name": user.full_name if user.full_name != "Без ФИО" else None,
                    "study_group": user.study_group.display_code if user.study_group else None,
                    "role": (
                        "owner" if user.telegram_id in settings.admin_ids_set
                        else "admin" if user.telegram_id in active_ids else None
                    ),
                }
                for user in users
            ],
            "has_more": has_more,
        }

    @app.get("/api/admin/admin-invitations")
    async def admin_list_invitations(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> list[dict[str, object]]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            invitations = await list_invitations(session, actor_id=actor_id, owner_ids=settings.admin_ids_set)
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        user_ids = {item.target_telegram_id for item in invitations}
        users = list(
            await session.scalars(select(User).where(User.telegram_id.in_(user_ids)))
        ) if user_ids else []
        known = {user.telegram_id: user for user in users}
        return [
            {
                "id": item.id,
                "target_telegram_id": item.target_telegram_id,
                "status": item.status,
                "expires_at": item.expires_at,
                "delivered_at": item.delivered_at,
                "delivery_state": item.delivery_state,
                "created_at": item.created_at,
                "full_name": (
                    known[item.target_telegram_id].full_name
                    if item.target_telegram_id in known and
                    known[item.target_telegram_id].full_name != "Без ФИО" else None
                ),
            }
            for item in invitations
        ]

    @app.post("/api/admin/admin-invitations", status_code=201)
    async def admin_create_invitation(
        payload: AdminInvitationCreateIn,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            require_owner(actor_id, settings.admin_ids_set)
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc

        try:
            invitation = await create_invitation(
                session, actor_id=actor_id,
                target_id=payload.target_telegram_id, owner_ids=settings.admin_ids_set,
            )
            await session.commit()
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        except (InvitationConflict, IntegrityError) as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "id": invitation.id,
            "target_telegram_id": invitation.target_telegram_id,
            "status": invitation.status,
            "expires_at": invitation.expires_at,
        }

    @app.post("/api/admin/admin-invitations/{invitation_id}/cancel")
    async def admin_cancel_invitation(
        invitation_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, str]:
        actor_id = await _require_admin(x_telegram_init_data, settings, session)
        try:
            result = await cancel_invitation(
                session, actor_id=actor_id, invitation_id=invitation_id,
                owner_ids=settings.admin_ids_set,
            )
        except AccessDenied as exc:
            raise HTTPException(status_code=403, detail="owner only") from exc
        if result == "missing":
            raise HTTPException(status_code=404, detail="invitation not found")
        if result not in {"cancelled", "expired"}:
            raise HTTPException(status_code=409, detail="invitation already processed")
        await session.commit()
        return {"status": result}

    @app.get("/api/admin/study-groups", response_model=list[StudyGroupOut])
    async def admin_study_groups(
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> list[StudyGroupOut]:
        await _require_admin(x_telegram_init_data, settings, session)
        groups = await session.scalars(
            select(StudyGroup)
            .where(
                select(User.id).where(User.study_group_id == StudyGroup.id).exists()
            )
            .order_by(StudyGroup.normalized_code, StudyGroup.id)
        )
        return [StudyGroupOut(id=group.id, code=group.display_code) for group in groups]

    @app.get("/api/admin/users")
    async def admin_users(
        search: str | None = Query(default=None),
        has_payment_profile: bool | None = Query(default=None),
        registered_only: bool = Query(default=False),
        study_group_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> UserPageOut:
        actor_telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "admin_users_list_requested",
            "Админ запросил список пользователей",
            actor_telegram_id=actor_telegram_id,
            limit=limit,
            offset=offset,
        )
        rows = await list_users(
            session,
            search=search,
            has_payment_profile=has_payment_profile,
            study_group_id=study_group_id,
            registered_only=registered_only,
            limit=limit + 1,
            offset=offset,
        )
        has_more = len(rows) > limit
        if not has_more and len(rows) == limit and limit == 100:
            extra_rows = await list_users(
                session,
                search=search,
                has_payment_profile=has_payment_profile,
                study_group_id=study_group_id,
                registered_only=registered_only,
                limit=1,
                offset=offset + limit,
            )
            has_more = bool(extra_rows)
        page_rows = rows[:limit]
        log_event(
            logger,
            "INFO",
            "admin_users_list_completed",
            "Список пользователей сформирован",
            actor_telegram_id=actor_telegram_id,
            limit=limit,
            offset=offset,
            result_count=len(page_rows),
            has_more=has_more,
        )
        return UserPageOut(
            items=[serialize_user(user, profile) for user, profile in page_rows],
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    @app.get("/api/admin/users/{user_id}")
    async def admin_user_detail(
        user_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        actor_telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "admin_user_details_requested",
            "Админ запросил карточку пользователя",
            actor_telegram_id=actor_telegram_id,
            user_id=user_id,
        )
        user = await session.scalar(
            select(User).options(selectinload(User.study_group)).where(User.id == user_id)
        )
        if user is None:
            log_event(
                logger,
                "WARNING",
                "admin_api_request_failed",
                "Ошибка обработки админского API",
                route="/api/admin/users/{user_id}",
                action="admin_user_details_requested",
                status_code=404,
                reason="user_not_found",
                actor_telegram_id=actor_telegram_id,
                user_id=user_id,
            )
            raise HTTPException(status_code=404, detail="user not found")
        profile = await get_payment_profile_for_admin_reveal(session, user.id)
        return {
            "user": serialize_user(user, profile),
            "payment_profile": (
                {"id": profile.id, "user_id": profile.user_id, "deleted_at": profile.deleted_at} if profile else None
            ),
        }

    @app.get("/api/admin/users/{user_id}/payment-details")
    async def admin_user_payment_details(
        user_id: int,
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> PaymentProfileRevealOut:
        telegram_id = await _require_admin(x_telegram_init_data, settings, session)
        log_event(
            logger,
            "INFO",
            "admin_payment_details_reveal_requested",
            "Админ запросил просмотр платежных данных",
            actor_telegram_id=telegram_id,
            user_id=user_id,
        )
        user = await get_user_by_id(session, user_id)
        if user is None:
            log_event(
                logger,
                "WARNING",
                "admin_api_request_failed",
                "Ошибка обработки админского API",
                route="/api/admin/users/{user_id}/payment-details",
                action="admin_payment_details_reveal_requested",
                status_code=404,
                reason="user_not_found",
                actor_telegram_id=telegram_id,
                user_id=user_id,
            )
            raise HTTPException(status_code=404, detail="user not found")
        profile = await get_payment_profile_for_admin_reveal(session, user.id)
        if profile is None:
            log_event(
                logger,
                "WARNING",
                "admin_api_request_failed",
                "Ошибка обработки админского API",
                route="/api/admin/users/{user_id}/payment-details",
                action="admin_payment_details_reveal_requested",
                status_code=404,
                reason="payment_details_not_found",
                actor_telegram_id=telegram_id,
                user_id=user_id,
            )
            raise HTTPException(status_code=404, detail="payment details not found")
        await log_audit(
            session,
            actor_telegram_id=telegram_id,
            action="view_payment_details",
            entity_type="user",
            entity_id=str(user.id),
        )
        await session.commit()
        log_event(
            logger,
            "INFO",
            "admin_payment_details_reveal_completed",
            "Платёжные данные показаны",
            actor_telegram_id=telegram_id,
            user_id=user_id,
        )
        return serialize_payment_reveal(user, profile)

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
        grouped_recipients: dict[int, list[PayoutRecipient]] = {}
        for recipient in await get_payout_recipients_for_payouts(session, [payout.id for payout in payout_rows]):
            grouped_recipients.setdefault(recipient.payout_id, []).append(recipient)
        payouts = [serialize_payout(payout, grouped_recipients.get(payout.id, [])) for payout in payout_rows]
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
        session: AsyncSession = Depends(get_session),
        x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
    ) -> dict[str, object]:
        await _require_admin(x_telegram_init_data, settings, session)
        payout = await get_payout(session, payout_id)
        if payout is None:
            raise HTTPException(status_code=404, detail="payout not found")
        recipients = await get_payout_recipients(session, payout_id)
        replies = await get_latest_replies_for_recipients(session, [recipient.id for recipient in recipients])
        return {
            "payout": serialize_payout(payout, recipients),
            "recipients": [
                serialize_recipient(recipient, latest_reply=replies.get(recipient.id)) for recipient in recipients
            ],
        }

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

    register_conversation_routes(app, settings, _require_admin)
    register_campaign_routes(app, settings, _require_admin)
    register_attachment_routes(app, settings, _require_admin)
    return app
