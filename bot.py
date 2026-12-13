import asyncio
import contextlib
import logging
from pathlib import Path
import time
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    CLEANUP_INTERVAL_SECONDS,
    COMPRESSION_LEVELS,
    MAX_DOWNLOAD_BYTES,
    MAX_UPLOAD_BYTES,
    OUTPUT_DIR,
    SESSION_TTL_SECONDS,
    SUPPORTED_IMAGE_FORMATS,
    UPLOAD_DIR,
    ensure_directories,
    get_bot_token,
    setup_logging,
)
from services import (
    ProcessingError,
    compress_image,
    convert_image,
    images_to_pdf,
    merge_pdfs,
)

logger = logging.getLogger(__name__)

_user_locks: dict[int, asyncio.Lock] = {}
_album_tasks: dict[int, asyncio.Task] = {}
_cleanup_task: asyncio.Task | None = None

MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}


def _get_user_lock(user_id: int) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _main_menu_markup() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("🖼 Image Conversion", callback_data="convert")],
        [InlineKeyboardButton("🗜 Image Compressor", callback_data="compress")],
        [InlineKeyboardButton("📄 Image to PDF", callback_data="pdf")],
        [InlineKeyboardButton("🧩 Merge PDFs", callback_data="merge_pdf_menu")],
    ]
    return InlineKeyboardMarkup(keyboard)


def _cancel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]])


def _pdf_actions_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Generate PDF", callback_data="generate_pdf")],
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel")],
    ])


def _merge_actions_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧩 Merge PDFs", callback_data="execute_merge")],
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel")],
    ])


def _clear_user_session(user_id: int, user_data: dict) -> None:
    """Cancel pending debounce tasks, delete any staged upload files, and reset session."""
    task = _album_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()

    for item in user_data.get("images", []):
        path = item[1] if isinstance(item, tuple) else item
        Path(path).unlink(missing_ok=True)

    for path in user_data.get("pdfs", []):
        Path(path).unlink(missing_ok=True)

    user_data.clear()


async def _clear_previous_buttons(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_data: dict,
) -> None:
    """Remove inline buttons from the previous status prompt so only the latest stays active."""
    prev_msg_id = user_data.get("status_message_id")
    if not prev_msg_id:
        return
    with contextlib.suppress(TelegramError):
        await context.bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=prev_msg_id,
            reply_markup=None,
        )


def _new_upload_path(user_id: int, ext: str) -> Path:
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    return UPLOAD_DIR / f"{user_id}_{uuid.uuid4().hex}{safe_ext}"


def _new_output_path(user_id: int, suffix: str) -> Path:
    return OUTPUT_DIR / f"{user_id}_{uuid.uuid4().hex}{suffix}"


