import os
import re
import asyncio
import requests as _requests
import discord
from discord.ext import commands, tasks
from discord import app_commands
from datetime import datetime

RADIO_STREAM_URL = "https://stream.nextmedia.si/proxy/frajer_1?mp=/frajer?uid=frjweb;"
RADIO_STREAM_FALLBACK = "https://stream2.nextmedia.si/hls/frj/128k/frj-128.m3u8"
RADIO_NAME = "Radio Frajer"
RECONNECT_DELAY = 10

# Try multiple opus paths (Nix, Ubuntu/Debian, generic)
if not discord.opus.is_loaded():
    for _opus_path in ["libopus.so.0", "libopus.so", "/usr/lib/x86_64-linux-gnu/libopus.so.0", "/usr/lib/aarch64-linux-gnu/libopus.so.0"]:
        try:
            discord.opus.load_opus(_opus_path)
            print(f"[opus] Loaded from {_opus_path}")
            break
        except Exception:
            continue
    if not discord.opus.is_loaded():
        print("Warning: could not load opus — voice may not work")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# guild_id -> voice_channel_id  (guilds that should be playing)
active_radio: dict[int, int] = {}

# guild_id -> {'message': discord.Message, 'text_channel': discord.TextChannel}
player_messages: dict[int, dict] = {}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn"
}

# ── ICY metadata ──────────────────────────────────────────────────────────────

def _fetch_icy_title_sync() -> str:
    try:
        headers = {"Icy-MetaData": "1", "User-Agent": "Mozilla/5.0"}
        r = _requests.get(RADIO_STREAM_URL, headers=headers, stream=True, timeout=8)
        metaint = int(r.headers.get("icy-metaint", 0))
        if metaint == 0:
            return "Unknown"
        buf = b""
        for chunk in r.iter_content(1024):
            buf += chunk
            if len(buf) >= metaint + 256:
                break
        r.close()
        meta_len = buf[metaint] * 16
        if meta_len == 0:
            return "Unknown"
        meta = buf[metaint + 1: metaint + 1 + meta_len].decode("utf-8", "ignore").rstrip("\x00")
        m = re.search(r"StreamTitle='([^']*)'", meta)
        return m.group(1).strip() if m else "Unknown"
    except Exception as e:
        print(f"[icy] {e}")
        return "Unknown"

async def get_now_playing() -> str:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _fetch_icy_title_sync)

# ── Player embed & view ───────────────────────────────────────────────────────

def _player_embed(song: str, vc: discord.VoiceChannel, is_paused: bool = False) -> discord.Embed:
    status = "⏸ Paused" if is_paused else "🔴 Live"
    embed = discord.Embed(
        title="📻 Radio Frajer",
        color=discord.Color.greyple() if is_paused else discord.Color.red(),
    )
    embed.add_field(name="🎵 Now Playing", value=f"```{song}```", inline=False)
    embed.add_field(name="📡 Status", value=status, inline=True)
    embed.add_field(name="🔊 Channel", value=vc.name, inline=True)
    embed.set_footer(text=f"Updated: {datetime.utcnow().strftime('%H:%M:%S')} UTC  •  Auto-reconnects if stream drops")
    return embed

def _stopped_embed() -> discord.Embed:
    embed = discord.Embed(
        title="📻 Radio Frajer",
        description="⏹ Radio stopped.",
        color=discord.Color.dark_grey(),
    )
    embed.set_footer(text="Use !radio to start again")
    return embed

class RadioPlayerView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    @discord.ui.button(label="⏸  Pause", style=discord.ButtonStyle.secondary, custom_id="radio_pause")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = bot.get_guild(self.guild_id)
        vc = guild.voice_client if guild else None
        if vc and vc.is_playing():
            vc.pause()
            button.label = "▶  Resume"
            button.style = discord.ButtonStyle.success
            await interaction.response.edit_message(view=self)
        elif vc and vc.is_paused():
            vc.resume()
            button.label = "⏸  Pause"
            button.style = discord.ButtonStyle.secondary
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @discord.ui.button(label="⏹  Stop", style=discord.ButtonStyle.danger, custom_id="radio_stop")
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = bot.get_guild(self.guild_id)
        active_radio.pop(self.guild_id, None)
        vc = guild.voice_client if guild else None
        if vc and vc.is_connected():
            vc.stop()
            await vc.disconnect()
        # Update the player message to stopped state, disable all buttons
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(embed=_stopped_embed(), view=self)
        player_messages.pop(self.guild_id, None)

    @discord.ui.button(label="🔄  Refresh", style=discord.ButtonStyle.primary, custom_id="radio_refresh")
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await _update_player(self.guild_id)

