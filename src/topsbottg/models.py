from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

json_type = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class AdminEventsCredential(Base):
    __tablename__ = "admin_events_credentials"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class DocumentDownloadTicket(Base):
    __tablename__ = "document_download_tickets"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True, nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class RecipientStatus(StrEnum):
    pending = "pending"
    sending = "sending"
    sent = "sent"
    failed = "failed"
    payment_required = "payment_required"
    payment_received = "payment_received"
    paid = "paid"
    cancelled = "cancelled"


class PayoutDeliveryFailure(StrEnum):
    local_error = "local_error"
    rejected = "rejected"
    rate_limited = "rate_limited"
    outcome_unknown = "outcome_unknown"

    @property
    def message(self) -> str:
        return {
            self.local_error: "Не удалось подготовить сообщение к отправке.",
            self.rejected: "Telegram отклонил сообщение.",
            self.rate_limited: "Telegram временно ограничил отправку.",
            self.outcome_unknown: "Исход отправки неизвестен. Проверьте Telegram.",
        }[self]


class PayoutStatus(StrEnum):
    draft = "draft"
    sending = "sending"
    sent = "sent"
    partially_failed = "partially_failed"
    completed = "completed"
    cancelled = "cancelled"


class StudyGroup(Base, TimestampMixin):
    __tablename__ = "study_groups"
    __table_args__ = (UniqueConstraint("normalized_code", name="uq_study_groups_normalized_code"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    display_code: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_code: Mapped[str] = mapped_column(String(32), nullable=False)

    users: Mapped[list[User]] = relationship(back_populates="study_group")


class AdminGrant(Base, TimestampMixin):
    __tablename__ = "admin_grants"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    granted_by_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AdminInvitation(Base, TimestampMixin):
    __tablename__ = "admin_invitations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    target_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by_owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", server_default="queued")
    last_delivery_error: Mapped[str | None] = mapped_column(String(80), nullable=True)


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    study_group_id: Mapped[int | None] = mapped_column(
        ForeignKey("study_groups.id", ondelete="SET NULL"), nullable=True
    )
    registration_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    study_group: Mapped[StudyGroup | None] = relationship(back_populates="users")
    payment_profile: Mapped[PaymentProfile | None] = relationship(back_populates="user")
    payout_recipients: Mapped[list[PayoutRecipient]] = relationship(back_populates="user")
    conversation: Mapped[Conversation | None] = relationship(back_populates="user")



class Conversation(Base, TimestampMixin):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="conversation")
    messages: Mapped[list[ChatMessage]] = relationship(back_populates="conversation")
    reads: Mapped[list[ConversationRead]] = relationship(back_populates="conversation")



class ConversationListSnapshot(Base):
    __tablename__ = "conversation_list_snapshots"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    search_query: Mapped[str] = mapped_column(Text, nullable=False)
    study_group_id: Mapped[int | None] = mapped_column(nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ConversationListSnapshotItem(Base):
    __tablename__ = "conversation_list_snapshot_items"

    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("conversation_list_snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(nullable=False)
    last_message_id: Mapped[int | None] = mapped_column(nullable=True)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint("direction IN ('incoming', 'outgoing')", name="ck_chat_messages_direction"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="text", server_default="text")
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply_to_telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    author_admin_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="telegram", server_default="telegram")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    conversation: Mapped[Conversation] = relationship(back_populates="messages")
    attachment: Mapped[ChatAttachment | None] = relationship(
        back_populates="message", uselist=False, lazy="selectin", cascade="all, delete-orphan"
    )
    outbox: Mapped[ChatMessageOutbox | None] = relationship(
        back_populates="message", foreign_keys="ChatMessageOutbox.message_id",
        uselist=False, lazy="selectin",
    )


class ChatMessageOutbox(Base, TimestampMixin):
    __tablename__ = "chat_message_outbox"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "admin_telegram_id", "idempotency_key",
            name="uq_chat_outbox_idempotency",
        ),
        CheckConstraint(
            "status IN ('queued', 'sending', 'sent', 'failed')",
            name="ck_chat_outbox_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_chat_outbox_attempts"),
        Index("ix_chat_outbox_claim", "status", "retry_at", "claimed_until"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reply_to_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    outcome_uncertain: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(48), nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    message: Mapped[ChatMessage] = relationship(
        back_populates="outbox", foreign_keys=[message_id]
    )


class MessageCampaign(Base, TimestampMixin):
    __tablename__ = "message_campaigns"
    __table_args__ = (
        UniqueConstraint("admin_telegram_id", "idempotency_key", name="uq_message_campaign_actor_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    user_ids: Mapped[list[int]] = mapped_column(json_type, nullable=False)
    study_group_ids: Mapped[list[int]] = mapped_column(json_type, nullable=False)
    recipient_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    recipients: Mapped[list[CampaignRecipient]] = relationship(
        back_populates="campaign", lazy="raise",
    )


class CampaignRecipient(Base, TimestampMixin):
    __tablename__ = "campaign_recipients"
    __table_args__ = (
        UniqueConstraint("campaign_id", "user_id", name="uq_campaign_recipients_user"),
        CheckConstraint(
            "status IN ('queued', 'sending', 'sent', 'failed')",
            name="ck_campaign_recipients_status",
        ),
        Index("ix_campaign_recipients_campaign_status", "campaign_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("message_campaigns.id", ondelete="CASCADE"), nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    study_group_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,
    )
    message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), unique=True, nullable=False,
    )
    outbox_id: Mapped[int] = mapped_column(
        ForeignKey("chat_message_outbox.id", ondelete="CASCADE"), unique=True, nullable=False,
    )
    status: Mapped[str] = mapped_column(String(8), nullable=False, server_default="queued")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)

    campaign: Mapped[MessageCampaign] = relationship(back_populates="recipients")


class ChatAttachment(Base):
    __tablename__ = "chat_attachments"
    __table_args__ = (Index("ix_chat_attachments_staging_key", "staging_key"),)

    chat_message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True
    )
    telegram_file_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_file_unique_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    staging_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    width: Mapped[int | None] = mapped_column(nullable=True)
    height: Mapped[int | None] = mapped_column(nullable=True)
    duration: Mapped[int | None] = mapped_column(nullable=True)
    available: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)

    message: Mapped[ChatMessage] = relationship(back_populates="attachment")


