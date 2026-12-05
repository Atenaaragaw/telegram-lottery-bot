import os
import json
import logging
import asyncio
import psycopg2
import re
from datetime import datetime, timedelta
from threading import Thread
from flask import Flask
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, filters, ContextTypes
)

from config import (
    BOT_TOKEN, ADMIN_CHAT_ID, GROUP_CHAT_ID, CHANNEL_CHAT_ID,
    GROUP_INVITE_LINK, TELE_BIRR_NUMBER, DATABASE_URL
)

LISTING_FEE = int(os.environ.get("LISTING_FEE", 150))
LISTING_DURATION_DAYS = int(os.environ.get("LISTING_DURATION_DAYS", 30))
AUTO_PROMO_INTERVAL_HOURS = int(os.environ.get("AUTO_PROMO_INTERVAL_HOURS", 120))

# የውይይት ደረጃዎች (Conversation States)
(
    REG_NAME, REG_PHONE,
    LIST_TYPE, LIST_CAT, LIST_LOC, LIST_PRICE, LIST_DESC, LIST_PHOTOS,
    REQ_TYPE, REQ_LOC, REQ_BUDGET, REQ_PHONE,
    INQ_PHONE
) = range(13)

# ቦቱ እራሱ በየጊዜው የሚለጥፋቸው ማስታወቂያዎች (Auto Custom Ads)
CUSTOM_PROMO_MESSAGES = [
    (
        "🏠 **ቤት መግዛት ወይም መከራየት ይፈልጋሉ?** 🔑\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "የሚፈልጉትን የቤት ዓይነት፣ ሰፈር እና በጀት ለእኛ ብቻ ይንገሩን! የተመዘገቡ ታማኝ ወኪሎቻችን ቤቱን ፈልገው በቀጥታ ይደውሉልዎታል።\n\n"
        "👇 ከታች ያለውን ቁልፍ ተጭነው **`/request`** በማለት አሁኑኑ ይዘዙ!"
    ),
    (
        "💼 **ወኪል፣ ደላላ ወይም ባለንብረት ነዎት?** 🏢\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "የሚሸጥ ወይም የሚከራይ ቤት፣ አፓርታማ፣ ቢሮ ወይም ቦታ አለዎት? በሺዎች ለሚቆጠሩ ገዢዎች በቀላሉ ያስተዋውቁ!\n\n"
        "1️⃣ ቦቱን ከፍተው **`/register`** ብለው ይመዝገቡ\n"
        "2️⃣ **`/list`** በመጫን ንብረትዎን በፎቶ ይለጥፉ!"
    ),
    (
        "🔍 **በአዲስ አበባ የተረጋገጡ ቤቶችን በአንድ ቦታ ያግኙ!** ✨\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "ያለ ምንም ውጣ ውረድ ለሽያጭ እና ለኪራይ የቀረቡ ወቅታዊ ቤቶችን በፎቶ እና በዋጋ በመመልከት ቀጠሮ ይያዙ።\n\n"
        "👇 ቦቱን ከፍተው **`/browse`** የሚለውን ይጫኑ!"
    )
]

# --- 1. KEEP-ALIVE ሰርቨር ---
app = Flask('')

@app.route('/')
def home():
    return "የቤትና ንብረት ገበያ ቦት (Multi-Agent Property Bot) በስራ ላይ ነው!"

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port, use_reloader=False)

def keep_alive():
    t = Thread(target=run_flask, daemon=True)
    t.start()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- 2. ዳታቤዝ (POSTGRESQL) ---

def get_db_connection():
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL environment variable is not set.")
    return psycopg2.connect(DATABASE_URL, sslmode='require')

def execute_db(query, params=(), fetch=None):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute(query, params)
            result = None
            if fetch == "one":
                result = cur.fetchone()
            elif fetch == "all":
                result = cur.fetchall()
        conn.commit()
        return result
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"DB Error: {e}")
        raise
    finally:
        if conn:
            conn.close()