async def _update_player(guild_id: int):
    """Fetch current song and edit the player message."""
    info = player_messages.get(guild_id)
    if not info:
        return
    guild = bot.get_guild(guild_id)
    if not guild:
        return
    vc = guild.voice_client
    if not vc or not vc.is_connected():
        return
    song = await get_now_playing()
    is_paused = vc.is_paused() if vc else False
    embed = _player_embed(song, vc.channel, is_paused)
    try:
        await info["message"].edit(embed=embed)
    except discord.NotFound:
        player_messages.pop(guild_id, None)
    except Exception as e:
        print(f"[player] edit failed: {e}")

async def _send_player(channel: discord.TextChannel, vc: discord.VoiceChannel, guild_id: int):
    """Send (or replace) the player message in the given channel."""
    song = await get_now_playing()
    embed = _player_embed(song, vc)
    view = RadioPlayerView(guild_id)

    old = player_messages.get(guild_id)
    if old:
        try:
            await old["message"].delete()
        except Exception:
            pass

    msg = await channel.send(embed=embed, view=view)
    player_messages[guild_id] = {"message": msg, "text_channel": channel}

# ── Background tasks ─────────────────────────────────────────────────────────

@tasks.loop(seconds=20)
async def now_playing_updater():
    """Refresh the Now Playing embed every 20 seconds."""
    for guild_id in list(player_messages.keys()):
        await _update_player(guild_id)

@tasks.loop(seconds=15)
async def radio_watchdog():
    """Re-join and restart if stream stops unexpectedly."""
    for guild_id, channel_id in list(active_radio.items()):
        guild = bot.get_guild(guild_id)
        if not guild:
            continue
        vc = guild.voice_client
        if vc and vc.is_connected() and (vc.is_playing() or vc.is_paused()):
            continue
        channel = guild.get_channel(channel_id)
        if not channel:
            active_radio.pop(guild_id, None)
            continue
        print(f"[watchdog] Stream stopped in {guild.name}, reconnecting in {RECONNECT_DELAY}s...")
        await asyncio.sleep(RECONNECT_DELAY)
        try:
            if vc and vc.is_connected():
                _start_stream(vc)
            else:
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                vc = await channel.connect()
                _start_stream(vc)
            print(f"[watchdog] Reconnected in {guild.name}")
        except Exception as e:
            print(f"[watchdog] Reconnect failed: {e}")

@now_playing_updater.before_loop
@radio_watchdog.before_loop
async def _before_loops():
    await bot.wait_until_ready()

# ── Core playback ─────────────────────────────────────────────────────────────

def _start_stream(vc: discord.VoiceClient):
    if vc.is_playing():
        vc.stop()
    src = discord.FFmpegPCMAudio(RADIO_STREAM_URL, **FFMPEG_OPTIONS)
    vc.play(src)
    print(f"[radio] Streaming in {vc.channel.name} ({vc.guild.name})")

# ── Events ────────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    await bot.change_presence(activity=discord.Activity(
        type=discord.ActivityType.listening, name=RADIO_NAME
    ))
    radio_watchdog.start()
    now_playing_updater.start()
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash command(s)")
    except Exception as e:
        print(f"Failed to sync commands: {e}")

@bot.event
async def on_member_join(member: discord.Member):
    ch = member.guild.system_channel
    if ch:
        await ch.send(f"Welcome to the server, {member.mention}! 🎉")

@bot.event
async def on_message(message: discord.Message):
    if message.author == bot.user:
        return
    await bot.process_commands(message)

# ── Prefix commands ───────────────────────────────────────────────────────────

@bot.command(name="radio")
async def radio(ctx: commands.Context):
    """Join your voice channel and play Radio Frajer with a live player."""
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("You need to be in a voice channel first!")
        return
    voice_channel = ctx.author.voice.channel
    vc = ctx.guild.voice_client
    if vc and vc.is_connected():
        if vc.channel != voice_channel:
            await vc.move_to(voice_channel)
    else:
        vc = await voice_channel.connect()
    _start_stream(vc)
    active_radio[ctx.guild.id] = voice_channel.id
    await _send_player(ctx.channel, voice_channel, ctx.guild.id)

