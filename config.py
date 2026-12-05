import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN is not set in environment variables or .env")

ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "0"))
GROUP_CHAT_ID = int(os.environ.get("GROUP_CHAT_ID", "0"))
CHANNEL_CHAT_ID = int(os.environ.get("CHANNEL_CHAT_ID", "0"))

GROUP_INVITE_LINK = os.environ.get("GROUP_INVITE_LINK", "https://t.me/Addis%5FProperties%5F1")
TELE_BIRR_NUMBER = os.environ.get("TELE_BIRR_NUMBER", "")

DATABASE_URL = os.environ.get("DATABASE_URL")
