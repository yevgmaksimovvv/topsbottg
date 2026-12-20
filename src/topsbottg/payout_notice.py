import hmac

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from topsbottg.models import PaymentProfile

CONFIRM_PROFILE_PREFIX = "verify_profile:"
MAX_TELEGRAM_MESSAGE_LENGTH = 4096


class PayoutNoticeTooLong(ValueError):
    def __init__(self) -> None:
        super().__init__(f"Telegram message exceeds the {MAX_TELEGRAM_MESSAGE_LENGTH}-character limit.")


def profile_confirmation_token(recipient_id: int, profile: PaymentProfile) -> str:
    # The revision is random and remains server-side. The token binds it to this user and recipient.
    message = f"confirm_profile:{profile.user_id}:{recipient_id}".encode()
    return hmac.digest(bytes.fromhex(profile.details_revision), message, "sha256")[:16].hex()


def build_payout_notice(
    text: str, recipient_id: int | None, profile: PaymentProfile | None, *, review_period: str | None = None
) -> tuple[str, InlineKeyboardMarkup | None]:
    confirm_text = "Подтвердить данные"
    if profile is not None:
        details = profile.raw_payment_details or ""
        text += f"\n\nПлатёжные данные:\n{details}"
        if review_period is not None and len(text) > MAX_TELEGRAM_MESSAGE_LENGTH:
            text = details
            confirm_text = f"Подтвердить данные за {review_period}"
    if len(text) > MAX_TELEGRAM_MESSAGE_LENGTH:
        raise PayoutNoticeTooLong()
    # Before queueing, new recipients have no ID for the callback buttons.
    if recipient_id is None:
        return text, None

    edit_button = InlineKeyboardButton(
        text="Изменить данные" if profile is not None else "Заполнить данные",
        callback_data=f"fill_payment:{recipient_id}",
    )
    buttons = [edit_button]
    if profile is not None:
        token = profile_confirmation_token(recipient_id, profile)
        buttons.insert(
            0,
            InlineKeyboardButton(
                text=confirm_text, callback_data=f"{CONFIRM_PROFILE_PREFIX}{recipient_id}:{token}"
            ),
        )
    return text, InlineKeyboardMarkup(inline_keyboard=[buttons])
