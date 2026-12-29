import asyncio
import os
import re
from datetime import datetime, timezone

import aiohttp
import discord
from discord import app_commands
from aiohttp import web
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = int(os.environ["GUILD_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
ALERT_CHANNEL_ID = int(os.getenv("ALERT_CHANNEL_ID") or 0)  # optional
ROBLOX_COOKIE = os.getenv("ROBLOX_COOKIE") or ""  # optional, but usually required
ALERT_ROLE_ID = int(os.getenv("ALERT_ROLE_ID") or 1498861262438662174)  # role pinged on every alert
INTERVAL = int(os.getenv("INTERVAL_SECONDS") or 60)

COLOR = 0x212121  # dark gray (2171169)

"""
"Database" = the channel itself.
Each tracked player has ONE bot message with "UID 123" in the footer.
On startup, the bot reads the channel and rebuilds the list.
Deleting the message = removing the player from the tracker.
"""
tracked: dict[str, dict] = {}  # userId -> {message_id, name, display}
last_state: dict[str, str] = {}  # userId -> "type:placeId" (for alerts)


# ───────────────────────── Roblox API ─────────────────────────


class Roblox:
    def __init__(self, cookie: str):
        self.cookie = cookie
        self.csrf = ""
        self.session: aiohttp.ClientSession | None = None

    async def start(self):
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())

    async def request(self, method: str, url: str, body: dict | None = None):
        for _ in range(2):
            headers = {}
            if self.cookie:
                headers["Cookie"] = f".ROBLOSECURITY={self.cookie}"
            if self.csrf:
                headers["x-csrf-token"] = self.csrf
            async with self.session.request(method, url, json=body, headers=headers) as r:
                if r.status == 403 and r.headers.get("x-csrf-token"):
                    self.csrf = r.headers["x-csrf-token"]
                    continue  # retry with the token
                if r.status != 200:
                    raise RuntimeError(f"Roblox {r.status} at {url}")
                return await r.json()
        raise RuntimeError("Roblox CSRF failure")

    async def find_user(self, username: str):
        r = await self.request(
            "POST",
            "https://users.roblox.com/v1/usernames/users",
            {"usernames": [username], "excludeBannedUsers": True},
        )
        return r["data"][0] if r.get("data") else None  # {id, name, displayName}


rbx = Roblox(ROBLOX_COOKIE)


# ───────────────────────── Embeds ─────────────────────────

STATUS = {
    0: "OFFLINE",
    1: "ONLINE",
    2: "IN GAME",
    3: "ROBLOX STUDIO",
}


def parse_iso(value: str) -> datetime | None:
    try:
        value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def status_text(p: dict | None) -> str:
    p = p or {}
    t = p.get("userPresenceType", 0)
    if t == 2:
        return f"IN GAME({p.get('lastLocation') or 'UNKNOWN'})"
    return STATUS.get(t, "OFFLINE")


def player_text(info: dict) -> str:
    name = info.get("name") or "?"
    display = info.get("display") or name
    return f"{display}(@{name})"


def build_embed(uid: str, info: dict, p: dict | None, avatar: str | None, alert: bool = False):
    """Returns (embed, view). The view holds the Join server button (or None)."""
    p = p or {}
    lines = [
        f"— PLAYER: {player_text(info)}",
        f"— TARGET ID: {uid}",
        f"— STATUS: {status_text(p)}",
    ]

    description = "```\n" + "\n".join(lines) + "```\n"

    # last seen (only when offline). Discord timestamps don't render inside code
    # blocks, so it goes right below it; it shows in the viewer's own timezone.
    if p.get("userPresenceType", 0) == 0 and p.get("lastOnline"):
        dt = parse_iso(p["lastOnline"])
        if dt:
            description += f"Last seen <t:{int(dt.timestamp())}:R>"

    # embed timestamp = date/time in the VIEWER's own timezone (automatic)
    embed = discord.Embed(
        color=COLOR,
        description=description,
        timestamp=datetime.now(timezone.utc),
    )
    if not alert:  # the UID in the footer is how the tracker message is found on restart
        embed.set_footer(text=f"UID {uid}")
    if avatar:
        embed.set_thumbnail(url=avatar)

    view = None
    if p.get("userPresenceType") == 2:
        place, job, root = p.get("placeId"), p.get("gameId"), p.get("rootPlaceId")
        url = label = None
        if place and job:
            url = f"https://www.roblox.com/games/start?placeId={place}&gameInstanceId={job}"
            label = "Join server"
        elif root or place:
            url = f"https://www.roblox.com/games/{root or place}"
            label = "Game page"
        if url:
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url)
            )
    return embed, view


