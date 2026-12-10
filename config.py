"""Trading-only configuration. Legacy community variables are ignored."""
from dataclasses import dataclass
from pathlib import Path
import os
from dotenv import load_dotenv

load_dotenv()
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("TRADING_DATA_DIR", str(BASE_DIR / "trading_data")))

@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", os.getenv("TELEGRAM_TOKEN", ""))
    admin_telegram_id: int = int(os.getenv("ADMIN_TELEGRAM_ID") or "0")
    solana_rpc_url: str = os.getenv("SOLANA_RPC_URL", os.getenv("SOLANA_RPC", "https://api.mainnet-beta.solana.com"))

    def validate(self):
        if not self.telegram_bot_token:
            raise RuntimeError("Missing TELEGRAM_BOT_TOKEN")
        if self.admin_telegram_id <= 0:
            raise RuntimeError("Missing positive ADMIN_TELEGRAM_ID")

settings = Settings()
