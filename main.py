import logging
from telegram.ext import Application
from config import settings
from services.strategy_lab import register_lab,start_http,stop_http
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
def build_application():
    settings.validate()
    app=Application.builder().token(settings.telegram_bot_token).post_init(start_http).post_shutdown(stop_http).build()
    register_lab(app)
    return app
if __name__=="__main__":
    build_application().run_polling(allowed_updates=["message"],drop_pending_updates=True)
