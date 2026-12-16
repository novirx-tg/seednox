import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.helpers import delete_quietly, is_active, log_action, reply_locked, use_decoy
from src.bot.keyboards import (
    MENU_BUTTONS,
    cancel_keyboard,
    main_menu_keyboard,
    wallet_actions_keyboard,
    wallets_list_keyboard,
)
from src.bot.states import AddWallet, EditWallet, SearchWallet
from src.config import get_settings
from src.crypto import encrypt_seed, make_aad
from src.database.models import ENTRY_TYPES
from src.database.repository import Repository
from src.security.audit import AuditLogger
from src.security.session import SessionManager
from src.security.validators import validate_seed_phrase, validate_wallet_name


def _cb_wallet_id(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":")[1])
    except (IndexError, ValueError):
        return None

router = Router()
logger = logging.getLogger(__name__)


async def start_search(message: Message, state: FSMContext, session: SessionManager) -> None:
    if not is_active(session, message.from_user.id):
        await reply_locked(message)
        return
    await state.set_state(SearchWallet.query)
    await message.answer("🔍 Введите часть названия:", reply_markup=cancel_keyboard())


@router.message(SearchWallet.query, F.text == "❌ Отмена")
async def cancel_search(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu_keyboard())


@router.message(SearchWallet.query)
async def process_search(
    message: Message, state: FSMContext, repo: Repository, session: SessionManager,
) -> None:
    query = (message.text or "").strip()
    await delete_quietly(message)
    await state.clear()
    if not session.peek_unlocked(message.from_user.id):
        await reply_locked(message)
        return
    decoy = use_decoy(session, message.from_user.id)
    wallets = await repo.get_wallets(message.from_user.id, decoy=decoy, search=query)
    if not wallets:
        await message.answer(f"Ничего не найдено по «{query}».")
        return
    await message.answer(
        f"🔍 Найдено {len(wallets)}:",
        reply_markup=wallets_list_keyboard(wallets),
    )