# ───────────────────────── Bot ─────────────────────────


class TrackerBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await rbx.start()
        await start_web()
        self_ping.start()
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        await load_state()
        cycle.change_interval(seconds=INTERVAL)
        cycle.start()


bot = TrackerBot()
update_lock = asyncio.Lock()


async def load_state():
    channel = await bot.fetch_channel(CHANNEL_ID)
    async for m in channel.history(limit=None):
        if m.author.id != bot.user.id or not m.embeds:
            continue
        text = m.embeds[0].footer.text or ""
        match = re.search(r"UID (\d+)", text)
        if match:
            tracked[match.group(1)] = {"message_id": m.id}
    print(f"[TRACKER] {len(tracked)} target(s) loaded from channel.")


async def update_all():
    if update_lock.locked() or not tracked:
        return
    async with update_lock:
        try:
            ids = list(tracked.keys())

            # names (only fetch what is not cached yet)
            missing = [i for i in ids if not tracked[i].get("name")]
            if missing:
                r = await rbx.request(
                    "POST",
                    "https://users.roblox.com/v1/users",
                    {"userIds": [int(i) for i in missing], "excludeBannedUsers": False},
                )
                for u in r["data"]:
                    if str(u["id"]) in tracked:
                        tracked[str(u["id"])].update(name=u["name"], display=u["displayName"])

            # presence + avatars in batch (1 request each, regardless of player count)
            pres, thumbs = await asyncio.gather(
                rbx.request(
                    "POST",
                    "https://presence.roblox.com/v1/presence/users",
                    {"userIds": [int(i) for i in ids]},
                ),
                rbx.request(
                    "GET",
                    "https://thumbnails.roblox.com/v1/users/avatar-headshot"
                    f"?userIds={','.join(ids)}&size=150x150&format=Png&isCircular=false",
                ),
            )
            pmap = {str(p["userId"]): p for p in pres["userPresences"]}
            amap = {str(t["targetId"]): t.get("imageUrl") for t in thumbs["data"]}

            channel = await bot.fetch_channel(CHANNEL_ID)
            alert_channel = await bot.fetch_channel(ALERT_CHANNEL_ID) if ALERT_CHANNEL_ID else None

            for uid in ids:
                info = tracked.get(uid)
                if not info:
                    continue
                p = pmap.get(uid)
                embed, view = build_embed(uid, info, p, amap.get(uid))

                try:
                    await channel.get_partial_message(info["message_id"]).edit(embed=embed, view=view)
                except discord.NotFound:
                    tracked.pop(uid, None)  # deleted message = untrack
                    continue
                except discord.HTTPException as err:
                    print("Error editing message:", err)
                    continue

                # optional alert when status changes (came online / joined a game)
                t = (p or {}).get("userPresenceType", 0)
                key = f"{t}:{(p or {}).get('placeId') or ''}"
                prev = last_state.get(uid)
                last_state[uid] = key
                if alert_channel and prev is not None and prev != key and t >= 1:
                    alert_embed, alert_view = build_embed(
                        uid, info, p, amap.get(uid), alert=True
                    )
                    kwargs = {
                        "content": f"<@&{ALERT_ROLE_ID}>",
                        "embed": alert_embed,
                        "allowed_mentions": discord.AllowedMentions(
                            roles=[discord.Object(id=ALERT_ROLE_ID)]
                        ),
                    }
                    if alert_view:
                        kwargs["view"] = alert_view
                    try:
                        await alert_channel.send(**kwargs)
                    except discord.HTTPException:
                        pass
        except Exception as err:  # noqa: BLE001
            print("Cycle failed:", err)


