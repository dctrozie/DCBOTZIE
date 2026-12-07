import os
import sqlite3
import time
from threading import Thread, Lock

import discord
from discord.ext import commands, tasks
from discord import app_commands
from flask import Flask, jsonify


# ==================================================
# CONFIGURATION
# ==================================================

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "vantrex_bot.db")
STATUS_TEXT = "hello this is spammer of apex"

try:
    STATUS_CHANNEL_ID = int(os.getenv("STATUS_CHANNEL_ID", "0"))
except ValueError:
    raise RuntimeError("STATUS_CHANNEL_ID must contain numbers only.")

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing. Check Render Environment Variables."
    )

db_lock = Lock()


# ==================================================
# DATABASE
# ==================================================

def db_connect():
    return sqlite3.connect(DB_PATH, timeout=30)


def init_database():
    with db_lock:
        con = db_connect()
        try:
            cur = con.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vouches (
                    user_id TEXT PRIMARY KEY,
                    total INTEGER DEFAULT 0
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ticket_types (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS queues (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    items TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT DEFAULT 'Processing'
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            con.commit()
        finally:
            con.close()


def db_execute(query, params=()):
    with db_lock:
        con = db_connect()
        try:
            cur = con.cursor()
            cur.execute(query, params)
            con.commit()
            return cur.lastrowid
        finally:
            con.close()


def db_fetchone(query, params=()):
    with db_lock:
        con = db_connect()
        try:
            cur = con.cursor()
            cur.execute(query, params)
            return cur.fetchone()
        finally:
            con.close()


def db_fetchall(query, params=()):
    with db_lock:
        con = db_connect()
        try:
            cur = con.cursor()
            cur.execute(query, params)
            return cur.fetchall()
        finally:
            con.close()


init_database()


# ==================================================
# FLASK WEB SERVICE
# ==================================================

app = Flask(__name__)


@app.route("/")
def home():
    return jsonify({
        "status": "online",
        "bot": "VANTREX Discord Bot"
    })


@app.route("/health")
def health():
    return jsonify({"status": "healthy"}), 200


def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(
        host="0.0.0.0",
        port=port,
        use_reloader=False
    )


# ==================================================
# DISCORD BOT
# ==================================================

intents = discord.Intents.default()
intents.members = True


def is_admin(interaction: discord.Interaction):
    return (
        interaction.guild is not None
        and interaction.user.guild_permissions.administrator
    )


# Forward references to views are resolved when setup_hook runs,
# after the complete module has loaded.
class VantrexBot(commands.Bot):

    async def setup_hook(self):
        # Restore queue dropdowns after a restart.
        for queue_id, status in db_fetchall(
            "SELECT id, status FROM queues"
        ):
            self.add_view(QueueView(queue_id, status))

        # Restore ticket dropdown after a restart.
        ticket_types = db_fetchall(
            "SELECT name, description FROM ticket_types ORDER BY name"
        )
        if ticket_types:
            self.add_view(TicketView(ticket_types))

        synced = await self.tree.sync()
        print(f"Synced {len(synced)} slash commands.")


bot = VantrexBot(
    command_prefix="!",
    intents=intents
)


# ==================================================
# STATUS MESSAGE
# One message is created and then edited every 10 seconds.
# ==================================================

async def update_status_message():
    if STATUS_CHANNEL_ID == 0:
        print("STATUS_CHANNEL_ID is not configured.")
        return

    try:
        channel = bot.get_channel(STATUS_CHANNEL_ID)
        if channel is None:
            channel = await bot.fetch_channel(STATUS_CHANNEL_ID)

        saved = db_fetchone(
            "SELECT value FROM settings WHERE key = ?",
            ("status_message_id",)
        )

        message = None
        if saved:
            try:
                message = await channel.fetch_message(int(saved[0]))
            except discord.NotFound:
                message = None

        # Timestamp makes each update visible while reusing one message.
        updated_text = (
            f"{STATUS_TEXT}\n"
            f"Last updated: <t:{int(time.time())}:R>"
        )

        if message is None:
            message = await channel.send(updated_text)
            db_execute(
                """
                INSERT OR REPLACE INTO settings (key, value)
                VALUES (?, ?)
                """,
                ("status_message_id", str(message.id))
            )
            print(f"Status message created: {message.id}")
        else:
            await message.edit(content=updated_text)
            print(f"Status message updated: {message.id}")

    except discord.Forbidden:
        print(
            "Status error: bot needs View Channel, Read Message History "
            "and Send Messages permissions."
        )
    except discord.NotFound:
        print("Status channel was not found. Check STATUS_CHANNEL_ID.")
    except discord.HTTPException as error:
        print(f"Status HTTP error: {error}")
    except Exception as error:
        print(f"Status update error: {error}")


@tasks.loop(seconds=10)
async def status_loop():
    await update_status_message()


@status_loop.before_loop
async def before_status_loop():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    print(f"Bot online: {bot.user}")
    if not status_loop.is_running():
        status_loop.start()
    print("10-second status updater started.")


# ==================================================
# QUEUE SYSTEM
# ==================================================

class QueueSelect(discord.ui.Select):

    def __init__(self, queue_id, current_status):
        self.queue_id = queue_id

        options = [
            discord.SelectOption(
                label="Processing",
                value="Processing",
                description="Order is being processed"
            ),
            discord.SelectOption(
                label="Delivered",
                value="Delivered",
                description="Order has been delivered"
            )
        ]

        super().__init__(
            placeholder=f"Status: {current_status}",
            options=options,
            custom_id=f"queue_status:{queue_id}",
            disabled=(current_status == "Delivered")
        )

    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message(
                "Only administrators can update queue status.",
                ephemeral=True
            )

        record = db_fetchone(
            "SELECT status FROM queues WHERE id = ?",
            (self.queue_id,)
        )
        if not record:
            return await interaction.response.send_message(
                "Queue not found.",
                ephemeral=True
            )

        if record[0] == "Delivered":
            return await interaction.response.send_message(
                "This queue is already Delivered and locked.",
                ephemeral=True
            )

        new_status = self.values[0]
        db_execute(
            "UPDATE queues SET status = ? WHERE id = ?",
            (new_status, self.queue_id)
        )

        if not interaction.message.embeds:
            return await interaction.response.send_message(
                "Queue embed is missing. The database status was updated.",
                ephemeral=True
            )

        embed = interaction.message.embeds[0]
        embed.set_field_at(
            3,
            name="Status",
            value=new_status,
            inline=False
        )

        await interaction.response.edit_message(
            embed=embed,
            view=QueueView(self.queue_id, new_status)
        )


class QueueView(discord.ui.View):

    def __init__(self, queue_id, status):
        super().__init__(timeout=None)
        self.add_item(QueueSelect(queue_id, status))


# ==================================================
# TICKET SYSTEM
# ==================================================

class TicketSelect(discord.ui.Select):

    def __init__(self, ticket_types):
        options = [
            discord.SelectOption(
                label=name[:100],
                description=description[:100],
                value=name
            )
            for name, description in ticket_types[:25]
        ]

        super().__init__(
            placeholder="Select a ticket category",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="vantrex_ticket_select"
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message(
                "This can only be used inside a server.",
                ephemeral=True
            )

        category_name = self.values[0]
        existing = db_fetchone(
            "SELECT name FROM ticket_types WHERE name = ?",
            (category_name,)
        )
        if not existing:
            return await interaction.response.send_message(
                "This ticket category is no longer available.",
                ephemeral=True
            )

        guild = interaction.guild
        member = interaction.user

        try:
            bot_member = guild.me
            if bot_member is None:
                bot_member = await guild.fetch_member(bot.user.id)

            overwrites = {
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=False
                ),
                member: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                ),
                bot_member: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True
                )
            }

            safe_name = "".join(
                c.lower() if c.isalnum() else "-"
                for c in member.display_name
            ).strip("-") or "user"

            channel = await guild.create_text_channel(
                name=f"ticket-{safe_name[:40]}",
                overwrites=overwrites,
                topic=f"Ticket: {category_name} | User: {member.id}"
            )

            embed = discord.Embed(
                title="Ticket Created",
                description=(
                    f"Hello {member.mention}!\n\n"
                    f"**Category:** {category_name}\n\n"
                    "Please explain your concern here."
                ),
                color=discord.Color.dark_gold()
            )

            await channel.send(
                content=member.mention,
                embed=embed
            )

            await interaction.response.send_message(
                f"Your ticket has been created: {channel.mention}",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.response.send_message(
                "Bot needs Manage Channels permission.",
                ephemeral=True
            )
        except discord.HTTPException as error:
            await interaction.response.send_message(
                f"Ticket creation failed: {error}",
                ephemeral=True
            )


class TicketView(discord.ui.View):

    def __init__(self, ticket_types):
        super().__init__(timeout=None)
        if ticket_types:
            self.add_item(TicketSelect(ticket_types))


# ==================================================
# /VOUCH
# ==================================================

@bot.tree.command(
    name="vouch",
    description="Vouch for another user"
)
@app_commands.describe(user="User you want to vouch for")
async def vouch(
    interaction: discord.Interaction,
    user: discord.Member
):
    if user.id == interaction.user.id:
        return await interaction.response.send_message(
            "You cannot vouch for yourself.",
            ephemeral=True
        )

    # Repeat vouches are allowed.
    db_execute(
        """
        INSERT INTO vouches (user_id, total)
        VALUES (?, 1)
        ON CONFLICT(user_id)
        DO UPDATE SET total = total + 1
        """,
        (str(user.id),)
    )

    result = db_fetchone(
        "SELECT total FROM vouches WHERE user_id = ?",
        (str(user.id),)
    )
    total = result[0] if result else 0

    embed = discord.Embed(
        title="Vouch Successful",
        description=(
            f"{user.mention} you have **{total} vouches**!\n\n"
            "Please use `/vouch` to vouch a user."
        ),
        color=discord.Color.dark_gold()
    )
    await interaction.response.send_message(embed=embed)


# ==================================================
# /MSG
# ==================================================

@bot.tree.command(
    name="msg",
    description="Send a custom embed message"
)
@app_commands.describe(
    title="Embed title",
    description="Embed description"
)
async def msg(
    interaction: discord.Interaction,
    title: str,
    description: str
):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Administrator permission required.",
            ephemeral=True
        )

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.dark_gold()
    )

    await interaction.response.send_message(
        "Embed sent successfully.",
        ephemeral=True
    )
    await interaction.channel.send(embed=embed)


