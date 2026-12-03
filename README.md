# GALXY TWEAKS Discord Shop + Support Bot

## Files
- `bot.py` — Discord bot, shop, Stripe checkout/webhook, private support tickets.
- `requirements.txt` — Python dependencies.
- `assets/shop_banner.jpeg` — supplied GALXY shop artwork.
- `assets/ticket_banner.jpeg` — supplied GALXY ticket artwork.
- `.env.example` — optional environment-variable template.

## Put your keys in the script
Open `bot.py` and edit the clearly marked block near the top: `PUT YOUR KEYS AND IDS HERE`. Paste your Discord bot token, Stripe secret key, Stripe webhook signing secret, and optional server/support-role/category IDs into the matching quoted values.

**Security:** keep the project private. Never send the script with real keys to anyone and never commit real keys to a public GitHub repository. For Railway, it is safer to use Railway Variables instead; environment variables override the inline values. If a token is exposed, reset it in the Discord Developer Portal immediately.

## Run
Python 3.10+ recommended. Install dependencies with `pip install -r requirements.txt`, then run `python bot.py`.

Invite the bot with `bot` and `applications.commands` scopes. Grant View Channels, Send Messages, Embed Links, Attach Files, Read Message History, and Manage Channels.

## Discord commands included
`/setup_shop`, `/setup_ticket`, `/stock`, `/my_orders`, `/restock`, `/shop_refresh`, `/ticket_add`, `/ticket_remove`, and `/close`.

## Initial products
- Tweaks 1 — 1 month — stock starts at 5,000.
- Tweaks 2 — 1 year — stock starts at 5,000.
- Tweaks 3 — lifetime — stock starts at 5,000.

Prices are example values in minor currency units: `999` means €9.99. Change them before accepting payments.

## Stripe setup required
Set up a public HTTPS endpoint ending in `/stripe/webhook` and subscribe to `checkout.session.completed` and `checkout.session.expired`. Add its signing secret to the configuration. The webhook server listens on Railway's `PORT` when supplied. Use Stripe test mode before live payments.

## Important limitations
License keys are generated after Stripe confirms payment, but this starter does not validate keys in a separate tweaks application. That requires an app-side license-validation service. Attach persistent storage for `data/shop.sqlite3` when deploying so inventory and orders survive restarts.
