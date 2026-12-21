"""
Q2G - Djezzy gift bot
Cleaned version based on the supplied source.

Install:
    pip install pyTelegramBotAPI requests

Set environment variables before running:
    BOT_TOKEN=your_telegram_bot_token

Run:
    python Q2G.py

Security notes:
- Never publish your Telegram bot token or API credentials.
- OTPs are not logged or saved.
- Access tokens are kept in memory only and are lost when the bot restarts.
- Users should only enter an OTP for their own Djezzy number.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

# -------------------- Configuration --------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN is missing. Set it as an environment variable before starting the bot."
    )

DATA_FILE = Path("djezzy_data.json")

API_BASE = "https://apim.djezzy.dz"
CLIENT_ID = "6E6CwTkp8H1CyQxraPmcEJPQ7xka"
CLIENT_SECRET = "MVpXHW_ImuMsxKIwrJpoVVMHjRsa"

USER_AGENT = "Djezzy/2.6.7"
GIFT_CODE = "GIFTWALKWIN1GO"
GIFT_ENDPOINT_VERSION = "2.8.7"

HTTP_TIMEOUT = (10, 25)
OTP_RESEND_COOLDOWN = 60
MAX_OTP_ATTEMPTS = 5
GIFT_COOLDOWN = timedelta(hours=24)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("q2g")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# Access tokens are deliberately kept in RAM, not in the JSON file.
sessions = {}
pending_otp = {}
last_otp_sent = {}
otp_attempts = {}
state_lock = threading.Lock()


# -------------------- Storage helpers --------------------

def load_user_data():
    if not DATA_FILE.exists():
        return {}

    try:
        with DATA_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        logger.exception("Could not read user data file")
        return {}


def save_user_data(data):
    temporary_file = DATA_FILE.with_suffix(".tmp")
    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    temporary_file.replace(DATA_FILE)


def hide_phone_number(phone_number):
    return phone_number[:4] + "*********" + phone_number[-2:]


def normalize_phone_number(value):
    """Accept an Algerian local Djezzy number such as 07XXXXXXXX."""
    value = re.sub(r"[\s-]", "", value or "")
    if not re.fullmatch(r"07\d{8}", value):
        return None
    return "213" + value[1:]


# -------------------- Djezzy API helpers --------------------

def make_headers(content_type="application/x-www-form-urlencoded"):
    return {
        "User-Agent": USER_AGENT,
        "Connection": "close",
        "Content-Type": content_type,
        "Cache-Control": "no-cache",
    }


def response_json(response):
    try:
        return response.json()
    except ValueError:
        logger.warning("Djezzy returned a non-JSON response (HTTP %s)", response.status_code)
        return None


def send_otp(msisdn):
    url = f"{API_BASE}/oauth2/registration"
    payload = {
        "msisdn": msisdn,
        "client_id": CLIENT_ID,
        "scope": "smsotp",
    }

    try:
        response = requests.post(
            url,
            data=payload,
            headers=make_headers(),
            timeout=HTTP_TIMEOUT,
        )
        body = response_json(response)

        if response.ok:
            logger.info("OTP request accepted for masked number %s", hide_phone_number(msisdn))
            return True

        logger.warning("OTP request rejected: HTTP %s; response=%s", response.status_code, body)
        return False

    except requests.RequestException as e:
        logger.error("OTP NETWORK ERROR: %s", repr(e), exc_info=True)
        return False


def verify_otp(msisdn, otp):
    url = f"{API_BASE}/oauth2/token"
    payload = {
        "otp": otp,
        "mobileNumber": msisdn,
        "scope": "openid",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "mobile",
    }

    try:
        response = requests.post(
            url,
            data=payload,
            headers=make_headers(),
            timeout=HTTP_TIMEOUT,
        )
        body = response_json(response)

        if response.status_code == 200 and isinstance(body, dict):
            if body.get("access_token"):
                return body

        logger.warning("OTP verification failed: HTTP %s", response.status_code)
        return None

    except requests.RequestException:
        logger.exception("Network error while verifying OTP")
        return None


def apply_gift(msisdn, access_token):
    url = (
        f"{API_BASE}/djezzy-api/api/v1/subscribers/"
        f"{msisdn}/subscription-product"
    )

    payload = {
        "data": {
            "id": "GIFTWALKWIN",
            "type": "products",
            "meta": {
                "services": {
                    "steps": 10000,
                    "code": GIFT_CODE,
                    "id": "WALKWIN",
                }
            },
        }
    }

    headers = {
        "User-Agent": f"Djezzy/{GIFT_ENDPOINT_VERSION}",
        "Connection": "Keep-Alive",
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {access_token}",
    }

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=HTTP_TIMEOUT,
        )
        body = response_json(response)

        if not response.ok or not isinstance(body, dict):
            logger.warning("Gift request failed: HTTP %s", response.status_code)
            return False, "تعذر إكمال الطلب من خادم جيزي. حاول لاحقًا."

        message = str(body.get("message", "")).strip()
        expected_message = (
            f"the subscription to the product {GIFT_CODE} successfully done"
        )

        if message == expected_message:
            return True, "تم قبول طلب تفعيل الهدية."

        # Do not assume success when the API response differs.
        safe_message = message[:250] if message else "رد غير معروف من خادم جيزي"
        return False, f"لم يؤكد خادم جيزي التفعيل: {safe_message}"

    except requests.RequestException:
        logger.exception("Network error while applying gift")
        return False, "حدث خطأ في الاتصال بخادم جيزي. حاول لاحقًا."


def get_djezzy_balance(access_token, msisdn):
    """Fetch main credit and connected product balances using the known Djezzy mobile API."""
    headers = {
        "User-Agent": "MobileApp/3.0.11",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "accept-language": "fr",
        "Connection": "keep-alive",
        "authorization": f"Bearer {access_token}",
    }
    result = {"main_balance": None, "subscription_name": None, "bundles": []}
    try:
        base = f"{API_BASE}/mobile-api/api/v1/subscribers"
        main_response = requests.get(
            f"{base}/main-balance/{msisdn}", headers=headers, timeout=HTTP_TIMEOUT
        )
        if main_response.status_code == 200:
            main_data = response_json(main_response) or {}
            data = main_data.get("data") or {}
            if "mainBalance" in data:
                result["main_balance"] = data.get("mainBalance")
            customer = data.get("customerInformations") or {}
            subscription = customer.get("subscriptionType") or {}
            name = subscription.get("name") or {}
            if isinstance(name, dict):
                result["subscription_name"] = name.get("ar") or name.get("en")
            elif isinstance(name, str):
                result["subscription_name"] = name
        else:
            logger.warning("Djezzy main balance request failed: HTTP %s", main_response.status_code)

        bundles_response = requests.get(
            f"{base}/connected-products-balances/{msisdn}",
            headers=headers, timeout=HTTP_TIMEOUT,
        )
        if bundles_response.status_code == 200:
            bundle_data = response_json(bundles_response) or {}
            result["bundles"] = (bundle_data.get("data") or {}).get("products") or []
        else:
            logger.warning("Djezzy bundles request failed: HTTP %s", bundles_response.status_code)
        return result
    except requests.RequestException:
        logger.exception("Network error while fetching Djezzy balance")
        return None

def format_djezzy_balance(data):
    if data is None:
        return "⚠️ تعذر الاتصال بخدمة الرصيد لدى جيزي. حاول مرة أخرى."

    lines = []
    if data.get("main_balance") is not None:
        try:
            amount = float(data["main_balance"])
            lines.append(f"💰 <b>الرصيد المالي:</b> {amount:.2f} دج")
        except (TypeError, ValueError):
            lines.append("💰 <b>الرصيد المالي:</b> غير متاح")
    else:
        lines.append("💰 <b>الرصيد المالي:</b> غير متاح من الخادم")

    if data.get("subscription_name"):
        lines.append(f"📱 <b>نوع الخط:</b> {data['subscription_name']}")

    lines.append("\n📶 <b>باقات الإنترنت النشطة</b>")
    bundles = data.get("bundles") or []
    if not bundles:
        lines.append("لا توجد باقات نشطة أو لم تتوفر تفاصيلها.")
    else:
        for product in bundles:
            product = product or {}
            names = product.get("commercialName") or {}
            name = (names.get("ar") or names.get("en") if isinstance(names, dict) else None) or product.get("name") or "باقة إنترنت"
            remaining = None
            for balance in product.get("balances") or []:
                usage_type = str(balance.get("usageType", "")).upper()
                if "DATA" in usage_type:
                    try:
                        value = float(balance.get("remaining", 0))
                        remaining = f"{value / 1024:.2f} GB" if value >= 1024 else f"{value:.0f} MB"
                    except (TypeError, ValueError):
                        remaining = "غير متاح"
                    break
            expiry = str(product.get("expiryAt") or "غير محدد")[:10]
            lines.append(f"\n📦 <b>{name}</b>")
            lines.append(f"المتبقي: {remaining or 'غير متاح'}")
            lines.append(f"الصلاحية: {expiry}")
    return "\n".join(lines)


# -------------------- Telegram handlers --------------------

def build_main_menu(chat_id):
    """Create the main menu without changing the Djezzy API flow."""
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("🎁 تفعيل الهدية", callback_data="walkwingift"),
        InlineKeyboardButton("👤 حسابي", callback_data="account_info"),
        InlineKeyboardButton("ℹ️ المساعدة", callback_data="help_info"),
    )
    if chat_id in sessions:
        keyboard.add(InlineKeyboardButton("🚪 إنهاء الجلسة", callback_data="logout_session"))
    return keyboard


def send_main_menu(chat_id, message_text=None):
    text = message_text or (
        "👑 <b>Q2G | القائمة الرئيسية</b>\\n"
        "خدمات جيزي في مكان واحد.\\n\\n"
        "اختر الخدمة التي تريدها من الأزرار بالأسفل."
    )
    bot.send_message(chat_id, text, reply_markup=build_main_menu(chat_id))


@bot.message_handler(commands=["start", "menu"])
def handle_start(message):
    welcome = (
        "مرحبًا بك في <b>Q2G</b> 👋\\n\\n"
        "أهلًا بك! يمكنك من هنا ربط رقم جيزي وإدارة جلسة حسابك "
        "واستخدام خدمة الهدية.\\n"
        "⚠️ استخدم رقمك الشخصي فقط، ولا تشارك رمز OTP مع أي شخص."
    )
    send_main_menu(message.chat.id, welcome)


@bot.callback_query_handler(func=lambda call: call.data == "main_menu")
def handle_main_menu(call):
    bot.answer_callback_query(call.id)
    send_main_menu(call.message.chat.id)


def send_account_info(chat_id, refresh=False):
    session = sessions.get(chat_id)
    keyboard = InlineKeyboardMarkup(row_width=1)
    if not session:
        details = "لا توجد جلسة متصلة حاليًا. اضغط «تفعيل الهدية» لإدخال رقمك والتحقق منه."
    else:
        phone = hide_phone_number(session["msisdn"])
        details = f"📱 <b>رقم جيزي:</b> <code>{phone}</code>\n🔐 <b>حالة الحساب:</b> 🟢 متصل\n\n"
        if refresh:
            bot.send_chat_action(chat_id, "typing")
            details += format_djezzy_balance(
                get_djezzy_balance(session["access_token"], session["msisdn"])
            )
        else:
            details += "اضغط «تحديث الرصيد» لجلب الرصيد المالي وباقات الإنترنت."
        keyboard.add(InlineKeyboardButton("🔄 تحديث الرصيد", callback_data="account_refresh"))
    keyboard.add(InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="main_menu"))
    bot.send_message(chat_id, "👤 <b>حسابي</b>\n\n" + details, reply_markup=keyboard)


@bot.callback_query_handler(func=lambda call: call.data == "account_info")
def handle_account_info(call):
    bot.answer_callback_query(call.id)
    send_account_info(call.message.chat.id)


@bot.callback_query_handler(func=lambda call: call.data == "account_refresh")
def handle_account_refresh(call):
    bot.answer_callback_query(call.id, "جارٍ تحديث الرصيد...")
    send_account_info(call.message.chat.id, refresh=True)


@bot.callback_query_handler(func=lambda call: call.data == "help_info")
def handle_help_info(call):
    bot.answer_callback_query(call.id)
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="main_menu"))
    bot.send_message(
        call.message.chat.id,
        "ℹ️ <b>المساعدة</b>\\n\\n"
        "• ربط رقم جيزي: أدخل رقمك بصيغة 07XXXXXXXX.\\n"
        "• التحقق: أدخل رمز OTP الذي يصلك من جيزي بنفسك.\\n"
        "• تفعيل الهدية: يتطلب ربط الرقم والتحقق أولًا.\\n"
        "• /menu: عرض القائمة الرئيسية.\\n"
        "• /logout: إنهاء الجلسة.\\n\\n"
        "لا تشارك رمز OTP أو بيانات حسابك مع أي شخص.",
        reply_markup=keyboard,
    )


@bot.callback_query_handler(func=lambda call: call.data == "logout_session")
def handle_logout_session(call):
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    sessions.pop(chat_id, None)
    pending_otp.pop(chat_id, None)
    otp_attempts.pop(chat_id, None)
    send_main_menu(chat_id, "تم إنهاء الجلسة وحذف رمز الوصول من ذاكرة التشغيل.\\nيمكنك ربط رقم آخر من القائمة.")


@bot.callback_query_handler(func=lambda call: call.data == "send_number")
def handle_send_number(call):
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    bot.send_message(
        chat_id,
        "أرسل رقم جيزي بصيغة 07XXXXXXXX (10 أرقام):",
    )
    bot.register_next_step_handler_by_chat_id(chat_id, handle_phone_number)


def handle_phone_number(message):
    chat_id = message.chat.id
    msisdn = normalize_phone_number(message.text)

    if not msisdn:
        bot.send_message(
            chat_id,
            "⚠️ الرقم غير صالح. أرسل رقمًا يبدأ بـ 07 ويتكون من 10 أرقام.",
        )
        return

    now = time.time()
    previous = last_otp_sent.get(chat_id, 0)
    remaining = OTP_RESEND_COOLDOWN - (now - previous)

    if remaining > 0:
        bot.send_message(
            chat_id,
            f"انتظر {int(remaining) + 1} ثانية قبل طلب رمز جديد.",
        )
        return

    bot.send_message(chat_id, "جارٍ طلب رمز التحقق من جيزي...")
    if send_otp(msisdn):
        last_otp_sent[chat_id] = time.time()
        pending_otp[chat_id] = msisdn
        otp_attempts[chat_id] = 0
        bot.send_message(
            chat_id,
            "إذا قبلت جيزي الطلب، ستصلك رسالة OTP. أرسل الرمز هنا.\n"
            "لا ترسل رمزًا يخص رقم شخص آخر.",
        )
        bot.register_next_step_handler_by_chat_id(
            chat_id,
            lambda msg: handle_otp(msg, msisdn),
        )
    else:
        bot.send_message(
            chat_id,
            "⚠️ لم يؤكد خادم جيزي إرسال الرمز. تحقق من الرقم وحاول لاحقًا.",
        )


def handle_otp(message, msisdn):
    chat_id = message.chat.id
    otp = (message.text or "").strip()

    if not re.fullmatch(r"\d{4,8}", otp):
        bot.send_message(chat_id, "أرسل رمز OTP بالأرقام فقط.")
        bot.register_next_step_handler_by_chat_id(
            chat_id,
            lambda msg: handle_otp(msg, msisdn),
        )
        return

    attempts = otp_attempts.get(chat_id, 0)
    if attempts >= MAX_OTP_ATTEMPTS:
        pending_otp.pop(chat_id, None)
        otp_attempts.pop(chat_id, None)
        bot.send_message(chat_id, "تم إيقاف المحاولات. ابدأ من جديد باستخدام /start.")
        return

    otp_attempts[chat_id] = attempts + 1
    bot.send_message(chat_id, "جارٍ التحقق من الرمز...")

    tokens = verify_otp(msisdn, otp)
    if not tokens:
        if otp_attempts[chat_id] < MAX_OTP_ATTEMPTS:
            bot.send_message(chat_id, "❌ لم يتم التحقق من الرمز. حاول مرة أخرى.")
            bot.register_next_step_handler_by_chat_id(
                chat_id,
                lambda msg: handle_otp(msg, msisdn),
            )
        else:
            pending_otp.pop(chat_id, None)
            otp_attempts.pop(chat_id, None)
            bot.send_message(chat_id, "انتهت المحاولات. ابدأ من جديد باستخدام /start.")
        return

    access_token = tokens.get("access_token")
    if not access_token:
        bot.send_message(chat_id, "لم يُرجع خادم جيزي رمز وصول صالحًا.")
        return

    sessions[chat_id] = {
        "msisdn": msisdn,
        "access_token": access_token,
        "username": message.from_user.username,
    }

    # Save only non-secret account metadata and cooldown information.
    user_data = load_user_data()
    user_data[str(chat_id)] = {
        "username": message.from_user.username,
        "telegram_id": chat_id,
        "msisdn": msisdn,
        "last_applied": user_data.get(str(chat_id), {}).get("last_applied"),
    }
    save_user_data(user_data)

    pending_otp.pop(chat_id, None)
    otp_attempts.pop(chat_id, None)

    send_main_menu(
        chat_id,
        "✅ تم ربط رقم جيزي والتحقق بنجاح.\\n\\n"
        "يمكنك الآن اختيار الخدمة من القائمة الرئيسية."
    )


@bot.callback_query_handler(func=lambda call: call.data == "walkwingift")
def handle_walkwingift(call):
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    session = sessions.get(chat_id)

    if not session:
        bot.send_message(
            chat_id,
            "📱 أرسل رقم جيزي بصيغة 07XXXXXXXX (10 أرقام) للبدء بتفعيل الهدية:"
        )
        bot.register_next_step_handler_by_chat_id(chat_id, handle_phone_number)
        return

    user_data = load_user_data()
    saved = user_data.get(str(chat_id), {})
    last_applied = saved.get("last_applied")

    if last_applied:
        try:
            last_time = datetime.fromisoformat(last_applied)
        except (TypeError, ValueError):
            last_time = None

        if last_time and datetime.now() - last_time < GIFT_COOLDOWN:
            remaining = GIFT_COOLDOWN - (datetime.now() - last_time)
            hours = max(0, int(remaining.total_seconds() // 3600))
            minutes = max(0, int((remaining.total_seconds() % 3600) // 60))
            bot.send_message(
                chat_id,
                f"⚠️ يجب الانتظار قبل المحاولة التالية. الوقت المتبقي تقريبًا: "
                f"{hours} ساعة و{minutes} دقيقة.",
            )
            return

    bot.send_message(chat_id, "جارٍ إرسال طلب تفعيل الهدية إلى جيزي...")
    success, result_message = apply_gift(
        session["msisdn"],
        session["access_token"],
    )

    if success:
        user_data = load_user_data()
        user_data.setdefault(str(chat_id), {})
        user_data[str(chat_id)]["last_applied"] = datetime.now().isoformat()
        save_user_data(user_data)

        username = session.get("username") or "غير محدد"
        bot.send_message(
            chat_id,
            "🎉 " + result_message + "\n\n"
            "تفاصيل الحساب:\n"
            f"الرقم: {hide_phone_number(session['msisdn'])}\n"
            f"المستخدم: @{username}",
        )
    else:
        bot.send_message(chat_id, "⚠️ " + result_message)


@bot.message_handler(commands=["logout"])
def handle_logout(message):
    chat_id = message.chat.id
    sessions.pop(chat_id, None)
    pending_otp.pop(chat_id, None)
    otp_attempts.pop(chat_id, None)
    send_main_menu(
        chat_id,
        "تم إنهاء الجلسة وحذف رمز الوصول من ذاكرة التشغيل.\\nيمكنك ربط رقم آخر من القائمة."
    )


# -------------------- Start --------------------

if __name__ == "__main__":
    logger.info("Q2G Djezzy bot is starting")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
