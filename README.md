# BeerGuy Trading
Private Solana paper trading bot. Clean rebuild: no BGUY/RAID tracking, community messages, rewards, group alerts, or leaderboard. No real swaps, wallet keys, or signing.

## Setup
Python 3.12. Install requirements, configure TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_ID and optionally SOLANA_RPC_URL. The Telegram bot token and admin ID can be reused. All other old environment variables are ignored, including old paper state path. The new state is trading_data/trading_v2.json by default. On Railway mount a persistent volume at /trading-data and set TRADING_DATA_DIR=/trading-data. Never commit .env. If credentials were committed in the past, rotate them; removing the file does not erase Git history.

Run python main.py. Starts paused with 50 USD virtual capital. In the admin private chat use /start or /help, /trade_start, /trade_pause, /status, /positions, /history. Pause stops entries but still manages exits. No old state is imported.

## Strategy
DexScreener latest profiles and listed Solana pairs every 45 seconds. This is not a complete Pump.fun feed. Basic liquidity, age, momentum, volume and buy/sell filters; SPL mint/freeze authority and largest token account checks. No AI model yet. Unsupported token programs and missing risk data rejected. Token accounts may include liquidity vaults and do not equal individual holders.

Simulated 5 USD per order, three open positions maximum, 2% plus 0.05 USD each side estimated costs, net stop -10%, target +20%, one-hour maximum hold when priced, halt entries at or below 40 USD estimated equity. Missing prices remain stale and can block new entries. Indicative marks are not executable quotes. Profitability not established.

## Tests
python -m pytest -q
