"""Повторная проверка пароля перед критическими действиями."""

import asyncio
import html

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from src.bot.helpers import delete_quietly, verify_master_password
from src.bot.keyboards import MENU_BUTTONS, cancel_keyboard, main_menu_keyboard
from src.bot.states import ReAuth
from src.config import get_settings
from src.crypto import decrypt_seed, encrypt_seed, is_v2_blob, make_aad
from src.database.repository import Repository
from src.security.audit import AuditLogger
from src.security.backup import create_encrypted_backup, wallet_to_backup_item
from src.security.session import SessionManager


def _parse_wallet_id(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":")[1])
    except (IndexError, ValueError):
        return None

router = Router()


async def _start_reauth(
    callback: CallbackQuery,
    state: FSMContext,
    action: str,
    wallet_id: int | None = None,
) -> None:
    data = {"reauth_action": action}
    if wallet_id is not None:
        data["wallet_id"] = wallet_id
    await state.update_data(**data)
    await state.set_state(ReAuth.password)
    await callback.message.answer(
        "🔐 Подтвердите мастер-паролем:",
        reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("view:"))
async def reauth_view(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Сейф заблокирован", show_alert=True)
        return
    wallet_id = _parse_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    await _start_reauth(callback, state, "view", wallet_id)


@router.callback_query(F.data.startswith("export:"))
async def reauth_export(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Сейф заблокирован", show_alert=True)
        return
    wallet_id = _parse_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    await _start_reauth(callback, state, "export", wallet_id)


@router.callback_query(F.data.startswith("delete:"))
async def reauth_delete(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Сейф заблокирован", show_alert=True)
        return
    wallet_id = _parse_wallet_id(callback)
    if wallet_id is None:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    await _start_reauth(callback, state, "delete", wallet_id)


@router.callback_query(F.data == "delete_account")
async def reauth_delete_account(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Сейф заблокирован", show_alert=True)
        return
    if session.is_duress_mode(callback.from_user.id):
        await callback.answer("Недоступно в duress-режиме", show_alert=True)
        return
    await _start_reauth(callback, state, "delete_account")


@router.callback_query(F.data == "backup")
async def reauth_backup(callback: CallbackQuery, state: FSMContext, session: SessionManager) -> None:
    if not session.peek_unlocked(callback.from_user.id):
        await callback.answer("Сейф заблокирован", show_alert=True)
        return
    if session.is_duress_mode(callback.from_user.id):
        await callback.answer("Недоступно в duress-режиме", show_alert=True)
        return
    await _start_reauth(callback, state, "backup")


@router.message(ReAuth.password, F.text == "❌ Отмена")
async def cancel_reauth(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu_keyboard())


@router.message(ReAuth.password, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def process_reauth(
    message: Message,
    state: FSMContext,
    repo: Repository,
    session: SessionManager,
    audit: AuditLogger,
) -> None:
    password = message.text or ""
    await delete_quietly(message)
    telegram_id = message.from_user.id

    if not session.peek_unlocked(telegram_id):
        # Сессия истекла, пока ждали ввод: действие не выполняем.
        await state.clear()
        await message.answer("🔒 Сессия истекла. Разблокируйте сейф: /unlock")
        return

    settings = get_settings()
    locked, remaining = await repo.get_login_lock(telegram_id)
    if locked:
        await state.clear()
        await message.answer(
            f"🚫 Слишком много попыток. Через {remaining // 60} мин {remaining % 60} сек."
        )
        return

    user = await repo.get_user(telegram_id)
    if user is None:
        await state.clear()
        return

    if not await verify_master_password(user, password):
        now_locked, dur = await repo.record_login_failure(
            telegram_id, settings.max_password_attempts, settings.lockout_duration,
        )
        await audit.log(telegram_id, "reauth_fail")
        if now_locked:
            await message.answer(f"🚫 Блокировка на {dur // 60} мин.")
        else:
            await message.answer("❌ Неверный пароль.")
        await state.clear()
        return

    await repo.reset_login_attempts(telegram_id)

    data = await state.get_data()
    action = data.get("reauth_action")
    wallet_id = data.get("wallet_id")
    decoy = session.is_duress_mode(telegram_id)
    await state.clear()

    if action == "view" and wallet_id:
        await _do_view(message, repo, audit, telegram_id, wallet_id, password, user.salt, decoy)
    elif action == "export" and wallet_id:
        await _do_export(message, repo, audit, telegram_id, wallet_id, password, user.salt, decoy)
    elif action == "delete" and wallet_id:
        await _do_delete(message, repo, audit, telegram_id, wallet_id, decoy)
    elif action == "delete_account":
        await _do_delete_account(message, repo, session, audit, telegram_id)
    elif action == "backup":
        await _do_backup(message, repo, audit, telegram_id, password, user.salt)


async def _do_view(
    message, repo, audit, telegram_id, wallet_id, password, salt, decoy,
) -> None:
    wallet = await repo.get_wallet(wallet_id, telegram_id, decoy=decoy)
    if wallet is None:
        await message.answer("Кошелёк не найден.")
        return
    aad_seed = make_aad(telegram_id, wallet.entry_type, "seed")
    try:
        seed = await asyncio.to_thread(
            decrypt_seed, wallet.encrypted_seed, password, salt, aad_seed,
        )
    except Exception:
        await message.answer("❌ Ошибка расшифровки.")
        return
    if not is_v2_blob(wallet.encrypted_seed):
        # Миграция legacy-записи в формат v2 (с AAD) при первом открытии.
        try:
            new_seed = await asyncio.to_thread(
                encrypt_seed, seed, password, salt, aad_seed,
            )
            new_note = wallet.encrypted_note
            if wallet.encrypted_note:
                note_plain = await asyncio.to_thread(
                    decrypt_seed, wallet.encrypted_note, password, salt,
                    make_aad(telegram_id, wallet.entry_type, "note"),
                )
                new_note = await asyncio.to_thread(
                    encrypt_seed, note_plain, password, salt,
                    make_aad(telegram_id, wallet.entry_type, "note"),
                )
            await repo.update_wallet_payload(
                wallet.id, telegram_id, new_seed, new_note, decoy=decoy,
            )
        except Exception:
            pass  # Миграция — best effort, показ сида не блокируем.
    await audit.log(telegram_id, "view_seed", wallet.name)
    sent = await message.answer(
        f"👛 <b>{html.escape(wallet.name)}</b>\n\n<code>{html.escape(seed)}</code>\n\n"
        "⚠️ Удалится через 60 сек.",
        parse_mode="HTML",
    )

    async def _del():
        await asyncio.sleep(60)
        try:
            await sent.delete()
        except Exception:
            pass

    asyncio.create_task(_del())


async def _do_export(
    message, repo, audit, telegram_id, wallet_id, password, salt, decoy,
) -> None:
    wallet = await repo.get_wallet(wallet_id, telegram_id, decoy=decoy)
    if wallet is None:
        await message.answer("Кошелёк не найден.")
        return
    item = wallet_to_backup_item(
        wallet.name, wallet.encrypted_seed, wallet.encrypted_note, wallet.entry_type,
    )
    blob = await asyncio.to_thread(create_encrypted_backup, [item], password, salt)
    await audit.log(telegram_id, "export_wallet", wallet.name)
    doc = BufferedInputFile(blob, filename=f"seednox_{wallet.name}.snx")
    await message.answer_document(
        doc,
        caption=f"📤 Экспорт «{wallet.name}». Храните в безопасности.",
    )


async def _do_delete(message, repo, audit, telegram_id, wallet_id, decoy) -> None:
    wallet = await repo.get_wallet(wallet_id, telegram_id, decoy=decoy)
    if wallet and await repo.delete_wallet(wallet_id, telegram_id, decoy=decoy):
        await audit.log(telegram_id, "delete_wallet", wallet.name)
        await message.answer(f"✅ «{wallet.name}» удалён.")
    else:
        await message.answer("❌ Не найден.")


async def _do_delete_account(message, repo, session, audit, telegram_id) -> None:
    await repo.delete_user(telegram_id)
    session.lock(telegram_id)
    await audit.log(telegram_id, "delete_account")
    await message.answer("✅ Аккаунт удалён. /register для новой регистрации.")


async def _do_backup(message, repo, audit, telegram_id, password, salt) -> None:
    wallets = await repo.get_wallets(telegram_id, decoy=False)
    if not wallets:
        await message.answer("Нет кошельков для бэкапа.")
        return
    items = [
        wallet_to_backup_item(w.name, w.encrypted_seed, w.encrypted_note, w.entry_type)
        for w in wallets
    ]
    blob = await asyncio.to_thread(create_encrypted_backup, items, password, salt)
    await audit.log(telegram_id, "backup", f"{len(wallets)} кошельков")
    doc = BufferedInputFile(blob, filename="seednox_backup.snx")
    await message.answer_document(doc, caption=f"💾 Бэкап: {len(wallets)} кошельков.")
