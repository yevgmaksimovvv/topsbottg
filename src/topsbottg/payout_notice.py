from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from topsbottg.models import PaymentProfile
from topsbottg.services import profile_confirmation_token

CONFIRM_PROFILE_PREFIX = "verify_profile:"
MAX_TELEGRAM_MESSAGE_LENGTH = 4096


def build_payout_notice(
    text: str, recipient_id: int, profile: PaymentProfile | None, *, review_period: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    edit_button = InlineKeyboardButton(
        text="Изменить данные" if profile is not None else "Заполнить данные",
        callback_data=f"fill_payment:{recipient_id}",
    )
    buttons = [edit_button]
    if profile is not None:
        details = profile.raw_payment_details or ""
        text += f"\n\nПлатёжные данные:\n{details}"
        confirm_text = "Подтвердить данные"
        if review_period is not None and len(text) > MAX_TELEGRAM_MESSAGE_LENGTH:
            text = details
            confirm_text = f"Подтвердить данные за {review_period}"
        token = profile_confirmation_token(recipient_id, profile)
        buttons.insert(
            0,
            InlineKeyboardButton(
                text=confirm_text, callback_data=f"{CONFIRM_PROFILE_PREFIX}{recipient_id}:{token}"
            ),
        )
    if len(text) > MAX_TELEGRAM_MESSAGE_LENGTH:
        raise ValueError(f"Telegram message exceeds the {MAX_TELEGRAM_MESSAGE_LENGTH}-character limit.")
    return text, InlineKeyboardMarkup(inline_keyboard=[buttons])