# ==================================================
# /QUEUE
# ==================================================

@bot.tree.command(
    name="queue",
    description="Create an order queue"
)
@app_commands.describe(
    user="Customer",
    items="Order items",
    amount="Order amount"
)
async def queue(
    interaction: discord.Interaction,
    user: discord.Member,
    items: str,
    amount: str
):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Administrator permission required.",
            ephemeral=True
        )

    queue_id = db_execute(
        """
        INSERT INTO queues (user_id, items, amount, status)
        VALUES (?, ?, ?, 'Processing')
        """,
        (str(user.id), items, amount)
    )

    embed = discord.Embed(
        title="Order Queue",
        color=discord.Color.dark_gold()
    )
    embed.add_field(name="Customer", value=user.mention, inline=False)
    embed.add_field(name="Items", value=items, inline=False)
    embed.add_field(name="Amount", value=amount, inline=False)
    embed.add_field(name="Status", value="Processing", inline=False)
    embed.set_footer(text=f"Queue ID: {queue_id}")

    await interaction.response.send_message(
        embed=embed,
        view=QueueView(queue_id, "Processing")
    )


# ==================================================
# /SET
# ==================================================

@bot.tree.command(
    name="set",
    description="Create or update a ticket category"
)
@app_commands.describe(
    name="Ticket category name",
    description="Ticket category description"
)
async def set_ticket(
    interaction: discord.Interaction,
    name: str,
    description: str
):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Administrator permission required.",
            ephemeral=True
        )

    name = name.strip()
    description = description.strip()

    if not name or not description:
        return await interaction.response.send_message(
            "Category name and description cannot be empty.",
            ephemeral=True
        )

    db_execute(
        """
        INSERT INTO ticket_types (name, description)
        VALUES (?, ?)
        ON CONFLICT(name)
        DO UPDATE SET description = excluded.description
        """,
        (name, description)
    )

    await interaction.response.send_message(
        f"Ticket category **{name}** saved.",
        ephemeral=True
    )