@router.callback_query(F.data == "back_to_list")
async def back_to_list(callback: CallbackQuery, repo: Repository, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Заблокирован", show_alert=True)
        return
    decoy = use_decoy(session, callback.from_user.id)
    wallets = await repo.get_wallets(callback.from_user.id, decoy=decoy)
    await callback.message.edit_text(
        f"📋 <b>Кошельки</b> ({len(wallets)}):",
        reply_markup=wallets_list_keyboard(wallets),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("wallet:"))
async def show_wallet(callback: CallbackQuery, repo: Repository, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Заблокирован", show_alert=True)
        return
    decoy = use_decoy(session, callback.from_user.id)
    wallet_id = _cb_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    wallet = await repo.get_wallet(wallet_id, callback.from_user.id, decoy=decoy)
    if wallet is None:
        await callback.answer("Не найден", show_alert=True)
        return
    note_hint = " 📝" if wallet.encrypted_note else ""
    await callback.message.edit_text(
        f"👛 <b>{html.escape(wallet.name)}</b>{note_hint}\n"
        f"📅 {wallet.created_at.strftime('%d.%m.%Y')}",
        reply_markup=wallet_actions_keyboard(wallet.id),
        parse_mode="HTML",
    )
    await callback.answer()


async def start_add_wallet(
    message: Message, state: FSMContext, session: SessionManager, repo: Repository,
) -> None:
    if not is_active(session, message.from_user.id):
        await reply_locked(message)
        return
    settings = get_settings()
    decoy = use_decoy(session, message.from_user.id)
    count = await repo.count_wallets(message.from_user.id, decoy=decoy)
    if count >= settings.max_wallets_per_user:
        await message.answer(f"Лимит: {settings.max_wallets_per_user} записей.")
        return
    await state.update_data(decoy=decoy)
    await state.set_state(AddWallet.entry_type)

    # Клавиатура выбора типа
    buttons = [
        [InlineKeyboardButton(text=label, callback_data=f"etype:{key}")]
        for key, label in ENTRY_TYPES.items()
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    await message.answer("📂 Выберите тип записи:", reply_markup=kb)


@router.callback_query(AddWallet.entry_type, F.data.startswith("etype:"))
async def process_entry_type(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Заблокирован", show_alert=True)
        await state.clear()
        return
    etype = callback.data.split(":")[1]
    if etype not in ENTRY_TYPES:
        await callback.answer("Неверный тип", show_alert=True)
        return
    await state.update_data(entry_type=etype)
    await state.set_state(AddWallet.name)
    label = ENTRY_TYPES[etype]
    await callback.message.answer(f"📝 Название для {label}:", reply_markup=cancel_keyboard())
    await callback.answer()


@router.message(AddWallet.name, F.text == "❌ Отмена")
@router.message(AddWallet.note, F.text == "❌ Отмена")
@router.message(AddWallet.seed, F.text == "❌ Отмена")
async def cancel_add(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu_keyboard())


@router.message(AddWallet.name, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_name(message: Message, state: FSMContext) -> None:
    result = validate_wallet_name(message.text or "")
    if not result.valid:
        await message.answer(f"❌ {result.error}")
        return
    await state.update_data(wallet_name=message.text.strip())
    await state.set_state(AddWallet.note)
    await message.answer(
        "📝 Заметка / описание (или «-» чтобы пропустить):",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddWallet.note, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_note(message: Message, state: FSMContext) -> None:
    await delete_quietly(message)
    note = message.text or ""
    if note.strip() == "-":
        note = ""
    await state.update_data(wallet_note=note.strip())
    data = await state.get_data()
    etype = data.get("entry_type", "seed")
    label = ENTRY_TYPES.get(etype, "данные")
    prompts = {
        "seed": "🌱 Введите сид-фразу (слова через пробел):",
        "password": "🔑 Введите пароль:",
        "private_key": "🗝 Введите приватный ключ:",
        "note": "📝 Введите текст заметки:",
        "other": "📦 Введите данные для сохранения:",
    }
    await state.set_state(AddWallet.seed)
    await message.answer(prompts.get(etype, f"Введите {label}:"), reply_markup=cancel_keyboard())


@router.message(AddWallet.seed, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_seed(
    message: Message, state: FSMContext, repo: Repository, session: SessionManager, audit: AuditLogger,
) -> None:
    secret = message.text or ""
    await delete_quietly(message)

    # Базовая валидация: не пустое
    if not secret.strip():
        await message.answer("❌ Значение не может быть пустым.")
        return

    data = await state.get_data()
    etype = data.get("entry_type", "seed")
    # Для сид-фразы — нормализуем нижний регистр и проверяем по BIP-39
    # (словарь + контрольная сумма), иначе мусор сохранится как «сид».
    if etype == "seed":
        secret = secret.strip().lower()
        result = validate_seed_phrase(secret)
        if not result.valid:
            await message.answer(f"❌ {result.error}\nВведите сид-фразу ещё раз:")
            return
    else:
        secret = secret.strip()

    telegram_id = message.from_user.id
    password = session.get_password(telegram_id)
    if password is None:
        await reply_locked(message)
        await state.clear()
        return

    user = await repo.get_user(telegram_id)
    if user is None:
        await state.clear()
        return

    decoy = data.get("decoy", False)
    note_text = data.get("wallet_note", "")

    def _encrypt_both() -> tuple[bytes, bytes | None]:
        enc_note = (
            encrypt_seed(
                note_text, password, user.salt,
                aad=make_aad(telegram_id, etype, "note"),
            )
            if note_text else None
        )
        enc_seed = encrypt_seed(
            secret, password, user.salt,
            aad=make_aad(telegram_id, etype, "seed"),
        )
        return enc_seed, enc_note

    try:
        enc_seed, enc_note = await asyncio.to_thread(_encrypt_both)
        await repo.add_wallet(
            telegram_id, data["wallet_name"], enc_seed, enc_note, etype, decoy=decoy,
        )
    except Exception:
        logger.exception("encrypt error")
        await message.answer("❌ Ошибка сохранения.")
        await state.clear()
        return

    label = ENTRY_TYPES.get(etype, "запись")
    await log_action(audit, telegram_id, "add_wallet", data["wallet_name"])
    await state.clear()
    await message.answer(
        f"✅ {label} «{data['wallet_name']}» сохранена!",
        reply_markup=main_menu_keyboard(),
    )


# --- Rename / Note edit ---

@router.callback_query(F.data.startswith("rename:"))
async def start_rename(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Заблокирован", show_alert=True)
        return
    wallet_id = _cb_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    await state.update_data(edit_wallet_id=wallet_id, decoy=use_decoy(session, callback.from_user.id))
    await state.set_state(EditWallet.new_name)
    await callback.message.answer("✏️ Новое название:", reply_markup=cancel_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("note:"))
async def start_note_edit(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Заблокирован", show_alert=True)
        return
    wallet_id = _cb_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    await state.update_data(edit_wallet_id=wallet_id, decoy=use_decoy(session, callback.from_user.id))
    await state.set_state(EditWallet.new_note)
    await callback.message.answer(
        "📝 Новая заметка (или «-» чтобы удалить):",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.message(EditWallet.new_name, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_rename(
    message: Message, state: FSMContext, repo: Repository, session: SessionManager, audit: AuditLogger,
) -> None:
    result = validate_wallet_name(message.text or "")
    if not result.valid:
        await message.answer(f"❌ {result.error}")
        return
    data = await state.get_data()
    if not session.peek_unlocked(message.from_user.id) or "edit_wallet_id" not in data:
        await state.clear()
        await reply_locked(message)
        return
    ok = await repo.rename_wallet(
        data["edit_wallet_id"], message.from_user.id, message.text.strip(),
        decoy=data.get("decoy", False),
    )
    await state.clear()
    if ok:
        await audit.log(message.from_user.id, "rename_wallet", message.text.strip())
        await message.answer("✅ Переименовано.", reply_markup=main_menu_keyboard())
    else:
        await message.answer("❌ Ошибка.")


@router.message(EditWallet.new_note, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_note_edit(
    message: Message, state: FSMContext, repo: Repository, session: SessionManager, audit: AuditLogger,
) -> None:
    await delete_quietly(message)
    note = message.text or ""
    telegram_id = message.from_user.id
    password = session.get_password(telegram_id)
    user = await repo.get_user(telegram_id)
    if password is None or user is None:
        await state.clear()
        await reply_locked(message)
        return

    data = await state.get_data()
    if "edit_wallet_id" not in data:
        await state.clear()
        await message.answer("❌ Шаг устарел. Откройте кошелёк заново.")
        return
    wallet = await repo.get_wallet(
        data["edit_wallet_id"], telegram_id, decoy=data.get("decoy", False),
    )
    if wallet is None:
        await state.clear()
        await message.answer("❌ Кошелёк не найден.")
        return
    enc_note = None
    if note.strip() != "-":
        enc_note = await asyncio.to_thread(
            encrypt_seed, note.strip(), password, user.salt,
            make_aad(telegram_id, wallet.entry_type, "note"),
        )

    ok = await repo.update_wallet_note(
        data["edit_wallet_id"], telegram_id, enc_note, decoy=data.get("decoy", False),
    )
    await state.clear()
    if ok:
        await audit.log(telegram_id, "update_note")
        await message.answer("✅ Заметка обновлена.", reply_markup=main_menu_keyboard())
    else:
        await message.answer("❌ Не удалось обновить заметку.")
