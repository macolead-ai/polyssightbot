import logging
import os
import io
import asyncio
import tempfile
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)
import fitz  # PyMuPDF

# Enable logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get('BOT_TOKEN')

# Limits
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB

# Modes
MODE_WAIT_FILE = "wait_file"
MODE_WAIT_LEVEL = "wait_level"

# Compression presets
PRESETS = {
    "light":  {"label": "🟢 Light (best quality)",   "quality": 85, "max_dim": 2400},
    "medium": {"label": "🟡 Medium (balanced)",      "quality": 65, "max_dim": 1800},
    "strong": {"label": "🔴 Strong (smallest size)", "quality": 40, "max_dim": 1200},
}


# ---------- Helpers ----------

def main_menu_markup() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("📦 Compress a PDF", callback_data="menu_compress")],
        [InlineKeyboardButton("ℹ️ Help", callback_data="menu_help")],
    ]
    return InlineKeyboardMarkup(keyboard)


def level_markup() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton(PRESETS["light"]["label"],  callback_data="lvl_light")],
        [InlineKeyboardButton(PRESETS["medium"]["label"], callback_data="lvl_medium")],
        [InlineKeyboardButton(PRESETS["strong"]["label"], callback_data="lvl_strong")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="menu_home")],
    ]
    return InlineKeyboardMarkup(keyboard)


def reset_user_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop('mode', None)
    context.user_data.pop('pdf_file', None)


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ---------- Commands ----------

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    logger.info(f"User {user.id} started the bot")
    reset_user_state(context)

    welcome = (
        "👋 *Welcome to PDF Compressor Bot!*\n\n"
        "I shrink the size of your PDF files while keeping them readable.\n\n"
        "✨ Choose from 3 compression levels:\n"
        "🟢 Light — best quality\n"
        "🟡 Medium — balanced\n"
        "🔴 Strong — smallest file\n\n"
        "_Max file size: 20 MB._\n\n"
        "Tap below to begin:"
    )
    await update.message.reply_text(welcome, reply_markup=main_menu_markup(), parse_mode='Markdown')


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "ℹ️ *How to use*\n\n"
        "1. Tap 📦 *Compress a PDF*\n"
        "2. Send me your PDF file (max 20 MB)\n"
        "3. Choose a compression level\n"
        "4. Receive your smaller PDF!\n\n"
        "Use /cancel anytime to reset."
    )
    if update.message:
        await update.message.reply_text(text, parse_mode='Markdown', reply_markup=main_menu_markup())
    else:
        await update.callback_query.edit_message_text(
            text, parse_mode='Markdown', reply_markup=main_menu_markup()
        )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_user_state(context)
    await update.message.reply_text(
        "❌ Cancelled. Use /start to begin again.",
        reply_markup=main_menu_markup(),
    )


# ---------- Menu callbacks ----------

async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "menu_home":
        reset_user_state(context)
        await query.edit_message_text(
            "🏠 *Main Menu*\nChoose an option below:",
            reply_markup=main_menu_markup(),
            parse_mode='Markdown',
        )

    elif data == "menu_help":
        await help_command(update, context)

    elif data == "menu_compress":
        context.user_data['mode'] = MODE_WAIT_FILE
        await query.edit_message_text(
            "📦 *Compress Mode*\n\nSend me the PDF file you want to compress.",
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Main Menu", callback_data="menu_home")]]
            ),
        )

    elif data.startswith("lvl_"):
        level = data.split("_", 1)[1]
        await do_compress(update, context, level)


# ---------- Document handler ----------

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.user_data.get('mode')
    doc = update.message.document
    if not doc:
        return

    if mode != MODE_WAIT_FILE:
        await update.message.reply_text(
            "Please tap 📦 *Compress a PDF* first.",
            reply_markup=main_menu_markup(),
            parse_mode='Markdown',
        )
        return

    if doc.mime_type != "application/pdf" and not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("⚠️ Please send a PDF file (.pdf).")
        return

    if doc.file_size and doc.file_size > MAX_FILE_SIZE:
        await update.message.reply_text(
            f"⚠️ File too large ({human_size(doc.file_size)}). Max is 20 MB."
        )
        return

    context.user_data['pdf_file'] = {
        "file_id": doc.file_id,
        "name": doc.file_name or "document.pdf",
        "size": doc.file_size or 0,
    }
    context.user_data['mode'] = MODE_WAIT_LEVEL

    await update.message.reply_text(
        f"📄 Got *{doc.file_name}* ({human_size(doc.file_size or 0)}).\n\n"
        "Choose a compression level:",
        reply_markup=level_markup(),
        parse_mode='Markdown',
    )


# ---------- Compression ----------