# ==================================================
# /REMOVE_SET
# ==================================================

@bot.tree.command(
    name="remove_set",
    description="Remove a ticket category"
)
@app_commands.describe(name="Ticket category to remove")
async def remove_set(
    interaction: discord.Interaction,
    name: str
):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Administrator permission required.",
            ephemeral=True
        )

    db_execute(
        "DELETE FROM ticket_types WHERE name = ?",
        (name,)
    )

    await interaction.response.send_message(
        f"Ticket category **{name}** removed.",
        ephemeral=True
    )


# ==================================================
# /SEE
# ==================================================

@bot.tree.command(
    name="see",
    description="Publish the ticket selection panel"
)
async def see(interaction: discord.Interaction):
    if not is_admin(interaction):
        return await interaction.response.send_message(
            "Administrator permission required.",
            ephemeral=True
        )

    ticket_types = db_fetchall(
        "SELECT name, description FROM ticket_types ORDER BY name"
    )

    if not ticket_types:
        return await interaction.response.send_message(
            "No ticket categories. Use `/set` first.",
            ephemeral=True
        )

    if len(ticket_types) > 25:
        return await interaction.response.send_message(
            "Discord dropdowns support up to 25 categories. "
            "Remove some categories before publishing.",
            ephemeral=True
        )

    embed = discord.Embed(
        title="VANTREX Support",
        description=(
            "Select a category below to create "
            "a private ticket."
        ),
        color=discord.Color.dark_gold()
    )

    await interaction.response.send_message(
        "Ticket panel published.",
        ephemeral=True
    )
    await interaction.channel.send(
        embed=embed,
        view=TicketView(ticket_types)
    )


# ==================================================
# /PAY
# ==================================================

@bot.tree.command(
    name="pay",
    description="Display payment methods"
)
async def pay(interaction: discord.Interaction):
    embed = discord.Embed(
        title="VANTREX Payment Methods",
        description="Available payment m