def init_db():
    try:
        execute_db('''
            CREATE TABLE IF NOT EXISTS agents (
                user_id BIGINT PRIMARY KEY,
                full_name TEXT,
                agency_name TEXT,
                phone_number TEXT,
                verified BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        execute_db('''
            CREATE TABLE IF NOT EXISTS properties (
                prop_id SERIAL PRIMARY KEY,
                agent_id BIGINT REFERENCES agents(user_id),
                listing_type TEXT,
                category TEXT,
                location TEXT,
                price TEXT,
                description TEXT,
                photo_ids TEXT,
                status TEXT DEFAULT '🟡',
                channel_msg_id BIGINT,
                group_msg_id BIGINT,
                payment_expires_at TIMESTAMP,
                listing_expires_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        execute_db('''
            CREATE TABLE IF NOT EXISTS buyer_leads (
                lead_id SERIAL PRIMARY KEY,
                buyer_id BIGINT,
                buyer_name TEXT,
                buyer_phone TEXT,
                wanted_type TEXT,
                preferred_location TEXT,
                max_budget TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        execute_db('''
            CREATE TABLE IF NOT EXISTS closed_deals (
                deal_id SERIAL PRIMARY KEY,
                prop_id INTEGER,
                agent_id BIGINT,
                listing_type TEXT,
                location TEXT,
                price TEXT,
                closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
    except Exception as e:
        logger.error(f"DB Init Error: {e}")

def db_get_agent(user_id):
    return execute_db(
        "SELECT user_id, full_name, agency_name, phone_number FROM agents WHERE user_id = %s",
        (user_id,),
        fetch="one"
    )

def db_upsert_agent(user_id, full_name, agency_name, phone):
    execute_db('''
        INSERT INTO agents (user_id, full_name, agency_name, phone_number)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET
            full_name = EXCLUDED.full_name,
            agency_name = EXCLUDED.agency_name,
            phone_number = EXCLUDED.phone_number
    ''', (user_id, full_name, agency_name, phone))

def db_create_property(agent_id, l_type, cat, loc, price, desc, photo_ids):
    pay_exp = datetime.now() + timedelta(minutes=30)
    row = execute_db('''
        INSERT INTO properties (
            agent_id, listing_type, category, location, price, description,
            photo_ids, status, payment_expires_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, '🟡', %s)
        RETURNING prop_id
    ''', (agent_id, l_type, cat, loc, price, desc, json.dumps(photo_ids), pay_exp), fetch="one")
    return row[0]

def db_get_property(prop_id):
    return execute_db('''
        SELECT p.prop_id, p.agent_id, p.listing_type, p.category, p.location,
               p.price, p.description, p.photo_ids, p.status,
               p.channel_msg_id, p.group_msg_id, a.full_name, a.agency_name, a.phone_number
        FROM properties p
        JOIN agents a ON p.agent_id = a.user_id
        WHERE p.prop_id = %s
    ''', (prop_id,), fetch="one")

def db_activate_property(prop_id, chan_msg_id, grp_msg_id):
    list_exp = datetime.now() + timedelta(days=LISTING_DURATION_DAYS)
    execute_db('''
        UPDATE properties
        SET status = '🟢', channel_msg_id = %s, group_msg_id = %s,
            payment_expires_at = NULL, listing_expires_at = %s
        WHERE prop_id = %s
    ''', (chan_msg_id, grp_msg_id, list_exp, prop_id))

def db_close_property(prop_id):
    row = execute_db(
        "SELECT agent_id, listing_type, location, price FROM properties WHERE prop_id = %s",
        (prop_id,),
        fetch="one"
    )
    if row:
        execute_db('''
            INSERT INTO closed_deals (prop_id, agent_id, listing_type, location, price)
            VALUES (%s, %s, %s, %s, %s)
        ''', (prop_id, row[0], row[1], row[2], row[3]))
        execute_db("UPDATE properties SET status = '🔴' WHERE prop_id = %s", (prop_id,))

def db_save_lead(buyer_id, buyer_name, phone, w_type, loc, budget):
    row = execute_db('''
        INSERT INTO buyer_leads (buyer_id, buyer_name, buyer_phone, wanted_type, preferred_location, max_budget)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING lead_id
    ''', (buyer_id, buyer_name, phone, w_type, loc, budget), fetch="one")
    return row[0]

def db_get_all_agents():
    rows = execute_db("SELECT user_id FROM agents WHERE verified = TRUE", fetch="all")
    return [r[0] for r in rows] if rows else []

def db_get_active_properties(l_type=None):
    if l_type:
        rows = execute_db('''
            SELECT prop_id, listing_type, category, location, price
            FROM properties
            WHERE status = '🟢' AND listing_type = %s
            ORDER BY prop_id DESC LIMIT 15
        ''', (l_type,), fetch="all")
    else:
        rows = execute_db('''
            SELECT prop_id, listing_type, category, location, price
            FROM properties
            WHERE status = '🟢'
            ORDER BY prop_id DESC LIMIT 15
        ''', fetch="all")
    return rows or []

# --- 3. የማስታወቂያ ካርድ አቀራረብ (FORMATTING) ---

def format_property_card(prop_row, is_closed=False):
    (prop_id, agent_id, l_type, cat, loc, price, desc,
     photo_ids_json, status, _, _, agent_name, agency, agent_phone) = prop_row

    badge = "🔴 **ተሽጧል / ተከራይቷል (ተዘግቷል)**" if is_closed else "🟢 **ክፍት ነው (በገበያ ላይ)**"
    header_emoji = "🏠" if l_type == "ለሽያጭ" else "🔑"

    return (
        f"{header_emoji} **{l_type} የቀረበ {cat} — {loc}**\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 **መለያ ቁጥር:** `#{prop_id}`\n"
        f"💰 **ዋጋ:** **{price}**\n"
        f"📍 **አድራሻ / ሰፈር:** {loc}\n"
        f"📝 **ዝርዝር መግለጫ:** {desc}\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏢 **አቅራቢ / ወኪል:** {agent_name} ({agency})\n"
        f"📌 **ሁኔታ:** {badge}"
    )

async def send_to_target_chats(bot, send_text_fn=None, send_photo_fn=None):
    results = {}
    for label, chat_id in [("group", GROUP_CHAT_ID), ("channel", CHANNEL_CHAT_ID)]:
        if not chat_id:
            logger.warning(f"Skipping {label} post: chat ID is not configured.")
            continue
        try:
            if send_photo_fn:
                results[label] = await send_photo_fn(chat_id)
            elif send_text_fn:
                results[label] = await send_text_fn(chat_id)
        except Exception as e:
            logger.error(f"Error posting to {label} ({chat_id}): {e}")
    return results

# --- 4. መጀመሪያ (/start) እና የንብረት ጥያቄ (DEEP LINK) ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if context.args and context.args[0].startswith("prop_"):
        try:
            prop_id = int(context.args[0].split("_")[1])
            prop = await asyncio.to_thread(db_get_property, prop_id)
            if not prop:
                await update.message.reply_text("❌ ይቅርታ፣ ይህ ንብረት አልተገኘም።")
                return ConversationHandler.END

            photos = json.loads(prop[7]) if prop[7] else []
            if photos:
                media = [InputMediaPhoto(pid) for pid in photos[:5]]
                await context.bot.send_media_group(user.id, media=media)

            card_text = format_property_card(prop, is_closed=(prop[8] == '🔴'))
            if prop[8] == '🔴':
                await update.message.reply_text(card_text, parse_mode="Markdown")
                return ConversationHandler.END

            context.user_data['inquire_prop_id'] = prop_id
            await update.message.reply_text(
                f"{card_text}\n\n"
                f"📞 **ቤቱን/ቦታውን ለማየት ወይም ወኪሉን ለማነጋገር ይፈልጋሉ?**\n"
                f"እባክዎ **የስልክ ቁጥርዎን** ይላኩ (ለምሳሌ፡ `0911223344`)፦",
                parse_mode="Markdown"
            )
            return INQ_PHONE
        except Exception as e:
            logger.error(f"Deep link error: {e}")

    welcome = (
        f"👋 **እንኳን ወደ አዲስ የቤትና ንብረት ገበያ በደህና መጡ፣ {user.first_name}!**\n\n"
        f"🏘 **ለገዢዎች እና ተከራዮች፦**\n"
        f"• `/browse` — ለሽያጭ እና ለኪራይ የቀረቡ ቤቶችን ለማየት\n"
        f"• `/request` — የሚፈልጉትን ቤት ወይም ቦታ ለማዘዝ\n\n"
        f"💼 **ለወኪሎች፣ ደላሎች እና ባለንብረቶች፦**\n"
        f"• `/register` — እንደ ወኪል ወይም ባለንብረት ለመመዝገብ\n"
        f"• `/list` — የሚሸጥ ወይም የሚከራይ ንብረት ለመለጠፍ\n\n"
        f"📢 **ዋናው ቻናል እና ግሩፕ፦** {GROUP_INVITE_LINK}"
    )
    await update.message.reply_text(welcome, parse_mode="Markdown")
    return ConversationHandler.END

async def cancel_conv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ ሂደቱ ተሰርዟል። እንደገና ለመጀመር `/start` ይጫኑ።")
    return ConversationHandler.END

async def receive_inquiry_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    phone = update.message.text.strip()
    if not re.match(r"^(09|07|\+2519|\+2517)\d{8}$", phone):
        await update.message.reply_text("⚠️ እባክዎ ትክክለኛ የኢትዮጵያ ስልክ ቁጥር ያስገቡ (ለምሳሌ፡ `0911223344`)፦", parse_mode="Markdown")
        return INQ_PHONE

    prop_id = context.user_data.get('inquire_prop_id')
    prop = await asyncio.to_thread(db_get_property, prop_id)
    user = update.effective_user

    if prop:
        agent_id = prop[1]
        agent_phone = prop[13]
        lead_msg = (
            f"🔔 **አዲስ የደንበኛ ጥያቄ (ንብረት #{prop_id})**\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏠 **ንብረት:** {prop[3]} ({prop[4]}) — {prop[5]}\n"
            f"👤 **የደንበኛ ስም:** {user.full_name}\n"
            f"📱 **የደንበኛ ስልክ:** `{phone}`\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"እባክዎ ደንበኛውን በፍጥነት ደውለው ያነጋግሩ!"
        )
        try:
            await context.bot.send_message(agent_id, lead_msg, parse_mode="Markdown")
        except Exception:
            pass
        if ADMIN_CHAT_ID and agent_id != ADMIN_CHAT_ID:
            try:
                await context.bot.send_message(ADMIN_CHAT_ID, lead_msg, parse_mode="Markdown")
            except Exception:
                pass

        await update.message.reply_text(
            f"✅ **ጥያቄዎ በተሳካ ሁኔታ ተልኳል!**\n\n"
            f"የንብረቱ አቅራቢ (**{prop[11]}**) መልእክትዎ ደርሶታል፤ በቅርቡ ይደውልልዎታል።\n"
            f"📞 የወኪሉ ቀጥታ ስልክ፡ `{agent_phone}`",
            parse_mode="Markdown"
        )
    return ConversationHandler.END

# --- 5. የወኪል ምዝገባ (/register) ---

async def register_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💼 **የወኪል / ባለንብረት ምዝገባ**\n\n"
        "እባክዎ **ሙሉ ስምዎን እና የድርጅት/ኤጀንሲ ስም** ያስገቡ (ለምሳሌ፡ `አበበ ከበደ - ቦሌ ሆምስ` ወይም ባለንብረት ከሆኑ `አበበ ከበደ - ባለንብረት`)፦",
        parse_mode="Markdown"
    )
    return REG_NAME

async def register_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['reg_name'] = update.message.text.strip()
    await update.message.reply_text("📱 አሁን **የስልክ ቁጥርዎን** ያስገቡ (ለምሳሌ፡ `0911223344`)፦", parse_mode="Markdown")
    return REG_PHONE

async def register_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    phone = update.message.text.strip()
    if not re.match(r"^(09|07|\+2519|\+2517)\d{8}$", phone):
        await update.message.reply_text("⚠️ የተሳሳተ የስልክ ቁጥር ነው። እባክዎ እንደ `0911223344` አድርገው ያስገቡ፦", parse_mode="Markdown")
        return REG_PHONE

    user = update.effective_user
    raw_name = context.user_data['reg_name']
    parts = raw_name.split("-", 1)
    full_name = parts[0].strip()
    agency = parts[1].strip() if len(parts) > 1 else "የግል ወኪል"

    await asyncio.to_thread(db_upsert_agent, user.id, full_name, agency, phone)
    await update.message.reply_text(
        f"✅ **ምዝገባዎ በተሳካ ሁኔታ ተጠናቋል!**\n\n"
        f"👤 ስም፡ {full_name}\n"
        f"🏢 ድርጅት/ሁኔታ፡ {agency}\n"
        f"📱 ስልክ፡ `{phone}`\n\n"
        f"አሁን በማንኛውም ጊዜ `/list` በመጫን ቤቶችን እና ቦታዎችን መለጠፍ ይችላሉ።",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# --- 6. ንብረት የመለጠፍ ሂደት (/list) ---

async def list_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    agent = await asyncio.to_thread(db_get_agent, user.id)
    if not agent:
        await update.message.reply_text("⚠️ ንብረት ከመለጠፍዎ በፊት እባክዎ መጀመሪያ `/register` በመጫን ይመዝገቡ።")
        return ConversationHandler.END

    kb = [[
        InlineKeyboardButton("🏠 ለሽያጭ", callback_data="ltype_ለሽያጭ"),
        InlineKeyboardButton("🔑 ለኪራይ", callback_data="ltype_ለኪራይ")
    ]]
    await update.message.reply_text(
        "📋 **አዲስ ንብረት መለጠፊያ**\n\nይህ ንብረት **ለሽያጭ** ነው ወይስ **ለኪራይ**?",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown"
    )
    return LIST_TYPE

async def list_type_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data['l_type'] = query.data.split("_")[1]

    kb = [
        [InlineKeyboardButton("🏢 አፓርታማ", callback_data="lcat_አፓርታማ"),
         InlineKeyboardButton("🏡 ቪላ / ጂ+ ቤት", callback_data="lcat_ቪላ / ጂ+ ቤት")],
        [InlineKeyboardButton("🏪 የንግድ ቤት / ቢሮ", callback_data="lcat_የንግድ ቤት / ቢሮ"),
         InlineKeyboardButton("📐 ባዶ ቦታ / መሬት", callback_data="lcat_ባዶ ቦታ")]
    ]
    await query.edit_message_text(
        f"የመረጡት፡ **{context.user_data['l_type']}**\n\nየንብረቱን **ዓይነት** ይምረጡ፦",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown"
    )
    return LIST_CAT

async def list_cat_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data['l_cat'] = query.data.split("_")[1]
    await query.edit_message_text(
        "📍 የንብረቱን **አድራሻ / ሰፈር** ያስገቡ (ለምሳሌ፡ `ቦሌ መድኃኔዓለም`፣ `ሲኤምሲ (CMC)`፣ `ሰሚት`፣ `ካዛንቺስ`)፦",
        parse_mode="Markdown"
    )
    return LIST_LOC

async def list_loc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['l_loc'] = update.message.text.strip()
    await update.message.reply_text(
        "💰 **ዋጋውን** ያስገቡ (ለምሳሌ፡ `45,000 ብር በወር` ወይም `16,500,000 ብር`)፦",
        parse_mode="Markdown"
    )
    return LIST_PRICE

async def list_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['l_price'] = update.message.text.strip()
    await update.message.reply_text(
        "📝 **የንብረቱን ዝርዝር መግለጫ** ይጻፉ (ለምሳሌ፡ `ባለ 3 መኝታ፣ 2 መታጠቢያ፣ 140 ካሬ፣ 3ኛ ፎቅ፣ ሊፍት እና ጄኔሬተር ያለው`)፦",
        parse_mode="Markdown"
    )
    return LIST_DESC

async def list_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['l_desc'] = update.message.text.strip()
    context.user_data['l_photos'] = []
    await update.message.reply_text(
        "📸 **የንብረቱን ፎቶዎች ይላኩ (ከ 1 እስከ 5 ፎቶዎች)**\n\n"
        "ፎቶዎቹን አንድ በአንድ ወይም በጋራ ይላኩ። ሲጨርሱ `/done` የሚለውን ይጫኑ/ይጻፉ።",
        parse_mode="Markdown"
    )
    return LIST_PHOTOS

async def list_receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photos = context.user_data.get('l_photos', [])
    if len(photos) >= 5:
        await update.message.reply_text("⚠️ ቢበዛ 5 ፎቶዎች ደርሰዋል። ለመጨረስ `/done` ይላኩ።")
        return LIST_PHOTOS

    file_id = update.message.photo[-1].file_id
    photos.append(file_id)
    context.user_data['l_photos'] = photos
    await update.message.reply_text(f"✅ ፎቶ {len(photos)}/5 ተመዝግቧል። ተጨማሪ ፎቶ ይላኩ ወይም ከጨረሱ `/done` ይበሉ።")
    return LIST_PHOTOS

async def list_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photos = context.user_data.get('l_photos', [])
    if not photos:
        await update.message.reply_text("⚠️ እባክዎ `/done` ከማለትዎ በፊት ቢያንስ **1 ፎቶ** ይላኩ።")
        return LIST_PHOTOS

    user = update.effective_user
    prop_id = await asyncio.to_thread(
        db_create_property,
        user.id,
        context.user_data['l_type'],
        context.user_data['l_cat'],
        context.user_data['l_loc'],
        context.user_data['l_price'],
        context.user_data['l_desc'],
        photos
    )
    context.user_data['pending_prop_id'] = prop_id

    await update.message.reply_text(
        f"⏳ **ንብረት #{prop_id} ተመዝግቧል (ማረጋገጫ በመጠባበቅ ላይ)!**\n\n"
        f"💵 **የማስታወቂያ ክፍያ:** `{LISTING_FEE} ብር` (ለ {LISTING_DURATION_DAYS} ቀናት በገበያ ላይ ይቆያል)\n"
        f"📱 **የቴሌብር ቁጥር:** `{TELE_BIRR_NUMBER}`\n\n"
        f"👉 ክፍያውን በቴሌብር ፈጽመው **የደረሰኝ ስክሪንሾት (ፎቶ)** በ 30 ደቂቃ ውስጥ እዚህ ይላኩ፤ ወዲያውኑ ቻናል ላይ ይለጠፋል!",
        parse_mode="Markdown"
    )
    return ConversationHandler.END

# --- 7. የቴሌብር ደረሰኝ መቀበያ እና የአድሚን ማጽደቂያ ---

async def handle_payment_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    prop_id = context.user_data.get('pending_prop_id')

    if not prop_id:
        await update.message.reply_text("ℹ️ ንብረት ለመለጠፍ `/list` ይጫኑ፤ ወይም ያሉ ቤቶችን ለማየት `/browse` ይጫኑ።")
        return

    prop = await asyncio.to_thread(db_get_property, prop_id)
    if not prop or prop[8] != '🟡':
        await update.message.reply_text("⚠️ ክፍያ የሚጠብቅ የተመዘገበ ንብረት የለዎትም።")
        return

    if not ADMIN_CHAT_ID:
        await update.message.reply_text("⚠️ የአስተዳዳሪ መለያ አልተዋቀረም።")
        return

    photos = json.loads(prop[7])
    if photos:
        media = [InputMediaPhoto(pid) for pid in photos[:5]]
        await context.bot.send_media_group(ADMIN_CHAT_ID, media=media)

    admin_caption = (
        f"📩 **አዲስ የንብረት ማስታወቂያ እና ክፍያ**\n"
        f"Property ID: #{prop_id}\n"
        f"ወኪል: {prop[11]} ({prop[12]})\n"
        f"ስልክ: {prop[13]}\n"
        f"ዓይነት: {prop[2]} | {prop[3]}\n"
        f"አድራሻ: {prop[4]} | ዋጋ: {prop[5]}\n"
        f"Agent User ID: {user.id}\n\n"
        f"👉 ለመልቀቅ `/approve` ወይም ውድቅ ለማድረግ `/reject` ብለው Reply ያድርጉ።"
    )

    if update.message.photo:
        await context.bot.send_photo(ADMIN_CHAT_ID, update.message.photo[-1].file_id, caption=admin_caption)
    else:
        await context.bot.send_message(ADMIN_CHAT_ID, f"{admin_caption}\n\nየደረሰኝ ጽሑፍ: {update.message.text}")

    await update.message.reply_text("✅ የክፍያ ማረጋገጫዎ ለአስተዳዳሪ ተልኳል! እንደተረጋገጠ ቻናል እና ግሩፕ ላይ ይለጠፋል።")

async def admin_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID or update.effective_user.id != ADMIN_CHAT_ID or not update.message.reply_to_message:
        return

    text = (update.message.text or "").lower()
    content = update.message.reply_to_message.caption or update.message.reply_to_message.text or ""
    if "Property ID: #" not in content:
        return

    try:
        prop_id = int(content.split("Property ID: #")[1].split("\n")[0].strip())
        agent_uid = int(content.split("Agent User ID:")[1].split("\n")[0].strip())
    except Exception as e:
        logger.error(f"Admin parse error: {e}")
        return

    prop = await asyncio.to_thread(db_get_property, prop_id)
    if not prop:
        return

    bot_info = await context.bot.get_me()

    if "/approve" in text:
        photos = json.loads(prop[7])
        card_text = format_property_card(prop, is_closed=False)
        deep_url = f"https://t.me/{bot_info.username}?start=prop_{prop_id}"
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("📸 ሁሉንም ፎቶዎች ለማየት እና ቀጠሮ ለመያዝ", url=deep_url)
        ]])

        posted = await send_to_target_chats(
            context.bot,
            send_photo_fn=lambda cid: context.bot.send_photo(
                cid, photo=photos[0], caption=card_text,
                reply_markup=markup, parse_mode="Markdown"
            )
        )
        chan_msg_id = posted["channel"].message_id if "channel" in posted else None
        grp_msg_id = posted["group"].message_id if "group" in posted else None

        await asyncio.to_thread(db_activate_property, prop_id, chan_msg_id, grp_msg_id)
        try:
            await context.bot.send_message(
                agent_uid,
                f"🎉 **ጸድቋል!** ያስገቡት ንብረት **#{prop_id}** አሁን በቻናል እና በግሩፕ ላይ በይፋ ተለጥፏል!",
                parse_mode="Markdown"
            )
        except Exception:
            pass
        await update.message.reply_text(f"✅ ንብረት #{prop_id} ጸድቆ ቻናልና ግሩፕ ላይ ተለጥፏል!")

    elif "/reject" in text:
        try:
            await context.bot.send_message(
                agent_uid,
                f"❌ ያስገቡት ንብረት **#{prop_id}** በተሳሳተ ክፍያ ወይም ባልተሟላ መረጃ ምክንያት ውድቅ ተደርጓል።",
                parse_mode="Markdown"
            )
        except Exception:
            pass
        await update.message.reply_text(f"❌ ንብረት #{prop_id} ውድቅ ተደርጓል።")

# --- 8. ገዢዎች ቤት መፈለጊያ (/browse) እና ማዘዣ (/request) ---

async def browse_properties(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = [[
        InlineKeyboardButton("🏠 ለሽያጭ", callback_data="browse_ለሽያጭ"),
        InlineKeyboardButton("🔑 ለኪራይ", callback_data="browse_ለኪራይ"),
        InlineKeyboardButton("📋 ሁሉንም አሳይ", callback_data="browse_All")
    ]]
    await update.message.reply_text(
        "🔍 **በገበያ ላይ ያሉ ንብረቶችን ይመልከቱ**\nከታች ካሉት አማራጮች አንዱን ይምረጡ፦",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown"
    )

async def browse_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    choice = query.data.split("_")[1]
    l_type = None if choice == "All" else choice
    label = "ሁሉም ንብረቶች" if choice == "All" else choice

    props = await asyncio.to_thread(db_get_active_properties, l_type)
    if not props:
        await query.edit_message_text("📭 በአሁኑ ሰዓት በዚህ ምድብ የተለጠፈ ንብረት የለም። የሚፈልጉትን ቤት ለማዘዝ `/request` ይጫኑ!")
        return

    bot_info = await context.bot.get_me()
    text = f"🏘 **በገበያ ላይ ያሉ ንብረቶች ({label})፦**\n\n"
    buttons = []
    for pid, ptype, pcat, ploc, pprice in props:
        text += f"• `#{pid}` | **{ptype}**: {pcat} — **{ploc}** (`{pprice}`)\n"
        buttons.append([InlineKeyboardButton(
            f"#{pid} ይመልከቱ — {pcat} ({ploc})",
            url=f"https://t.me/{bot_info.username}?start=prop_{pid}"
        )])

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")

async def req_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = [[
        InlineKeyboardButton("🏠 መግዛት እፈልጋለሁ", callback_data="wtype_መግዛት"),
        InlineKeyboardButton("🔑 መከራየት እፈልጋለሁ", callback_data="wtype_መከራየት")
    ]]
    await update.message.reply_text(
        "📝 **የሚፈልጉትን ቤት ወይም ቦታ ይዘዙ**\nምን ማድረግ ይፈልጋሉ?",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown"
    )
    return REQ_TYPE

async def req_type_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data['w_type'] = query.data.split("_")[1]
    await query.edit_message_text("📍 የሚፈልጉትን **ሰፈር እና የቤት ዓይነት** ይጻፉ (ለምሳሌ፡ `ቦሌ ወይም ሲኤምሲ ባለ 2 መኝታ አፓርታማ`)፦", parse_mode="Markdown")
    return REQ_LOC

async def req_loc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['w_loc'] = update.message.text.strip()
    await update.message.reply_text("💰 የያዙት **ከፍተኛ በጀት** ስንት ነው? (ለምሳሌ፡ `40,000 ብር በወር` ወይም `15 ሚሊዮን ብር`)፦", parse_mode="Markdown")
    return REQ_BUDGET

async def req_budget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['w_budget'] = update.message.text.strip()
    await update.message.reply_text("📱 ወኪሎች እንዲያገኙዎት **የስልክ ቁጥርዎን** ያስገቡ (ለምሳሌ፡ `0911223344`)፦", parse_mode="Markdown")
    return REQ_PHONE

async def req_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    phone = update.message.text.strip()
    if not re.match(r"^(09|07|\+2519|\+2517)\d{8}$", phone):
        await update.message.reply_text("⚠️ እባክዎ ትክክለኛ የኢትዮጵያ ስልክ ቁጥር ያስገቡ (ለምሳሌ፡ `0911223344`)፦", parse_mode="Markdown")
        return REQ_PHONE

    user = update.effective_user
    lead_id = await asyncio.to_thread(
        db_save_lead, user.id, user.full_name, phone,
        context.user_data['w_type'], context.user_data['w_loc'], context.user_data['w_budget']
    )

    lead_alert = (
        f"🔥 **አዲስ የደንበኛ ትዕዛዝ #{lead_id}** 🔥\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 **ፍላጎት:** {context.user_data['w_type']} — {context.user_data['w_loc']}\n"
        f"💰 **በጀት:** {context.user_data['w_budget']}\n"
        f"👤 **ደንበኛ:** {user.full_name}\n"
        f"📱 **ስልክ:** `{phone}`\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"ተመሳሳይ ቤት/ቦታ ካለዎት ለደንበኛው ይደውሉ ወይም በ `/list` ይለጥፉ!"
    )
    agents = await asyncio.to_thread(db_get_all_agents)
    recipients = set(agents + ([ADMIN_CHAT_ID] if ADMIN_CHAT_ID else []))
    for aid in recipients:
        try:
            await context.bot.send_message(aid, lead_alert, parse_mode="Markdown")
        except Exception:
            pass

    await update.message.reply_text("✅ **ትዕዛዝዎ ለሁሉም የተመዘገቡ ወኪሎች ተልኳል!** የሚፈልጉትን ቤት ያገኘ ወኪል በቅርቡ ይደውልልዎታል።")
    return ConversationHandler.END

# --- 9. አድሚን የተሸጠ/የተከራየ መዝጊያ (/sold <id>) ---

async def mark_sold(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID or update.effective_user.id != ADMIN_CHAT_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("አጠቃቀም፡ `/sold <የንብረት_ቁጥር>` (ለምሳሌ፡ `/sold 12`)", parse_mode="Markdown")
        return

    prop_id = int(context.args[0])
    prop = await asyncio.to_thread(db_get_property, prop_id)
    if not prop:
        await update.message.reply_text("❌ ይህ የንብረት ቁጥር አልተገኘም።")
        return

    await asyncio.to_thread(db_close_property, prop_id)
    closed_caption = format_property_card(prop, is_closed=True)

    try:
        if CHANNEL_CHAT_ID and prop[9]:
            await context.bot.edit_message_caption(CHANNEL_CHAT_ID, prop[9], caption=closed_caption, parse_mode="Markdown")
        if GROUP_CHAT_ID and prop[10]:
            await context.bot.edit_message_caption(GROUP_CHAT_ID, prop[10], caption=closed_caption, parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Could not edit closed captions: {e}")

    await update.message.reply_text(f"🔴 ንብረት **#{prop_id}** ተሽጧል/ተከራይቷል ተብሎ ተዘግቷል (ወደ ማህደር ገብቷል)!", parse_mode="Markdown")

# --- 10. ማስታወቂያ መልቀቂያ (/ads - ለአድሚን ብቻ) ---

async def post_ads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID or update.effective_user.id != ADMIN_CHAT_ID:
        return

    bot_info = await context.bot.get_me()
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("🤖 ቤት ለመፈለግ / ለመለጠፍ ቦቱን ይጠቀሙ", url=f"https://t.me/{bot_info.username}")
    ]])

    if update.message.photo:
        raw_caption = update.message.caption or ""
        ad_body = raw_caption.replace("/ads", "", 1).strip()
        if not ad_body:
            await update.message.reply_text("⚠️ እባክዎ ከፎቶው ጋር የማስታወቂያውን ጽሑፍ ያስገቡ (ለምሳሌ፡ `/ads የቤት ዕቃዎች ሽያጭ...`)።")
            return

        formatted_ad = (
            f"📢 **ስፖንሰር የተደረገ ማስታወቂያ (AD)** 📢\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"{ad_body}\n"
            f"━━━━━━━━━━━━━━━━━━━━━"
        )
        photo_id = update.message.photo[-1].file_id
        await send_to_target_chats(
            context.bot,
            send_photo_fn=lambda cid: context.bot.send_photo(
                cid, photo=photo_id, caption=formatted_ad, reply_markup=markup, parse_mode="Markdown"
            )
        )
        await update.message.reply_text("✅ የፎቶ ማስታወቂያው በግሩፕ እና በቻናል ላይ ተለጥፏል!")
        return

    ad_body = " ".join(context.args) if context.args else ""
    if not ad_body:
        await update.message.reply_text(
            "📢 **የ `/ads` ትዕዛዝ አጠቃቀም፦**\n\n"
            "1️⃣ **በጽሑፍ ብቻ፦** `/ads የማስታወቂያው ጽሑፍ...`\n"
            "2️⃣ **ከፎቶ ጋር፦** ፎቶ መርጠው Caption ላይ `/ads የማስታወቂያው ጽሑፍ...` ብለው ይላኩ።",
            parse_mode="Markdown"
        )
        return

    formatted_ad = (
        f"📢 **ስፖንሰር የተደረገ ማስታወቂያ (AD)** 📢\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"{ad_body}\n"
        f"━━━━━━━━━━━━━━━━━━━━━"
    )
    await send_to_target_chats(
        context.bot,
        send_text_fn=lambda cid: context.bot.send_message(
            cid, formatted_ad, reply_markup=markup, parse_mode="Markdown"
        )
    )
    await update.message.reply_text("✅ ማስታወቂያው በግሩፕ እና በቻናል ላይ ተለጥፏል!")

# --- 11. ቦቱ እራሱ በየጊዜው የሚለጥፋቸው ማስታወቂያዎች (Auto Custom Ads) ---

async def auto_promo_loop(app_bot: Application):
    await asyncio.sleep(60)
    ad_index = 0
    while True:
        try:
            bot_info = await app_bot.bot.get_me()
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("🤖 ቦቱን አሁኑኑ ይክፈቱ (Start Bot)", url=f"https://t.me/{bot_info.username}")
            ]])

            msg_text = CUSTOM_PROMO_MESSAGES[ad_index % len(CUSTOM_PROMO_MESSAGES)]
            ad_index += 1

            await send_to_target_chats(
                app_bot.bot,
                send_text_fn=lambda cid: app_bot.bot.send_message(
                    cid, msg_text, reply_markup=markup, parse_mode="Markdown"
                )
            )
            logger.info("Auto custom promo ad cycle completed.")
        except Exception as e:
            logger.error(f"Error in auto promo loop: {e}")

        await asyncio.sleep(AUTO_PROMO_INTERVAL_HOURS * 3600)