async def _send_output_file(
    message,
    output_path: Path,
    filename: str,
    caption: str,
) -> None:
    size = output_path.stat().st_size
    if size > MAX_UPLOAD_BYTES:
        await message.reply_text(
            f"❌ The generated file ({_format_size(size)}) exceeds Telegram's 50 MB upload limit."
        )
        return

    await message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
    with open(output_path, "rb") as file_handle:
        await message.reply_document(
            document=file_handle,
            filename=filename,
            caption=caption,
            disable_content_type_detection=True,
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    async with _get_user_lock(user_id):
        _clear_user_session(user_id, context.user_data)

    await update.message.reply_text(
        "🖼 *Welcome to Image Tools Bot*\n\nChoose an option below:",
        reply_markup=_main_menu_markup(),
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "ℹ️ *How to use Image Tools Bot*\n\n"
        "• *Image Conversion*: Convert images to PNG, JPEG, or WEBP.\n"
        "• *Image Compressor*: Reduce file size with Low, Medium, or High compression.\n"
        "• *Image to PDF*: Upload one or more images (or an album) and merge them into a PDF.\n"
        "• *Merge PDFs*: Upload two or more PDFs and combine them in order.\n\n"
        "💡 *Tip:* Send images as a *File* instead of a Photo to preserve PNG/WEBP transparency and original quality.\n"
        "📏 *Limits:* Max 20 MB per input file, 50 MB per output file.\n"
        "Use /start to open the menu or /cancel to discard an active session.",
        parse_mode="Markdown",
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    async with _get_user_lock(user_id):
        had_session = bool(context.user_data)
        _clear_user_session(user_id, context.user_data)

    if had_session:
        await update.message.reply_text(
            "Session cancelled and temporary files cleared. Use /start to begin again."
        )
    else:
        await update.message.reply_text("No active session. Use /start to choose a tool.")


async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    chat_id = query.message.chat_id
    data = query.data or ""

    async with _get_user_lock(user_id):
        if data == "back_main":
            _clear_user_session(user_id, context.user_data)
            await query.edit_message_text(
                "🖼 *Welcome to Image Tools Bot*\n\nChoose an option below:",
                reply_markup=_main_menu_markup(),
                parse_mode="Markdown",
            )
            return

        if data == "cancel":
            _clear_user_session(user_id, context.user_data)
            await query.edit_message_text(
                "❌ Session cancelled. Use /start whenever you're ready."
            )
            return

        # IMAGE CONVERSION MENU
        if data == "convert":
            _clear_user_session(user_id, context.user_data)
            keyboard = [
                [InlineKeyboardButton(fmt.upper(), callback_data=f"format_{fmt}")]
                for fmt in SUPPORTED_IMAGE_FORMATS
            ]
            keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="back_main")])
            await query.edit_message_text(
                "Choose output format:",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
            return

        if data.startswith("format_"):
            selected_format = data.removeprefix("format_")
            if selected_format not in SUPPORTED_IMAGE_FORMATS:
                await query.message.reply_text("Unsupported format selected.")
                return
            _clear_user_session(user_id, context.user_data)
            context.user_data.update({"action": "convert", "format": selected_format})
            await query.edit_message_text(
                f"Selected format: *{selected_format.upper()}*\n\n"
                "Now upload an image (as a Photo or File).",
                reply_markup=_cancel_markup(),
                parse_mode="Markdown",
            )
            return

        # IMAGE COMPRESSOR MENU
        if data == "compress":
            _clear_user_session(user_id, context.user_data)
            icons = {"80": "🟢", "50": "🟡", "25": "🔴"}
            keyboard = [
                [
                    InlineKeyboardButton(
                        f"{icons[key]} {label}",
                        callback_data=f"compress_{key}",
                    )
                ]
                for key, (label, _) in COMPRESSION_LEVELS.items()
            ]
            keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="back_main")])
            await query.edit_message_text(
                "Choose compression level:",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
            return

        if data.startswith("compress_"):
            level_key = data.removeprefix("compress_")
            level_info = COMPRESSION_LEVELS.get(level_key)
            if not level_info:
                await query.message.reply_text("Invalid compression level.")
                return
            label, quality = level_info
            _clear_user_session(user_id, context.user_data)
            context.user_data.update({"action": "compress", "quality": quality})
            await query.edit_message_text(
                f"Selected: *{label}* (quality {quality})\n\n"
                "Now upload an image (as a Photo or File).",
                reply_markup=_cancel_markup(),
                parse_mode="Markdown",
            )
            return

        # IMAGE TO PDF MENU
        if data == "pdf":
            _clear_user_session(user_id, context.user_data)
            context.user_data.update({
                "action": "pdf",
                "images": [],
                "status_message_id": query.message.message_id,
            })
            await query.edit_message_text(
                "📄 Upload images one by one or as an album.\n\n"
                "When finished, click *Generate PDF*.",
                reply_markup=_pdf_actions_markup(),
                parse_mode="Markdown",
            )
            return

        # EXECUTE IMAGE TO PDF
        if data == "generate_pdf":
            if context.user_data.get("action") != "pdf":
                await query.message.reply_text("No active PDF session found. Use /start.")
                return
            if context.user_data.get("processing"):
                await query.message.reply_text("⏳ Already generating your PDF, please wait.")
                return

            entries = sorted(context.user_data.get("images", []), key=lambda item: item[0])
            image_paths = [Path(path) for _, path in entries]
            if not image_paths:
                await query.message.reply_text("Please upload at least one image first.")
                return

            context.user_data["processing"] = True
            await _clear_previous_buttons(context, chat_id, context.user_data)
            # Clear session references before releasing the lock so double-taps cannot re-run
            context.user_data.clear()

            pdf_path = _new_output_path(user_id, ".pdf")
            try:
                await query.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
                await asyncio.to_thread(images_to_pdf, image_paths, pdf_path)
                await _send_output_file(
                    query.message,
                    pdf_path,
                    filename="images.pdf",
                    caption=f"✅ PDF generated from {len(image_paths)} image(s).",
                )
            except ProcessingError as exc:
                await query.message.reply_text(f"❌ {exc}")
            except Exception:
                logger.exception("Unexpected error generating PDF for user %s", user_id)
                await query.message.reply_text("❌ Failed to generate PDF. Please try again.")
            finally:
                pdf_path.unlink(missing_ok=True)
                for path in image_paths:
                    path.unlink(missing_ok=True)
            return

        # MERGE PDFs MENU
        if data == "merge_pdf_menu":
            _clear_user_session(user_id, context.user_data)
            context.user_data.update({
                "action": "merge_pdf",
                "pdfs": [],
                "status_message_id": query.message.message_id,
            })
            await query.edit_message_text(
                "📄 Upload PDF files one by one (in the order you want them merged).\n\n"
                "When finished, click *Merge PDFs*.",
                reply_markup=_merge_actions_markup(),
                parse_mode="Markdown",
            )
            return

        # EXECUTE PDF MERGER
        if data == "execute_merge":
            if context.user_data.get("action") != "merge_pdf":
                await query.message.reply_text("No active Merge session found. Use /start.")
                return
            if context.user_data.get("processing"):
                await query.message.reply_text("⏳ Already merging your PDFs, please wait.")
                return

            pdf_paths = [Path(p) for p in context.user_data.get("pdfs", [])]
            if len(pdf_paths) < 2:
                await query.message.reply_text("Please upload at least two PDF files to merge.")
                return

            context.user_data["processing"] = True
            await _clear_previous_buttons(context, chat_id, context.user_data)
            context.user_data.clear()

            merged_path = _new_output_path(user_id, ".pdf")
            try:
                await query.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
                await asyncio.to_thread(merge_pdfs, pdf_paths, merged_path)
                await _send_output_file(
                    query.message,
                    merged_path,
                    filename="merged.pdf",
                    caption=f"✅ Merged {len(pdf_paths)} PDFs successfully.",
                )
            except ProcessingError as exc:
                await query.message.reply_text(f"❌ {exc}")
            except Exception:
                logger.exception("Unexpected error merging PDFs for user %s", user_id)
                await query.message.reply_text("❌ Failed to merge PDFs. Please try again.")
            finally:
                merged_path.unlink(missing_ok=True)
                for path in pdf_paths:
                    path.unlink(missing_ok=True)


async def _debounced_album_reply(
    user_id: int,
    chat_id: int,
    message,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Wait briefly for remaining album photos, then send one consolidated status message."""
    try:
        await asyncio.sleep(0.6)
        async with _get_user_lock(user_id):
            if context.user_data.get("action") != "pdf":
                return
            count = len(context.user_data.get("images", []))
            await _clear_previous_buttons(context, chat_id, context.user_data)
            sent = await message.reply_text(
                f"✅ {count} image(s) queued for PDF.\n\n"
                "Upload more images or click *Generate PDF* below.",
                reply_markup=_pdf_actions_markup(),
                parse_mode="Markdown",
            )
            context.user_data["status_message_id"] = sent.message_id
    except asyncio.CancelledError:
        return


def _resolve_image_extension(update: Update) -> str:
    doc = update.message.document
    if not doc:
        return ".jpg"
    if doc.file_name:
        ext = Path(doc.file_name).suffix.lower()
        if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif"}:
            return ext
    return MIME_TO_EXT.get((doc.mime_type or "").lower(), ".jpg")


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    message = update.message
    chat_id = message.chat_id

    async with _get_user_lock(user_id):
        action = context.user_data.get("action")
        if action not in ("convert", "compress", "pdf"):
            await message.reply_text(
                "Please select an image tool first using /start."
                if not action
                else "You are currently in Merge PDFs mode. Please upload a PDF file or /cancel."
            )
            return

        if message.photo:
            tg_file_ref = message.photo[-1]
        elif message.document:
            tg_file_ref = message.document
        else:
            return

        if tg_file_ref.file_size and tg_file_ref.file_size > MAX_DOWNLOAD_BYTES:
            await message.reply_text(
                f"❌ File is too large ({_format_size(tg_file_ref.file_size)}). "
                "Telegram bots can only download files up to 20 MB."
            )
            return

        ext = _resolve_image_extension(update)
        input_path = _new_upload_path(user_id, ext)
        try:
            tg_file = await tg_file_ref.get_file()
            await tg_file.download_to_drive(custom_path=str(input_path))
        except Exception:
            input_path.unlink(missing_ok=True)
            logger.exception("Error downloading image for user %s", user_id)
            await message.reply_text("❌ Failed to download image. Please try again.")
            return

        if action == "pdf":
            images = context.user_data.setdefault("images", [])
            images.append((message.message_id, str(input_path)))
            images.sort(key=lambda item: item[0])

            if message.media_group_id:
                existing_task = _album_tasks.pop(user_id, None)
                if existing_task and not existing_task.done():
                    existing_task.cancel()
                _album_tasks[user_id] = asyncio.create_task(
                    _debounced_album_reply(user_id, chat_id, message, context)
                )
            else:
                count = len(images)
                await _clear_previous_buttons(context, chat_id, context.user_data)
                sent = await message.reply_text(
                    f"✅ Image {count} added.\n\n"
                    "Upload more images or click *Generate PDF* below.",
                    reply_markup=_pdf_actions_markup(),
                    parse_mode="Markdown",
                )
                context.user_data["status_message_id"] = sent.message_id
            return

        # Single-image operations: snapshot config and clear session
        session_snapshot = dict(context.user_data)
        context.user_data.clear()

    # Run CPU/disk work outside the per-user lock and event loop
    output_path: Path | None = None
    try:
        await message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)

        if action == "convert":
            target_format = session_snapshot["format"]
            out_ext = ".jpg" if target_format == "jpeg" else f".{target_format}"
            output_path = _new_output_path(user_id, out_ext)
            await asyncio.to_thread(convert_image, input_path, output_path, target_format)
            await _send_output_file(
                message,
                output_path,
                filename=f"converted{out_ext}",
                caption=f"✅ Converted to {target_format.upper()}.",
            )

        elif action == "compress":
            quality = session_snapshot["quality"]
            out_ext = ext if ext in {".png", ".webp"} else ".jpg"
            output_path = _new_output_path(user_id, out_ext)
            result = await asyncio.to_thread(compress_image, input_path, output_path, quality)
            if result.used_original:
                caption = (
                    f"ℹ️ Image is already well-optimized ({_format_size(result.original_bytes)}); "
                    "kept original to avoid increasing size."
                )
            else:
                saved_pct = (
                    (result.original_bytes - result.output_bytes) / result.original_bytes
                ) * 100
                caption = (
                    f"✅ Compressed: {_format_size(result.original_bytes)} → "
                    f"{_format_size(result.output_bytes)} ({saved_pct:.0f}% smaller)"
                )
            await _send_output_file(
                message,
                result.output_path,
                filename=f"compressed{out_ext}",
                caption=caption,
            )
    except ProcessingError as exc:
        await message.reply_text(f"❌ {exc}")
    except Exception:
        logger.exception("Unexpected error processing image for user %s", user_id)
        await message.reply_text("❌ Error processing image. Please try again.")
    finally:
        input_path.unlink(missing_ok=True)
        if output_path is not None:
            output_path.unlink(missing_ok=True)


async def handle_pdf_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    message = update.message
    chat_id = message.chat_id
    doc = message.document

    async with _get_user_lock(user_id):
        action = context.user_data.get("action")
        if action != "merge_pdf":
            await message.reply_text(
                "Please select *Merge PDFs* from /start before uploading PDFs."
                if not action
                else "You are currently in an image tool. Please upload an image or /cancel.",
                parse_mode="Markdown",
            )
            return

        file_name = (doc.file_name or "").lower()
        if doc.mime_type != "application/pdf" and not file_name.endswith(".pdf"):
            await message.reply_text("❌ Please upload a valid PDF document.")
            return

        if doc.file_size and doc.file_size > MAX_DOWNLOAD_BYTES:
            await message.reply_text(
                f"❌ PDF is too large ({_format_size(doc.file_size)}). "
                "Telegram bots can only download files up to 20 MB."
            )
            return

        input_path = _new_upload_path(user_id, ".pdf")
        try:
            pdf_file = await doc.get_file()
            await pdf_file.download_to_drive(custom_path=str(input_path))
            pdfs = context.user_data.setdefault("pdfs", [])
            pdfs.append(str(input_path))
            count = len(pdfs)

            await _clear_previous_buttons(context, chat_id, context.user_data)
            sent = await message.reply_text(
                f"✅ PDF {count} added.\n\n"
                "Upload more PDFs or click *Merge PDFs* below.",
                reply_markup=_merge_actions_markup(),
                parse_mode="Markdown",
            )
            context.user_data["status_message_id"] = sent.message_id
        except Exception:
            input_path.unlink(missing_ok=True)
            logger.exception("Error downloading PDF for user %s", user_id)
            await message.reply_text("❌ Failed to download PDF. Please try again.")


async def handle_unexpected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    action = context.user_data.get("action")
    if action in ("convert", "compress", "pdf"):
        await update.message.reply_text(
            "Please upload an image (Photo or File), or use /cancel to stop."
        )
    elif action == "merge_pdf":
        await update.message.reply_text(
            "Please upload a PDF document, or use /cancel to stop."
        )
    else:
        await update.message.reply_text(
            "Use /start to choose a tool or /help for instructions."
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled exception while processing update %s", update, exc_info=context.error)


def cleanup_stale_files(max_age_seconds: int = SESSION_TTL_SECONDS) -> int:
    """Delete files in uploads/ and outputs/ older than max_age_seconds."""
    now = time.time()
    removed = 0
    for directory in (UPLOAD_DIR, OUTPUT_DIR):
        if not directory.exists():
            continue
        for entry in directory.iterdir():
            if not entry.is_file() or entry.name == ".gitkeep":
                continue
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    entry.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                logger.warning("Could not remove stale file %s", entry)
    return removed


async def _periodic_cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            removed = await asyncio.to_thread(cleanup_stale_files)
            if removed:
                logger.info("Cleaned up %d stale temporary file(s)", removed)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Error in periodic cleanup loop")


async def _post_init(application: Application) -> None:
    global _cleanup_task
    _cleanup_task = asyncio.create_task(_periodic_cleanup_loop())


async def _post_shutdown(application: Application) -> None:
    global _cleanup_task
    if _cleanup_task and not _cleanup_task.done():
        _cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _cleanup_task


def main() -> None:
    setup_logging()
    ensure_directories()
    token = get_bot_token()

    app = (
        Application.builder()
        .token(token)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(button_click))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_image))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf_document))
    app.add_handler(MessageHandler(~filters.COMMAND, handle_unexpected))
    app.add_error_handler(error_handler)

    logger.info("Bot running...")
    app.run_polling()


if __name__ == "__main__":
    main()
