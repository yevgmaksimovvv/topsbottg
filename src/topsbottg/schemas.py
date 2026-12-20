from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from topsbottg.constants import MAX_PAYOUT_MESSAGE_LENGTH
from topsbottg.models import PayoutDeliveryFailure, PayoutStatus


class AdminInvitationCreateIn(BaseModel):
    target_telegram_id: int = Field(gt=0, strict=True)
    model_config = ConfigDict(extra="forbid")


class StudyGroupOut(BaseModel):
    id: int
    code: str


class UserOut(BaseModel):
    id: int
    telegram_user_id: int
    telegram_id: int
    full_name: str
    study_group: StudyGroupOut | None = None
    has_payment_profile: bool
    payment_profile_id: int | None = None


class UserPageOut(BaseModel):
    items: list[UserOut]
    limit: int
    offset: int
    has_more: bool


class PaymentProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_payment_details: str


class PaymentProfileOut(BaseModel):
    id: int
    user_id: int
    raw_payment_details: str | None = None
    deleted_at: datetime | None = None


class PaymentProfileRevealOut(BaseModel):
    user_id: int
    telegram_user_id: int
    full_name: str
    raw_payment_details: str


class PayoutCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_idempotency: bool = Field(default=False, strict=True)

    period_start_day: int
    period_start_month: int
    period_end_day: int
    period_end_month: int
    message_before_period: str | None = Field(default=None, max_length=MAX_PAYOUT_MESSAGE_LENGTH)
    message_after_period: str | None = Field(default=None, max_length=MAX_PAYOUT_MESSAGE_LENGTH)


class PayoutUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start_day: int | None = None
    period_start_month: int | None = None
    period_end_day: int | None = None
    period_end_month: int | None = None
    message_before_period: str | None = Field(default=None, max_length=MAX_PAYOUT_MESSAGE_LENGTH)
    message_after_period: str | None = Field(default=None, max_length=MAX_PAYOUT_MESSAGE_LENGTH)


class AddRecipientsIn(BaseModel):
    user_ids: list[int]


PayoutUserId = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]


class PayoutSendPreviewIn(BaseModel):
    user_ids: list[PayoutUserId]


class PayoutSendSelectedIn(PayoutSendPreviewIn):
    confirmed_user_ids: list[PayoutUserId] | None = None


class PayoutSendReceiptOut(BaseModel):
    payout_id: int
    status: Literal["queued"] = "queued"
    recipient_count: int


class PayoutSendPreviewRecipientOut(BaseModel):
    user_id: int
    full_name: str | None
    saved: bool
    registered: bool


class PayoutSendPreviewOut(BaseModel):
    recipient_count: int
    recipients: list[PayoutSendPreviewRecipientOut]


class SendAdditionalPayoutIn(BaseModel):
    user_ids: list[int] = Field(min_length=1)

    @field_validator("user_ids", mode="before")
    @classmethod
    def _ids_must_be_positive(cls, values: object) -> object:
        if not isinstance(values, list) or any(type(item) is not int or not 1 <= item <= 2**31 - 1 for item in values):
            raise ValueError("IDs must be positive internal user IDs")
        return values


class DocumentDownloadTicketOut(BaseModel):
    ticket: str
    expires_in: int


class AdminEventsTokenOut(BaseModel):
    expires_in: int


class RetryRecipientIn(BaseModel):
    expected_retry_count: int = Field(ge=0, strict=True)


class MarkPaidIn(BaseModel):
    expected_snapshot_version: int = Field(ge=1, strict=True)
    paid_at: datetime | None = None
    paid_note: str | None = Field(default=None, max_length=500)


class ReplyOut(BaseModel):
    id: int
    raw_text: str
    parsed: dict | None = None
    created_at: datetime


class RecipientOut(BaseModel):
    id: int
    user_id: int
    full_name: str
    telegram_user_id: int
    telegram_id: int
    status: str
    sent_at: datetime | None = None
    failed_at: datetime | None = None
    failure_reason: str | None = None
    failure_code: PayoutDeliveryFailure | None = None
    delivery_retry_count: int = 0
    retry_not_before: datetime | None = None
    replied_at: datetime | None = None
    paid_at: datetime | None = None
    paid_by_admin_id: int | None = None
    paid_note: str | None = None
    payment_profile_snapshot: dict | None = None
    payment_snapshot_version: int = 0
    payment_snapshot_updated_at: datetime | None = None
    reply: ReplyOut | None = None


class PayoutLifecycleConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PayoutStatus
    period_label: str = Field(min_length=1, max_length=32)
    unfinished_recipient_count: int = Field(ge=0, strict=True)


