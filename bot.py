"""
Adobe Panel Activation Telegram Bot — Railway-ready version.

Secrets and config are loaded from environment variables.
On Railway: set them under your service's "Variables" tab.
"""

import os
import re
import json
import time
import hmac
import hashlib
import logging
from datetime import datetime
from pathlib import Path

import httpx
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ConversationHandler,
    ContextTypes, filters
)

# ============================================================
# CONFIG — from environment variables (set in Railway)
# ============================================================
BOT_TOKEN = os.environ.get("8820594926:AAFhrMCZIAmEKo4N_bMbca82LTLouNjWp4E", "").strip()
API_KEY   = os.environ.get("cpk_live_6200affec4a1fe5724c6cc1c1a82f77f142f7c5ca52f6dbef4a5941722401f50", "").strip()

# ADMIN_IDS env var = comma-separated list, e.g. "847291056,12345678"
_admin_raw = os.environ.get("8316774467", "")
ADMIN_IDS  = [int(x.strip()) for x in _admin_raw.split(",") if x.strip().isdigit()]

# Where to store data. On Railway, set DATA_DIR=/data and mount a Volume at /data.
DATA_DIR = Path(os.environ.get("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)

CODES_FILE      = DATA_DIR / "promo_codes.json"
REDEMPTIONS_LOG = DATA_DIR / "redemptions.log"

# ============================================================
# CONSTANTS
# ============================================================
BASE_URL = "https://reseller.ado-besoft.com/api/credits-pool/external"
WAITING_CODE, WAITING_EMAIL = range(2)
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
VALID_DURATIONS = {"7d", "14d",
                   "1", "2", "3", "4", "5", "6",
                   "7", "8", "9", "10", "11", "12"}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("adobe-bot")


# ============================================================
# STORAGE
# ============================================================
def load_codes() -> dict:
    if not CODES_FILE.exists():
        return {}
    try:
        return json.loads(CODES_FILE.read_text())
    except Exception:
        logger.exception("Failed to read promo_codes.json")
        return {}


def save_codes(codes: dict) -> None:
    CODES_FILE.write_text(json.dumps(codes, indent=2))


def log_redemption(code, email, user_id, username, status, response):
    entry = {
        "timestamp": datetime.utcnow().isoformat(),
        "code": code,
        "email": email,
        "telegram_user_id": user_id,
        "telegram_username": username,
        "api_status": status,
        "api_response": response,
    }
    with open(REDEMPTIONS_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


# ============================================================
# ADOBE PANEL API
# ============================================================
async def add_user_to_panel(email: str, duration: str, products=None):
    timestamp = str(int(time.time() * 1000))
    body = {"email": email, "durationMonths": duration}
    if products:
        body["products"] = products

    body_json = json.dumps(body)
    payload = timestamp + body_json
    signature = hmac.new(
        API_KEY.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()

    headers = {
        "Content-Type": "application/json",
        "x-api-key": API_KEY,
        "x-timestamp": timestamp,
        "x-signature": signature,
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{BASE_URL}/add-user",
            content=body_json,
            headers=headers,
        )
        try:
            data = resp.json()
        except Exception:
            data = {"error": f"Bad response: {resp.text[:200]}"}
        return resp.status_code, data


# ============================================================
# USER FLOW
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(
        f"👋 Hey {user.first_name}!\n\n"
        "Welcome to the Adobe Creative Cloud activation bot.\n\n"
        "Please send your *promo code* to begin.\n"
        "Type /cancel anytime to stop.",
        parse_mode="Markdown",
    )
    return WAITING_CODE


async def handle_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code_input = update.message.text.strip().upper()
    codes = load_codes()

    if code_input not in codes:
        await update.message.reply_text(
            "❌ Invalid promo code. Double-check it and try again, or /cancel."
        )
        return WAITING_CODE

    code_data = codes[code_input]
    if code_data["used"] >= code_data["max_uses"]:
        await update.message.reply_text(
            "❌ This promo code has reached its usage limit.\n"
            "Please use a different code or /cancel."
        )
        return WAITING_CODE

    context.user_data["promo_code"] = code_input
    await update.message.reply_text(
        f"✅ Code accepted! ({format_duration(code_data['duration'])})\n\n"
        "Now send the *email address* you want to activate.",
        parse_mode="Markdown",
    )
    return WAITING_EMAIL


async def handle_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = update.message.text.strip().lower()
    if not EMAIL_REGEX.match(email):
        await update.message.reply_text(
            "❌ That doesn't look like a valid email. Please try again or /cancel."
        )
        return WAITING_EMAIL

    code = context.user_data.get("promo_code")
    codes = load_codes()
    if not code or code not in codes:
        await update.message.reply_text("❌ Session lost. Please /start again.")
        return ConversationHandler.END

    code_data = codes[code]
    if code_data["used"] >= code_data["max_uses"]:
        await update.message.reply_text(
            "❌ This code was just used up. Please /start again with a different code."
        )
        return ConversationHandler.END

    await update.message.reply_text("⏳ Activating your subscription, please wait...")

    try:
        status, data = await add_user_to_panel(
            email, code_data["duration"], code_data.get("products")
        )
    except Exception:
        logger.exception("API call failed")
        await update.message.reply_text(
            "❌ Couldn't reach the activation server. Please try again in a few minutes."
        )
        return ConversationHandler.END

    user = update.effective_user
    log_redemption(code, email, user.id, user.username, status, data)

    if status == 200 and data.get("success"):
        codes[code]["used"] += 1
        save_codes(codes)

        expires_raw = data.get("user", {}).get("expiresAt", "")
        try:
            expires_fmt = datetime.fromisoformat(
                expires_raw.replace("Z", "+00:00")
            ).strftime("%Y-%m-%d")
        except Exception:
            expires_fmt = expires_raw or "N/A"

        await update.message.reply_text(
            "🎉 *Activation successful!*\n\n"
            f"📧 Email: `{email}`\n"
            f"⏰ Expires: `{expires_fmt}`\n\n"
            "Check your inbox for the Adobe invitation email "
            "(also check spam).\n\nEnjoy! 🎨",
            parse_mode="Markdown",
        )
    else:
        err = data.get("error", "Unknown error")
        err_low = err.lower()
        if "already" in err_low or "duplicate" in err_low or status == 409:
            friendly = "This email seems to already be activated or is being processed."
        elif "credit" in err_low:
            friendly = "We're temporarily out of credits. Please contact support."
        elif status == 429:
            friendly = "Too many requests right now. Please try again in a minute."
        else:
            friendly = err

        await update.message.reply_text(
            f"❌ Activation failed.\n\nReason: `{friendly}`",
            parse_mode="Markdown",
        )

    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Cancelled. Send /start to begin again.")
    return ConversationHandler.END


# ============================================================
# ADMIN COMMANDS
# ============================================================
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def addcode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    args = context.args
    if len(args) < 3:
        await update.message.reply_text(
            "Usage:\n"
            "`/addcode CODE DURATION MAX_USES [products]`\n\n"
            "Examples:\n"
            "`/addcode WELCOME7 7d 100`\n"
            "`/addcode SPRING1M 1 50`\n"
            "`/addcode CCPRO14 14d 25 Creative Cloud Pro Configuration`\n\n"
            "Duration: `7d`, `14d`, or `1`–`12` (months)\n"
            "Products: optional; comma-separated if more than one. Omit for all.",
            parse_mode="Markdown",
        )
        return

    code = args[0].upper()
    duration = args[1]
    if duration not in VALID_DURATIONS:
        await update.message.reply_text(
            f"❌ Invalid duration `{duration}`. Use `7d`, `14d`, or `1`-`12`.",
            parse_mode="Markdown",
        )
        return
    try:
        max_uses = int(args[2])
        if max_uses < 1:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ MAX_USES must be a positive number.")
        return

    products = None
    if len(args) >= 4:
        product_str = " ".join(args[3:])
        products = [p.strip() for p in product_str.split(",") if p.strip()]

    codes = load_codes()
    codes[code] = {
        "duration": duration,
        "max_uses": max_uses,
        "used": 0,
        "products": products,
        "created_at": datetime.utcnow().isoformat(),
        "created_by": update.effective_user.id,
    }
    save_codes(codes)

    await update.message.reply_text(
        "✅ Code created!\n\n"
        f"Code: `{code}`\n"
        f"Duration: {format_duration(duration)}\n"
        f"Max uses: {max_uses}\n"
        f"Products: {', '.join(products) if products else 'All products'}",
        parse_mode="Markdown",
    )


async def listcodes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    codes = load_codes()
    if not codes:
        await update.message.reply_text("No promo codes yet. Use /addcode to create one.")
        return

    lines = ["📋 *Promo codes:*\n"]
    for code, data in codes.items():
        remaining = data["max_uses"] - data["used"]
        icon = "✅" if remaining > 0 else "❌"
        lines.append(
            f"{icon} `{code}` — {format_duration(data['duration'])} — "
            f"{data['used']}/{data['max_uses']} used"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def delcode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("Usage: `/delcode CODE`", parse_mode="Markdown")
        return
    code = context.args[0].upper()
    codes = load_codes()
    if code not in codes:
        await update.message.reply_text(
            f"❌ Code `{code}` not found.", parse_mode="Markdown"
        )
        return
    del codes[code]
    save_codes(codes)
    await update.message.reply_text(f"🗑 Deleted `{code}`.", parse_mode="Markdown")


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    codes = load_codes()
    total_redemptions = sum(c["used"] for c in codes.values())
    total_codes = len(codes)
    active_codes = sum(1 for c in codes.values() if c["used"] < c["max_uses"])
    await update.message.reply_text(
        "📊 *Stats*\n\n"
        f"Total codes: {total_codes}\n"
        f"Active codes: {active_codes}\n"
        f"Total activations: {total_redemptions}",
        parse_mode="Markdown",
    )


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Your Telegram ID: `{update.effective_user.id}`\n\n"
        "Add this to the `ADMIN_IDS` environment variable on Railway.",
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_adm = is_admin(update.effective_user.id)
    base = (
        "*Commands:*\n"
        "/start — begin activation\n"
        "/cancel — cancel current step\n"
        "/myid — show your Telegram ID\n"
    )
    admin_block = (
        "\n*Admin:*\n"
        "/addcode CODE DURATION MAX_USES [products]\n"
        "/listcodes\n"
        "/delcode CODE\n"
        "/stats\n"
    )
    await update.message.reply_text(
        base + (admin_block if is_adm else ""), parse_mode="Markdown"
    )


# ============================================================
# HELPERS
# ============================================================
def format_duration(d: str) -> str:
    if d.endswith("d"):
        n = d[:-1]
        return f"{n} day" + ("s" if n != "1" else "")
    return f"{d} month" + ("s" if d != "1" else "")


# ============================================================
# MAIN
# ============================================================
def main():
    missing = []
    if not BOT_TOKEN:  missing.append("BOT_TOKEN")
    if not API_KEY:    missing.append("API_KEY")
    if not ADMIN_IDS:  missing.append("ADMIN_IDS")
    if missing:
        print(f"❌ Missing env vars: {', '.join(missing)}")
        print("   Set them in Railway → your service → Variables.")
        raise SystemExit(1)

    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            WAITING_CODE:  [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_code)],
            WAITING_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_email)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("help",      help_cmd))
    app.add_handler(CommandHandler("myid",      myid))
    app.add_handler(CommandHandler("addcode",   addcode))
    app.add_handler(CommandHandler("listcodes", listcodes))
    app.add_handler(CommandHandler("delcode",   delcode))
    app.add_handler(CommandHandler("stats",     stats))

    logger.info("✅ Bot starting. DATA_DIR=%s  Admins=%s", DATA_DIR, ADMIN_IDS)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
