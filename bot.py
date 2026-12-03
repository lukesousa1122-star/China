from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import stripe

load_dotenv()  # Optional: values in .env / Railway Variables override the defaults below.

# ======================= PUT YOUR KEYS AND IDS HERE =======================
# Keep this file PRIVATE. Never post it publicly or commit real keys to GitHub.
BOT_TOKEN = "PASTE_YOUR_DISCORD_BOT_TOKEN_HERE"
STRIPE_KEY = "PASTE_YOUR_STRIPE_SECRET_KEY_HERE"
STRIPE_WEBHOOK = "PASTE_YOUR_STRIPE_WEBHOOK_SECRET_HERE"
PUBLIC_URL = "https://YOUR-PUBLIC-HTTPS-DOMAIN"  # Stripe webhook host / success URL
SERVER_ID = ""                 # Optional: Discord server ID for faster command sync
SUPPORT_ROLE = ""              # Optional: support staff role ID
TICKET_CATEGORY = ""           # Optional: category ID for ticket channels
PRICE_1 = "999"                # Minor units: 999 = €9.99
PRICE_2 = "4999"               # Minor units: 4999 = €49.99
PRICE_3 = "9999"               # Minor units: 9999 = €99.99
CURRENCY = "eur"
INITIAL_STOCK = "5000"
# ===========================================================================

# Railway/Replit environment variables take priority; inline values are fallback.
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", BOT_TOKEN).strip()
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", STRIPE_KEY).strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", STRIPE_WEBHOOK).strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", PUBLIC_URL).rstrip("/")
SHOP_CURRENCY = os.getenv("SHOP_CURRENCY", CURRENCY).lower()
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/shop.sqlite3")
WEBHOOK_HOST = os.getenv("WEBHOOK_HOST", "0.0.0.0")
WEBHOOK_PORT = int(os.getenv("PORT", os.getenv("WEBHOOK_PORT", "8080")))
GUILD_ID = os.getenv("GUILD_ID", SERVER_ID).strip()
SUPPORT_ROLE_ID = int(os.getenv("SUPPORT_ROLE_ID", SUPPORT_ROLE or "0") or "0")
TICKET_CATEGORY_ID = int(os.getenv("TICKET_CATEGORY_ID", TICKET_CATEGORY or "0") or "0")