def compress_pdf_bytes(input_bytes: bytes, quality: int, max_dim: int) -> bytes:
    """
    Compress PDF:
    - Re-encode images as JPEG with given quality
    - Downsample images larger than max_dim
    - Save with garbage collection + deflate
    """
    src = fitz.open(stream=input_bytes, filetype="pdf")

    # Iterate images and replace with downsampled/JPEG versions
    for page_index in range(len(src)):
        page = src[page_index]
        for img in page.get_images(full=True):
            xref = img[0]
            try:
                base = src.extract_image(xref)
                img_bytes = base["image"]
                ext = base.get("ext", "png")

                pix = fitz.Pixmap(img_bytes) if ext not in ("jb2", "jpx") else None
                if pix is None:
                    continue

                # Convert CMYK / alpha → RGB
                if pix.n - pix.alpha >= 4 or pix.alpha:
                    pix = fitz.Pixmap(fitz.csRGB, pix)

                # Downsample if oversized
                w, h = pix.width, pix.height
                if max(w, h) > max_dim:
                    scale = max_dim / float(max(w, h))
                    new_w, new_h = int(w * scale), int(h * scale)
                    mat = fitz.Matrix(scale, scale)
                    pix = fitz.Pixmap(pix, 0)  # ensure no alpha
                    pix = fitz.Pixmap(fitz.csRGB, fitz.Pixmap(pix, new_w, new_h)) \
                        if False else pix  # fallback no resize if not supported
                    # Safer resize via image bytes:
                    try:
                        from PIL import Image
                        pil = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        pil = pil.resize((new_w, new_h), Image.LANCZOS)
                        buf = io.BytesIO()
                        pil.save(buf, format="JPEG", quality=quality, optimize=True)
                        new_bytes = buf.getvalue()
                        src.update_stream(xref, new_bytes)
                        continue
                    except Exception:
                        pass

                # Re-encode as JPEG (no resize fallback)
                try:
                    from PIL import Image
                    pil = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    buf = io.BytesIO()
                    pil.save(buf, format="JPEG", quality=quality, optimize=True)
                    new_bytes = buf.getvalue()
                    src.update_stream(xref, new_bytes)
                except Exception as e:
                    logger.warning(f"Image recompress skipped (xref {xref}): {e}")

            except Exception as e:
                logger.warning(f"Image processing failed (xref {xref}): {e}")
                continue

    out = io.BytesIO()
    src.save(
        out,
        garbage=4,
        deflate=True,
        deflate_images=True,
        deflate_fonts=True,
        clean=True,
    )
    src.close()
    return out.getvalue()


async def do_compress(update: Update, context: ContextTypes.DEFAULT_TYPE, level: str):
    query = update.callback_query
    pdf = context.user_data.get('pdf_file')

    if not pdf or level not in PRESETS:
        await query.edit_message_text(
            "⚠️ No file found. Start again.", reply_markup=main_menu_markup()
        )
        return

    preset = PRESETS[level]
    await query.edit_message_text(
        f"⏳ Compressing with *{preset['label']}*… this may take a moment.",
        parse_mode='Markdown',
    )

    chat_id = query.message.chat_id
    original_size = pdf.get('size', 0)

    try:
        tg_file = await context.bot.get_file(pdf["file_id"])
        in_buf = io.BytesIO()
        await tg_file.download_to_memory(out=in_buf)
        in_bytes = in_buf.getvalue()

        # Run compression in a thread so we don't block the event loop
        loop = asyncio.get_event_loop()
        out_bytes = await loop.run_in_executor(
            None,
            compress_pdf_bytes,
            in_bytes,
            preset["quality"],
            preset["max_dim"],
        )

        new_size = len(out_bytes)
        if original_size and new_size >= original_size:
            caption = (
                f"⚠️ Could not shrink further at this level.\n"
                f"Original: {human_size(original_size)}\n"
                f"Result: {human_size(new_size)}\n\n"
                f"Try a stronger level."
            )
            # Still send result so they can see
        else:
            saved = original_size - new_size if original_size else 0
            pct = (saved / original_size * 100) if original_size else 0
            caption = (
                f"✅ *Compression done!*\n\n"
                f"Original: {human_size(original_size)}\n"
                f"New: {human_size(new_size)}\n"
                f"Saved: {human_size(saved)} ({pct:.1f}%)"
            )

        base = os.path.splitext(pdf.get("name", "document.pdf"))[0]
        out_name = f"{base}_compressed.pdf"

        await context.bot.send_document(
            chat_id=chat_id,
            document=InputFile(io.BytesIO(out_bytes), filename=out_name),
            caption=caption,
            parse_mode='Markdown',
            reply_markup=main_menu_markup(),
        )

    except Exception as e:
        logger.error(f"Compression failed: {e}")
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Compression failed: {e}",
            reply_markup=main_menu_markup(),
        )
    finally:
        reset_user_state(context)


# ---------- Runner ----------

async def run_bot():
    if not BOT_TOKEN:
        logger.critical("FATAL: BOT_TOKEN is missing!")
        return

    try:
        application = Application.builder().token(BOT_TOKEN).build()

        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CommandHandler("help", help_command))
        application.add_handler(CommandHandler("cancel", cancel_command))
        application.add_handler(CallbackQueryHandler(menu_callback))
        application.add_handler(MessageHandler(filters.Document.ALL, handle_document))

        logger.info("Bot is now polling...")
        await application.initialize()
        await application.start()
        await application.updater.start_polling(drop_pending_updates=True)

        stop_event = asyncio.Event()
        await stop_event.wait()

    except Exception as e:
        logger.error(f"Failed to start bot: {e}")
    finally:
        if 'application' in locals():
            await application.stop()
            await application.shutdown()


def main():
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
    except Exception as e:
        logger.error(f"Main loop error: {e}")


if __name__ == '__main__':
    main()