async def post_init(application: Application):
    asyncio.create_task(auto_promo_loop(application))

# --- 12. ዋና ማስነሻ (MAIN) ---

def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN is missing. Set it in Render Environment Variables.")

    init_db()
    keep_alive()
    app_bot = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    start_conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={INQ_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_inquiry_phone)]},
        fallbacks=[CommandHandler("start", start), CommandHandler("cancel", cancel_conv)],
        per_message=False
    )

    reg_conv = ConversationHandler(
        entry_points=[CommandHandler("register", register_start)],
        states={
            REG_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, register_name)],
            REG_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, register_phone)]
        },
        fallbacks=[CommandHandler("start", start), CommandHandler("cancel", cancel_conv)],
        per_message=False
    )

    list_conv = ConversationHandler(
        entry_points=[CommandHandler("list", list_start)],
        states={
            LIST_TYPE: [CallbackQueryHandler(list_type_cb, pattern="^ltype_")],
            LIST_CAT: [CallbackQueryHandler(list_cat_cb, pattern="^lcat_")],
            LIST_LOC: [MessageHandler(filters.TEXT & ~filters.COMMAND, list_loc)],
            LIST_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, list_price)],
            LIST_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, list_desc)],
            LIST_PHOTOS: [
                MessageHandler(filters.PHOTO, list_receive_photo),
                CommandHandler("done", list_done)
            ]
        },
        fallbacks=[CommandHandler("start", start), CommandHandler("cancel", cancel_conv)],
        per_message=False
    )

    req_conv = ConversationHandler(
        entry_points=[CommandHandler("request", req_start)],
        states={
            REQ_TYPE: [CallbackQueryHandler(req_type_cb, pattern="^wtype_")],
            REQ_LOC: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_loc)],
            REQ_BUDGET: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_budget)],
            REQ_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, req_phone)]
        },
        fallbacks=[CommandHandler("start", start), CommandHandler("cancel", cancel_conv)],
        per_message=False
    )

    app_bot.add_handler(start_conv)
    app_bot.add_handler(reg_conv)
    app_bot.add_handler(list_conv)
    app_bot.add_handler(req_conv)

    app_bot.add_handler(CommandHandler("browse", browse_properties))
    app_bot.add_handler(CallbackQueryHandler(browse_cb, pattern="^browse_"))
    app_bot.add_handler(CommandHandler("sold", mark_sold))
    app_bot.add_handler(CommandHandler("ads", post_ads))
    app_bot.add_handler(MessageHandler(filters.PHOTO & filters.CaptionRegex(r"^/ads") & filters.User(ADMIN_CHAT_ID), post_ads))

    app_bot.add_handler(MessageHandler(filters.REPLY & filters.User(ADMIN_CHAT_ID), admin_decision))
    app_bot.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.PHOTO | filters.TEXT) & ~filters.COMMAND, handle_payment_receipt))

    logger.info("Amharic Multi-Agent Property Marketplace Bot with /ads & Auto Promo is starting...")
    app_bot.run_polling()

if __name__ == '__main__':
    main()