PRODUCTS = {
    "tweaks_1": {"name": "Tweaks 1", "duration": "1 Month", "days": 30,
                 "price": int(os.getenv("PRICE_TWEAKS_1", PRICE_1)),
                 "description": "GALXY TWEAKS access for 1 month."},
    "tweaks_2": {"name": "Tweaks 2", "duration": "1 Year", "days": 365,
                 "price": int(os.getenv("PRICE_TWEAKS_2", PRICE_2)),
                 "description": "GALXY TWEAKS access for 1 year."},
    "tweaks_3": {"name": "Tweaks 3", "duration": "Lifetime", "days": None,
                 "price": int(os.getenv("PRICE_TWEAKS_3", PRICE_3)),
                 "description": "Lifetime GALXY TWEAKS access."},
}
STARTING_STOCK = int(os.getenv("STARTING_STOCK", INITIAL_STOCK))
if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("galxy-shop")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with self.connect() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS inventory(product_id TEXT PRIMARY KEY, stock INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS checkouts(session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                product_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT UNIQUE,
                user_id TEXT NOT NULL, product_id TEXT NOT NULL, license_key TEXT NOT NULL,
                expires_at TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tickets(channel_id TEXT PRIMARY KEY, opener_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL);
            """)
            for pid in PRODUCTS:
                con.execute("INSERT OR IGNORE INTO inventory VALUES(?,?)", (pid, STARTING_STOCK))

    def connect(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def stock(self):
        with self.connect() as con:
            return {r["product_id"]: r["stock"] for r in con.execute("SELECT * FROM inventory")}

    def reserve(self, pid):
        with self.connect() as con:
            return con.execute("UPDATE inventory SET stock=stock-1 WHERE product_id=? AND stock>0",
                               (pid,)).rowcount == 1

    def restore(self, pid):
        with self.connect() as con:
            con.execute("UPDATE inventory SET stock=stock+1 WHERE product_id=?", (pid,))

    def add_stock(self, pid, amount):
        with self.connect() as con:
            con.execute("UPDATE inventory SET stock=stock+? WHERE product_id=?", (amount, pid))

    def save_checkout(self, sid, uid, pid):
        with self.connect() as con:
            con.execute("INSERT INTO checkouts VALUES(?,?,?,?,?)", (sid, uid, pid, "pending", now_iso()))

    def checkout(self, sid):
        with self.connect() as con:
            return con.execute("SELECT * FROM checkouts WHERE session_id=?", (sid,)).fetchone()

    def expire_checkout(self, sid):
        with self.connect() as con:
            row = con.execute("SELECT product_id,status FROM checkouts WHERE session_id=?", (sid,)).fetchone()
            if row and row["status"] == "pending":
                con.execute("UPDATE checkouts SET status='expired' WHERE session_id=?", (sid,))
                con.execute("UPDATE inventory SET stock=stock+1 WHERE product_id=?", (row["product_id"],))

    def complete(self, sid):
        with self.connect() as con:
            old = con.execute("SELECT * FROM orders WHERE session_id=?", (sid,)).fetchone()
            if old:
                return dict(old), False
            checkout = con.execute("SELECT * FROM checkouts WHERE session_id=?", (sid,)).fetchone()
            if not checkout:
                raise ValueError("Unknown checkout session")
            p = PRODUCTS[checkout["product_id"]]
            key = "GALXY-" + "-".join(secrets.token_hex(3).upper() for _ in range(3))
            expiry = None if p["days"] is None else (
                datetime.now(timezone.utc) + timedelta(days=p["days"])).isoformat()
            con.execute("INSERT INTO orders(session_id,user_id,product_id,license_key,expires_at,created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (sid, checkout["user_id"], checkout["product_id"], key, expiry, now_iso()))
            con.execute("UPDATE checkouts SET status='paid' WHERE session_id=?", (sid,))
            row = con.execute("SELECT * FROM orders WHERE session_id=?", (sid,)).fetchone()
            return dict(row), True

    def orders_for(self, uid):
        with self.connect() as con:
            return con.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10",
                               (uid,)).fetchall()

    def create_ticket(self, channel_id, opener_id):
        with self.connect() as con:
            con.execute("INSERT OR REPLACE INTO tickets VALUES(?,?,?,?)",
                        (str(channel_id), str(opener_id), "open", now_iso()))

    def get_ticket(self, channel_id):
        with self.connect() as con:
            return con.execute("SELECT * FROM tickets WHERE channel_id=?", (str(channel_id),)).fetchone()

    def close_ticket(self, channel_id):
        with self.connect() as con:
            con.execute("UPDATE tickets SET status='closed' WHERE channel_id=?", (str(channel_id),))


db = Database(DATABASE_PATH)
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def is_admin(interaction):
    return bool(interaction.guild and interaction.user.guild_permissions.manage_guild)


def money(amount):
    return f"{amount / 100:.2f} {SHOP_CURRENCY.upper()}"


async def make_checkout(interaction, product_id):
    if not STRIPE_SECRET_KEY:
        await interaction.response.send_message("Shop payments are not configured yet.", ephemeral=True)
        return
    product = PRODUCTS[product_id]
    if not await asyncio.to_thread(db.reserve, product_id):
        await interaction.response.send_message("This plan is out of stock.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        session = await asyncio.to_thread(
            stripe.checkout.Session.create,
            mode="payment",
            payment_method_types=["card"],
            line_items=[{"price_data": {"currency": SHOP_CURRENCY,
                "product_data": {"name": f"GALXY {product['name']}",
                                 "description": product["description"]},
                "unit_amount": product["price"]}, "quantity": 1}],
            metadata={"discord_user_id": str(interaction.user.id), "product_id": product_id},
            success_url=f"{PUBLIC_BASE_URL}/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{PUBLIC_BASE_URL}/cancel",
            expires_at=int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp()))
        await asyncio.to_thread(db.save_checkout, session.id, str(interaction.user.id), product_id)
        await interaction.followup.send(
            f"Checkout for **{product['name']}** is ready.\n[Pay securely]({session.url})\n"
            "Stock is reserved for 30 minutes and restored if checkout expires.", ephemeral=True)
    except Exception:
        log.exception("Stripe checkout creation failed")
        await asyncio.to_thread(db.restore, product_id)
        await interaction.followup.send("Checkout could not be created. No payment was taken.", ephemeral=True)


class BuyButton(discord.ui.Button):
    def __init__(self, pid):
        p = PRODUCTS[pid]
        super().__init__(label=f"{p['name']} • {p['duration']}", style=discord.ButtonStyle.primary,
                         custom_id=f"galxy:buy:{pid}")
        self.pid = pid

    async def callback(self, interaction):
        await make_checkout(interaction, self.pid)


class ShopView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for pid in PRODUCTS:
            self.add_item(BuyButton(pid))


def shop_embed():
    stock = db.stock()
    embed = discord.Embed(title="👑 GALXY TWEAKS SHOP",
        description="Select a plan below. Your license is delivered by DM after payment is confirmed.",
        color=0x9B4DFF)
    for pid, p in PRODUCTS.items():
        embed.add_field(name=f"⚡ {p['name']} | {p['duration']}",
            value=f"{p['description']}\n**Price:** {money(p['price'])}\n**Stock:** {stock.get(pid, 0):,}",
            inline=False)
    embed.set_image(url="attachment://shop_banner.jpeg")
    embed.set_footer(text="Secure checkout • GALXY TWEAKS")
    return embed


async def send_shop_panel(channel):
    file = discord.File("assets/shop_banner.jpeg", filename="shop_banner.jpeg")
    await channel.send(embed=shop_embed(), view=ShopView(), file=file)


# ----------------------------- Ticket support -----------------------------

class CloseTicketButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Close ticket", emoji="🔒", style=discord.ButtonStyle.danger,
                         custom_id="galxy:ticket:close")

    async def callback(self, interaction):
        row = await asyncio.to_thread(db.get_ticket, interaction.channel_id)
        if not row or row["status"] != "open":
            await interaction.response.send_message("This ticket is already closed.", ephemeral=True)
            return
        is_opener = str(interaction.user.id) == row["opener_id"]
        is_staff = bool(SUPPORT_ROLE_ID and any(r.id == SUPPORT_ROLE_ID for r in interaction.user.roles))
        is_admin_user = interaction.user.guild_permissions.manage_channels
        if not (is_opener or is_staff or is_admin_user):
            await interaction.response.send_message("Only the ticket creator or support staff can close this ticket.",
                                                    ephemeral=True)
            return
        await interaction.response.defer()
        await asyncio.to_thread(db.close_ticket, interaction.channel_id)
        await interaction.channel.send("🔒 Ticket closed. This channel will be deleted in 10 seconds.")
        await asyncio.sleep(10)
        try:
            await interaction.channel.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.HTTPException:
            log.exception("Could not delete closed ticket channel")


class TicketControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(CloseTicketButton())


class OpenTicketButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Open a support ticket", emoji="🎫",
                         style=discord.ButtonStyle.primary, custom_id="galxy:ticket:open")

    async def callback(self, interaction):
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("Use this button inside the server.", ephemeral=True)
            return
        # Avoid multiple open tickets from the same member.
        for channel in guild.text_channels:
            row = await asyncio.to_thread(db.get_ticket, channel.id)
            if row and row["opener_id"] == str(interaction.user.id) and row["status"] == "open":
                await interaction.response.send_message(
                    f"You already have an open ticket: {channel.mention}", ephemeral=True)
                return

        category = guild.get_channel(TICKET_CATEGORY_ID) if TICKET_CATEGORY_ID else None
        support_role = guild.get_role(SUPPORT_ROLE_ID) if SUPPORT_ROLE_ID else None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                           read_message_history=True, attach_files=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  read_message_history=True, manage_channels=True),
        }
        if support_role:
            overwrites[support_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                                   read_message_history=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{interaction.user.name}".lower().replace(" ", "-")[:90],
                category=category, overwrites=overwrites,
                topic=f"Support ticket opened by {interaction.user} ({interaction.user.id})")
            await asyncio.to_thread(db.create_ticket, channel.id, interaction.user.id)
            embed = discord.Embed(title="🎫 GALXY Support",
                description=f"Welcome {interaction.user.mention}! Please describe the issue and include any useful details.",
                color=0x9B4DFF)
            embed.set_image(url="attachment://ticket_banner.jpeg")
            embed.set_footer(text="GALXY TWEAKS • Support")
            file = discord.File("assets/ticket_banner.jpeg", filename="ticket_banner.jpeg")
            await channel.send(content=f"{interaction.user.mention}" + (f" {support_role.mention}" if support_role else ""),
                               embed=embed, view=TicketControls(), file=file)
            await interaction.followup.send(f"Your ticket has been created: {channel.mention}", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("I need Manage Channels and permission to view/send messages.", ephemeral=True)
        except Exception:
            log.exception("Ticket creation failed")
            await interaction.followup.send("I couldn't create the ticket. Check the bot's permissions.", ephemeral=True)


class TicketPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(OpenTicketButton())


async def send_ticket_panel(channel):
    embed = discord.Embed(title="🎫 GALXY TICKETS",
        description="Need help with a purchase, your license, or setup? Open a private support ticket and our team will assist you.",
        color=0x8B45FF)
    embed.set_image(url="attachment://ticket_banner.jpeg")
    embed.set_footer(text="GALXY TWEAKS • Support Center")
    file = discord.File("assets/ticket_banner.jpeg", filename="ticket_banner.jpeg")
    await channel.send(embed=embed, view=TicketPanel(), file=file)


# ----------------------------- Slash commands -----------------------------

@bot.tree.command(name="setup_shop", description="Post the GALXY TWEAKS shop panel.")
async def setup_shop(interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
        return
    await interaction.response.defer()
    await send_shop_panel(interaction.channel)
    await interaction.followup.send("Shop panel posted.", ephemeral=True)


@bot.tree.command(name="setup_ticket", description="Post the GALXY support ticket panel.")
async def setup_ticket(interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
        return
    await interaction.response.defer()
    await send_ticket_panel(interaction.channel)
    await interaction.followup.send("Ticket panel posted.", ephemeral=True)


@bot.tree.command(name="stock", description="Show current stock for all plans.")
async def stock(interaction):
    embed = shop_embed()
    embed.set_image(url=None)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="my_orders", description="View your purchased GALXY licenses.")
async def my_orders(interaction):
    rows = await asyncio.to_thread(db.orders_for, str(interaction.user.id))
    if not rows:
        await interaction.response.send_message("No completed orders found.", ephemeral=True)
        return
    embed = discord.Embed(title="Your GALXY licenses", color=0x9B4DFF)
    for row in rows:
        product = PRODUCTS[row["product_id"]]
        expiry = "Never (lifetime)" if not row["expires_at"] else row["expires_at"][:10]
        embed.add_field(name=f"{product['name']} • {product['duration']}",
                        value=f"License: `{row['license_key']}`\nExpires: **{expiry}**", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="restock", description="Add stock to a product (admin only).")
@app_commands.choices(plan=[
    app_commands.Choice(name="Tweaks 1 • 1 Month", value="tweaks_1"),
    app_commands.Choice(name="Tweaks 2 • 1 Year", value="tweaks_2"),
    app_commands.Choice(name="Tweaks 3 • Lifetime", value="tweaks_3")])
async def restock(interaction, plan: app_commands.Choice[str], amount: app_commands.Range[int, 1, 100000]):
    if not is_admin(interaction):
        await interaction.response.send_message("Admin only.", ephemeral=True)
        return
    await asyncio.to_thread(db.add_stock, plan.value, amount)
    await interaction.response.send_message(f"Added {amount:,} units to {PRODUCTS[plan.value]['name']}.",
                                             ephemeral=True)


@bot.tree.command(name="shop_refresh", description="Post a refreshed shop panel.")
async def shop_refresh(interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("Admin only.", ephemeral=True)
        return
    await interaction.response.defer()
    await send_shop_panel(interaction.channel)
    await interaction.followup.send("Updated shop panel posted.", ephemeral=True)


@bot.tree.command(name="ticket_add", description="Add a member to the current ticket.")
@app_commands.describe(member="Member to add to this ticket")
async def ticket_add(interaction, member: discord.Member):
    row = await asyncio.to_thread(db.get_ticket, interaction.channel_id)
    if not row or row["status"] != "open":
        await interaction.response.send_message("Use this command inside an open ticket.", ephemeral=True)
        return
    if not (interaction.user.guild_permissions.manage_channels or
            (SUPPORT_ROLE_ID and any(r.id == SUPPORT_ROLE_ID for r in interaction.user.roles))):
        await interaction.response.send_message("Support staff only.", ephemeral=True)
        return
    await interaction.channel.set_permissions(member, view_channel=True, send_messages=True,
                                               read_message_history=True, attach_files=True)
    await interaction.response.send_message(f"Added {member.mention} to this ticket.")


@bot.tree.command(name="ticket_remove", description="Remove a member from the current ticket.")
@app_commands.describe(member="Member to remove from this ticket")
async def ticket_remove(interaction, member: discord.Member):
    row = await asyncio.to_thread(db.get_ticket, interaction.channel_id)
    if not row or row["status"] != "open":
        await interaction.response.send_message("Use this command inside an open ticket.", ephemeral=True)
        return
    if not (interaction.user.guild_permissions.manage_channels or
            (SUPPORT_ROLE_ID and any(r.id == SUPPORT_ROLE_ID for r in interaction.user.roles))):
        await interaction.response.send_message("Support staff only.", ephemeral=True)
        return
    await interaction.channel.set_permissions(member, overwrite=None)
    await interaction.response.send_message(f"Removed {member.mention} from this ticket.")


@bot.tree.command(name="close", description="Close the current support ticket.")
async def close_ticket_command(interaction):
    row = await asyncio.to_thread(db.get_ticket, interaction.channel_id)
    if not row or row["status"] != "open":
        await interaction.response.send_message("This is not an open ticket.", ephemeral=True)
        return
    is_opener = row["opener_id"] == str(interaction.user.id)
    is_staff = interaction.user.guild_permissions.manage_channels or (
        SUPPORT_ROLE_ID and any(r.id == SUPPORT_ROLE_ID for r in interaction.user.roles))
    if not (is_opener or is_staff):
        await interaction.response.send_message("Only the ticket creator or support staff can close it.",
                                                ephemeral=True)
        return
    await interaction.response.send_message("Closing ticket in 10 seconds...")
    await asyncio.to_thread(db.close_ticket, interaction.channel_id)
    await asyncio.sleep(10)
    await interaction.channel.delete(reason=f"Ticket closed by {interaction.user}")


# ----------------------------- Stripe webhook -----------------------------

async def stripe_webhook(request):
    payload = await request.read()
    signature = request.headers.get("Stripe-Signature", "")
    if not STRIPE_WEBHOOK_SECRET:
        return aiohttp.web.Response(status=503, text="Webhook secret not configured")
    try:
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return aiohttp.web.Response(status=400, text="Invalid webhook signature")
    obj = event["data"]["object"]
    try:
        if event["type"] == "checkout.session.completed" and obj.get("payment_status") == "paid":
            order, created = await asyncio.to_thread(db.complete, obj["id"])
            if created:
                user = await bot.fetch_user(int(order["user_id"]))
                p = PRODUCTS[order["product_id"]]
                expiry = "Lifetime" if not order["expires_at"] else order["expires_at"][:10]
                try:
                    await user.send(f"👑 **Payment confirmed: GALXY TWEAKS**\nPlan: **{p['name']}** ({p['duration']})\n"
                                    f"License: `{order['license_key']}`\nExpires: **{expiry}**\n"
                                    "Keep your key private. Use `/my_orders` to view it again.")
                except discord.Forbidden:
                    log.warning("DM delivery failed for user %s", order["user_id"])
        elif event["type"] == "checkout.session.expired":
            await asyncio.to_thread(db.expire_checkout, obj["id"])
    except Exception:
        log.exception("Webhook event processing failed")
        return aiohttp.web.Response(status=500, text="Processing failed")
    return aiohttp.web.Response(text="ok")


async def start_webhook():
    app = aiohttp.web.Application()
    app.router.add_post("/stripe/webhook", stripe_webhook)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, WEBHOOK_HOST, WEBHOOK_PORT).start()
    return runner


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)
    bot.add_view(ShopView())
    bot.add_view(TicketPanel())
    bot.add_view(TicketControls())
    try:
        if GUILD_ID.isdigit():
            guild = discord.Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
        else:
            await bot.tree.sync()
        log.info("Slash commands synced")
    except Exception:
        log.exception("Slash command sync failed")


async def main():
    if not DISCORD_TOKEN:
        raise RuntimeError("Set DISCORD_TOKEN in your .env file.")
    runner = await start_webhook()
    try:
        async with bot:
            await bot.start(DISCORD_TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