class ConversationRead(Base):
    __tablename__ = "conversation_reads"
    __table_args__ = (
        UniqueConstraint("conversation_id", "admin_telegram_id", name="uq_conversation_reads_admin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    admin_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_read_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )

    conversation: Mapped[Conversation] = relationship(back_populates="reads")


class BotFSMState(Base):
    __tablename__ = "bot_fsm_states"

    storage_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    data: Mapped[dict] = mapped_column(json_type, nullable=False, default=dict)
    inbox_trusted_after_start: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    payment_message_floor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    last_payment_update_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_payment_update_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BotPaymentCallback(Base):
    __tablename__ = "bot_payment_callbacks"

    storage_key: Mapped[str] = mapped_column(
        ForeignKey("bot_fsm_states.storage_key", ondelete="CASCADE"), primary_key=True
    )
    callback_query_id: Mapped[str] = mapped_column(Text, primary_key=True)


class BotSensitiveMessage(Base):
    __tablename__ = "bot_sensitive_messages"

    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class PaymentProfile(Base, TimestampMixin):
    __tablename__ = "payment_profiles"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    raw_payment_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    details_revision: Mapped[str] = mapped_column(String(32), default=lambda: uuid4().hex)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="payment_profile")


class Payout(Base, TimestampMixin):
    __tablename__ = "payouts"
    __table_args__ = (
        CheckConstraint(
            "archived_at IS NULL OR (deleted_at IS NULL AND status IN ('completed', 'cancelled'))",
            name="ck_payouts_archive_final_visible",
        ),
        CheckConstraint("period_start_day BETWEEN 1 AND 31", name="ck_payouts_period_start_day"),
        CheckConstraint("period_start_month BETWEEN 1 AND 12", name="ck_payouts_period_start_month"),
        CheckConstraint("period_end_day BETWEEN 1 AND 31", name="ck_payouts_period_end_day"),
        CheckConstraint("period_end_month BETWEEN 1 AND 12", name="ck_payouts_period_end_month"),
        UniqueConstraint("created_by_telegram_id", "create_idempotency_key", name="uq_payouts_creator_create_key"),
        CheckConstraint(
            "(create_idempotency_key IS NULL) = (create_payload_digest IS NULL)",
            name="ck_payouts_create_idempotency_pair",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    period_start_day: Mapped[int] = mapped_column(nullable=False)
    period_start_month: Mapped[int] = mapped_column(nullable=False)
    period_end_day: Mapped[int] = mapped_column(nullable=False)
    period_end_month: Mapped[int] = mapped_column(nullable=False)
    message_template: Mapped[str] = mapped_column(Text, nullable=False)
    message_before_period: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_after_period: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=PayoutStatus.draft.value)
    created_by_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    create_idempotency_key: Mapped[str | None] = mapped_column(String(128))
    create_payload_digest: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    recipients: Mapped[list[PayoutRecipient]] = relationship(back_populates="payout")


class PayoutSendReceipt(Base):
    __tablename__ = "payout_send_receipts"
    __table_args__ = (
        CheckConstraint("recipient_count > 0", name="ck_payout_send_receipts_count"),
    )

    payout_id: Mapped[int] = mapped_column(ForeignKey("payouts.id", ondelete="CASCADE"), primary_key=True)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    key_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    recipient_count: Mapped[int] = mapped_column(nullable=False)


class PayoutRecipient(Base, TimestampMixin):
    __tablename__ = "payout_recipients"
    __table_args__ = (UniqueConstraint("payout_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    payout_id: Mapped[int] = mapped_column(ForeignKey("payouts.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=RecipientStatus.pending.value)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_retry_count: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    failure_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_by_admin_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    paid_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_profile_snapshot: Mapped[dict | None] = mapped_column(json_type, nullable=True)
    payment_snapshot_version: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    payment_snapshot_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    payout: Mapped[Payout] = relationship(back_populates="recipients")
    user: Mapped[User] = relationship(back_populates="payout_recipients")
    payment_replies: Mapped[list[PaymentReply]] = relationship(back_populates="recipient")

    @property
    def delivery_failure(self) -> PayoutDeliveryFailure | None:
        if self.status != RecipientStatus.failed.value:
            return None
        try:
            failure = PayoutDeliveryFailure(self.failure_code)
        except ValueError:
            return PayoutDeliveryFailure.outcome_unknown
        if failure is PayoutDeliveryFailure.rate_limited and self.retry_not_before is None:
            return PayoutDeliveryFailure.outcome_unknown
        return failure

    @property
    def delivery_retry_not_before(self) -> datetime | None:
        if self.retry_not_before is None:
            return None
        # SQLite test databases return naive values for timezone-aware columns.
        return self.retry_not_before.astimezone(UTC) if self.retry_not_before.tzinfo else (
            self.retry_not_before.replace(tzinfo=UTC)
        )


class PaymentReply(Base, TimestampMixin):
    __tablename__ = "payment_replies"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    payout_recipient_id: Mapped[int] = mapped_column(
        ForeignKey("payout_recipients.id", ondelete="CASCADE"), nullable=False
    )
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    parsed: Mapped[dict | None] = mapped_column(json_type, nullable=True)

    recipient: Mapped[PayoutRecipient] = relationship(back_populates="payment_replies")


class PayoutReadyNotification(Base, TimestampMixin):
    __tablename__ = "payout_ready_notifications"
    __table_args__ = (
        UniqueConstraint("payout_id", name="uq_payout_ready_payout"),
        # A stale worker claim must not target a replacement notification.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    payout_id: Mapped[int] = mapped_column(ForeignKey("payouts.id", ondelete="CASCADE"), nullable=False)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    discarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(Base, TimestampMixin):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict | None] = mapped_column("metadata", json_type, nullable=True)


Index("ix_users_full_name_lower", func.lower(User.full_name))
Index(
    "uq_admin_invitations_one_pending",
    AdminInvitation.target_telegram_id,
    unique=True,
    postgresql_where=AdminInvitation.status == "pending",
    sqlite_where=AdminInvitation.status == "pending",
)
Index("ix_users_study_group_id", User.study_group_id)
Index("ix_payout_recipients_payout_status", PayoutRecipient.payout_id, PayoutRecipient.status)
Index("ix_payout_recipients_user_status", PayoutRecipient.user_id, PayoutRecipient.status)
Index("ix_payouts_deleted_id", Payout.deleted_at, Payout.id)
Index("ix_payout_ready_pending", PayoutReadyNotification.delivered_at, PayoutReadyNotification.next_attempt_at)
Index("ix_payment_replies_recipient", PaymentReply.payout_recipient_id, PaymentReply.id)
Index("ix_audit_log_created_at", AuditLog.created_at)

Index("ix_conversations_last_message_at_id", Conversation.last_message_at.desc(), Conversation.id.desc())
Index("ix_conversation_list_snapshots_expires_at", ConversationListSnapshot.expires_at)
Index("ix_chat_messages_conversation_id_id", ChatMessage.conversation_id, ChatMessage.id)
Index(
    "uq_chat_messages_telegram_direction",
    ChatMessage.direction,
    ChatMessage.telegram_chat_id,
    ChatMessage.telegram_message_id,
    unique=True,
    postgresql_where=(
        ChatMessage.telegram_chat_id.is_not(None) & ChatMessage.telegram_message_id.is_not(None)
    ),
    sqlite_where=(
        ChatMessage.telegram_chat_id.is_not(None) & ChatMessage.telegram_message_id.is_not(None)
    ),
)