# ───────────────────────── Web server (Render) ─────────────────────────
# Render (Web Service) requires an open HTTP port. This tiny server only
# answers "OK" for the health check and for the ping that prevents sleeping.


async def start_web():
    app = web.Application()

    async def health(_request):
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT") or 10000)).start()


@tasks.loop(minutes=10)
async def self_ping():
    url = os.getenv("RENDER_EXTERNAL_URL")  # Render sets this variable automatically
    if not url:
        return
    try:
        async with rbx.session.get(f"{url}/health") as r:
            await r.read()
    except Exception:  # noqa: BLE001
        pass


@tasks.loop(seconds=60)
async def cycle():
    await update_all()


# ───────────────────────── Commands ─────────────────────────

track = app_commands.Group(
    name="track",
    description="Manage Roblox player tracking",
    default_permissions=discord.Permissions(manage_guild=True),
    guild_only=True,
)


@track.command(name="add", description="Add a player to the tracker")
@app_commands.describe(username="Roblox username")
async def track_add(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    try:
        user = await rbx.find_user(username.strip())
        if not user:
            return await interaction.followup.send("Target not found on Roblox.")

        uid = str(user["id"])
        if uid in tracked:
            return await interaction.followup.send("Target is already being tracked.")

        channel = await bot.fetch_channel(CHANNEL_ID)
        placeholder = discord.Embed(
            description="Syncing...",
            color=COLOR,
            timestamp=datetime.now(timezone.utc),
        )
        placeholder.set_footer(text=f"UID {uid}")
        msg = await channel.send(embed=placeholder)

        tracked[uid] = {
            "message_id": msg.id,
            "name": user["name"],
            "display": user["displayName"],
        }
        asyncio.create_task(update_all())
        await interaction.followup.send(f"{user['name']} added to the tracker.")
    except Exception as err:  # noqa: BLE001
        print(err)
        await interaction.followup.send("Operation failed. Please try again.")


@track.command(name="remove", description="Remove a player from the tracker")
@app_commands.describe(username="Roblox username")
async def track_remove(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    try:
        user = await rbx.find_user(username.strip())
        uid = str(user["id"]) if user else None
        if not uid or uid not in tracked:
            return await interaction.followup.send("Target is not in the tracker.")

        info = tracked.pop(uid)
        last_state.pop(uid, None)
        channel = await bot.fetch_channel(CHANNEL_ID)
        try:
            await channel.get_partial_message(info["message_id"]).delete()
        except discord.HTTPException:
            pass
        await interaction.followup.send(f"{user['name']} removed from the tracker.")
    except Exception as err:  # noqa: BLE001
        print(err)
        await interaction.followup.send("Operation failed. Please try again.")


@track_remove.autocomplete("username")
async def remove_autocomplete(interaction: discord.Interaction, current: str):
    q = current.lower()
    names = [t["name"] for t in tracked.values() if t.get("name") and q in t["name"].lower()]
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


@track.command(name="list", description="List tracked targets")
async def track_list(interaction: discord.Interaction):
    if not tracked:
        return await interaction.response.send_message("No targets are being tracked.", ephemeral=True)
    lines = "\n".join(f"{t.get('name') or '...'} ({uid})" for uid, t in tracked.items())
    await interaction.response.send_message(
        f"Tracked targets ({len(tracked)}):\n{lines}", ephemeral=True
    )


bot.tree.add_command(track)

if __name__ == "__main__":
    bot.run(TOKEN)