@bot.command(name="stop")
async def stop(ctx: commands.Context):
    """Stop the radio and disconnect."""
    active_radio.pop(ctx.guild.id, None)
    vc = ctx.guild.voice_client
    if vc and vc.is_connected():
        vc.stop()
        await vc.disconnect()
    old = player_messages.pop(ctx.guild.id, None)
    if old:
        try:
            view = discord.ui.View()
            await old["message"].edit(embed=_stopped_embed(), view=view)
        except Exception:
            pass
    else:
        await ctx.send(embed=_stopped_embed())

@bot.command(name="pause")
async def pause(ctx: commands.Context):
    vc = ctx.guild.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("⏸️ Paused.")
    elif vc and vc.is_paused():
        vc.resume()
        await ctx.send("▶️ Resumed.")
    else:
        await ctx.send("Nothing is playing.")

@bot.command(name="resume")
async def resume(ctx: commands.Context):
    vc = ctx.guild.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("▶️ Resumed!")
    elif vc and vc.is_playing():
        await ctx.send("Already playing!")
    else:
        await ctx.send("Nothing to resume. Use `!radio` to start.")

@bot.command(name="nowplaying", aliases=["np"])
async def nowplaying(ctx: commands.Context):
    """Show what's currently playing on Radio Frajer."""
    song = await get_now_playing()
    vc = ctx.guild.voice_client
    if vc and vc.is_connected():
        embed = _player_embed(song, vc.channel, vc.is_paused())
        await ctx.send(embed=embed)
    else:
        await ctx.send(f"🎵 Now playing on Radio Frajer: **{song}**")

@bot.command(name="ping")
async def ping(ctx: commands.Context):
    await ctx.send(f"Pong! Latency: {round(bot.latency * 1000)}ms")

@bot.command(name="hello")
async def hello(ctx: commands.Context):
    await ctx.send(f"Hello, {ctx.author.mention}!")

@bot.command(name="serverinfo")
async def serverinfo(ctx: commands.Context):
    g = ctx.guild
    embed = discord.Embed(title=g.name, color=discord.Color.blurple())
    embed.set_thumbnail(url=g.icon.url if g.icon else None)
    embed.add_field(name="Owner", value=str(g.owner), inline=True)
    embed.add_field(name="Members", value=g.member_count, inline=True)
    embed.add_field(name="Channels", value=len(g.channels), inline=True)
    embed.add_field(name="Roles", value=len(g.roles), inline=True)
    embed.add_field(name="Created", value=g.created_at.strftime("%Y-%m-%d"), inline=True)
    await ctx.send(embed=embed)

@bot.command(name="userinfo")
async def userinfo(ctx: commands.Context, member: discord.Member = None):
    member = member or ctx.author
    embed = discord.Embed(title=str(member), color=member.color)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="ID", value=member.id, inline=True)
    embed.add_field(name="Joined", value=member.joined_at.strftime("%Y-%m-%d"), inline=True)
    embed.add_field(name="Created", value=member.created_at.strftime("%Y-%m-%d"), inline=True)
    roles = [r.mention for r in member.roles if r.name != "@everyone"]
    embed.add_field(name=f"Roles ({len(roles)})", value=", ".join(roles) or "None", inline=False)
    await ctx.send(embed=embed)

@bot.command(name="clear")
@commands.has_permissions(manage_messages=True)
async def clear(ctx: commands.Context, amount: int = 5):
    if amount < 1 or amount > 100:
        await ctx.send("Please specify a number between 1 and 100.")
        return
    deleted = await ctx.channel.purge(limit=amount + 1)
    msg = await ctx.send(f"Deleted {len(deleted) - 1} message(s).")
    await msg.delete(delay=3)

