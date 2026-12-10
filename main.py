import logging
from telegram.ext import Application
from config import settings
from services.paper_trading import register_paper

logging.basicConfig(level=logging.INFO)
# Avoid logging Telegram API URLs containing the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

def build_application():
    settings.validate()
    app = Application.builder().token(settings.telegram_bot_token).build()
    register_paper(app)
    return app

def main():
    build_application().run_polling(allowed_updates=["message"], drop_pending_updates=True)

if __name__ == "__main__":
    main()