class PayoutOut(BaseModel):
    id: int
    period_start_day: int
    period_start_month: int
    period_end_day: int
    period_end_month: int
    period_label: str
    message_template: str
    message_before_period: str | None = None
    message_after_period: str | None = None
    status: str
    archived_at: datetime | None = None
    workflow_state: Literal[
        "draft", "sending", "no_recipients", "delivery_errors", "no_active_recipients",
        "paid", "ready_for_payment", "awaiting_confirmation", "closed", "cancelled",
    ]
    paid_recipient_count: int = 0
    recipient_count: int = 0
    active_recipient_count: int = 0
    ready_for_payment_count: int = 0
    awaiting_confirmation_count: int = 0
    delivery_error_count: int = 0
    cancelled_recipient_count: int = 0
    created_by_telegram_id: int
    created_at: datetime
    updated_at: datetime


class CampaignRecipientsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["manual", "all_registered"] = "manual"
    user_ids: list[int] = Field(default_factory=list, max_length=5000)
    study_group_ids: list[int] = Field(default_factory=list, max_length=5000)

    @field_validator("user_ids", "study_group_ids", mode="before")
    @classmethod
    def _ids_must_be_positive(cls, values: object) -> object:
        if not isinstance(values, list) or any(
            type(item) is not int or item <= 0 for item in values
        ):
            raise ValueError("IDs must be positive integers")
        return values

    @model_validator(mode="after")
    def _all_registered_has_no_explicit_ids(self):
        if self.scope == "all_registered" and (self.user_ids or self.study_group_ids):
            raise ValueError("all_registered cannot be combined with explicit IDs")
        return self


class CampaignCreateIn(CampaignRecipientsIn):
    text: str = Field(min_length=1, max_length=4096)
    recipient_set_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", strict=True)

    @field_validator("recipient_set_sha256", mode="before")
    @classmethod
    def _recipient_digest(cls, value: object) -> object:
        if value is None:
            raise ValueError("recipient_set_sha256 must be a SHA-256 hex string")
        return value

    @field_validator("text")
    @classmethod
    def _campaign_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("campaign text must not be blank")
        return value


class CampaignPreviewRecipientOut(BaseModel):
    user_id: int
    full_name: str
    study_group_name: str | None


class CampaignPreviewOut(BaseModel):
    recipient_set_sha256: str
    recipient_count: int
    recipients: list[CampaignPreviewRecipientOut]


class CampaignOut(BaseModel):
    id: int
    recipient_count: int
    status: str
    created_at: datetime
    admin_telegram_id: int
    queued_count: int
    sending_count: int
    sent_count: int
    failed_count: int
    delivery_outcome_uncertain_count: int
    text: str | None = None


class CampaignRecipientOut(BaseModel):
    user_id: int
    full_name: str
    study_group_name: str | None
    conversation_id: int
    message_id: int
    status: str
    error_code: str | None
    retry_count: int
    delivery_outcome_uncertain: bool


class CampaignRetryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retry_failed_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)


class CampaignDetailOut(CampaignOut):
    retry_failed_sha256: str
    recipients: list[CampaignRecipientOut]


class CampaignPageOut(BaseModel):
    items: list[CampaignOut]
    next_cursor: str | None


class ConversationCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(gt=0, strict=True)


class ConversationOpenOut(BaseModel):
    conversation_id: int


class ConversationUserOut(BaseModel):
    id: int
    telegram_id: int
    full_name: str
    study_group_id: int | None
    study_group_name: str | None


class ChatMessageOut(BaseModel):
    id: int
    conversation_id: int
    direction: Literal["incoming", "outgoing"]
    kind: str
    text: str | None
    caption: str | None = None
    created_at: datetime
    author_admin_telegram_id: int | None = None
    telegram_message_id: int | None = None
    reply_to_telegram_message_id: int | None = None
    reply_to_message_id: int | None = None
    own_request_key: str | None = None
    delivery_status: Literal["queued", "sending", "sent", "failed"] | None = None
    delivery_error_code: str | None = None
    delivery_outcome_uncertain: bool = False
    attachment: dict | None = None


class ChatMessageCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4096)
    reply_to_message_id: int | None = Field(default=None, gt=0, strict=True)

    @field_validator("text")
    @classmethod
    def _nonempty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message text must not be blank")
        return value


class ChatMessageAcceptedOut(BaseModel):
    message: ChatMessageOut


class ConversationItemOut(BaseModel):
    id: int
    user: ConversationUserOut
    last_message: ChatMessageOut | None
    unread_count: int
    last_message_at: datetime | None


class ConversationPageOut(BaseModel):
    items: list[ConversationItemOut]
    next_cursor: str | None


class ChatMessagePageOut(BaseModel):
    items: list[ChatMessageOut]
    next_cursor: str | None
    last_read_message_id: int | None
    first_unread_message_id: int | None


class ConversationSummaryOut(BaseModel):
    unread_count: int


class ConversationReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    last_read_message_id: int = Field(gt=0, strict=True)


class ConversationReadOut(BaseModel):
    last_read_message_id: int
    unread_count: int