@bot.command(name="kick")
@commands.has_permissions(kick_members=True)
async def kick(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    await member.kick(reason=reason)
    await ctx.send(f"Kicked {member.mention}. Reason: {reason}")

@bot.command(name="ban")
@commands.has_permissions(ban_members=True)
async def ban(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    await member.ban(reason=reason)
    await ctx.send(f"Banned {member.mention}. Reason: {reason}")

# ── Slash commands ────────────────────────────────────────────────────────────

@bot.tree.command(name="radio", description="Join your voice channel and play Radio Frajer live")
async def slash_radio(interaction: discord.Interaction):
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message("You need to be in a voice channel first!", ephemeral=True)
        return
    voice_channel = interaction.user.voice.channel
    vc = interaction.guild.voice_client
    await interaction.response.defer()
    if vc and vc.is_connected():
        if vc.channel != voice_channel:
            await vc.move_to(voice_channel)
    else:
        vc = await voice_channel.connect()
    _start_stream(vc)
    active_radio[interaction.guild.id] = voice_channel.id
    song = await get_now_playing()
    embed = _player_embed(song, voice_channel)
    view = RadioPlayerView(interaction.guild.id)
    msg = await interaction.followup.send(embed=embed, view=view)
    old = player_messages.get(interaction.guild.id)
    if old:
        try:
            await old["message"].delete()
        except Exception:
            pass
    player_messages[interaction.guild.id] = {"message": msg, "text_channel": interaction.channel}

@bot.tree.command(name="stop", description="Stop the radio and disconnect from voice")
async def slash_stop(interaction: discord.Interaction):
    active_radio.pop(interaction.guild.id, None)
    vc = interaction.guild.voice_client
    if vc and vc.is_connected():
        vc.stop()
        await vc.disconnect()
    old = player_messages.pop(interaction.guild.id, None)
    if old:
        try:
            v = discord.ui.View()
            await old["message"].edit(embed=_stopped_embed(), view=v)
        except Exception:
            pass
    await interaction.response.send_message("⏹ Radio stopped.", ephemeral=True)

@bot.tree.command(name="nowplaying", description="Show what's currently playing on Radio Frajer")
async def slash_nowplaying(interaction: discord.Interaction):
    await interaction.response.defer()
    song = await get_now_playing()
    vc = interaction.guild.voice_client
    if vc and vc.is_connected():
        embed = _player_embed(song, vc.channel, vc.is_paused())
    else:
        embed = discord.Embed(title="📻 Radio Frajer", description=f"🎵 **{song}**", color=discord.Color.red())
    await interaction.followup.send(embed=embed)

@bot.tree.command(name="ping", description="Check the bot's latency")
async def slash_ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! Latency: {round(bot.latency * 1000)}ms")

@bot.tree.command(name="hello", description="Greet the bot")
async def slash_hello(interaction: discord.Interaction):
    await interaction.response.send_message(f"Hello, {interaction.user.mention}!")

@bot.tree.command(name="serverinfo", description="Display information about the server")
async def slash_serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    embed = discord.Embed(title=g.name, color=discord.Color.blurple())
    embed.set_thumbnail(url=g.icon.url if g.icon else None)
    embed.add_field(name="Owner", value=str(g.owner), inline=True)
    embed.add_field(name="Members", value=g.member_count, inline=True)
    embed.add_field(name="Channels", value=len(g.channels), inline=True)
    embed.add_field(name="Roles", value=len(g.roles), inline=True)
    embed.add_field(name="Created", value=g.created_at.strftime("%Y-%m-%d"), inline=True)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="userinfo", description="Display information about a user")
@app_commands.describe(member="The member to look up (defaults to you)")
async def slash_userinfo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    embed = discord.Embed(title=str(member), color=member.color)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="ID", value=member.id, inline=True)
    embed.add_field(name="Joined", value=member.joined_at.strftime("%Y-%m-%d"), inline=True)
    embed.add_field(name="Created", value=member.created_at.strftime("%Y-%m-%d"), inline=True)
    roles = [r.mention for r in member.roles if r.name != "@everyone"]
    embed.add_field(name=f"Roles ({len(roles)})", value=", ".join(roles) or "None", inline=False)
    await interaction.response.send_message(embed=embed)

# ── Error handling ────────────────────────────────────────────────────────────

@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("You don't have permission to use that command.")
    elif isinstance(error, commands.MemberNotFound):
        await ctx.send("Member not found.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send(f"Invalid argument: {error}")
    elif isinstance(error, commands.CommandNotFound):
        pass
    else:
        await ctx.send(f"An error occurred: {error}")
        raise error

token = os.environ.get("DISCORD_BOT_TOKEN")
if not token:
    raise RuntimeError("DISCORD_BOT_TOKEN environment variable is not set.")

bot.run(token)
