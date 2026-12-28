import random
import time
from typing import Dict, Tuple
import discord
from redbot.core import Config, bank, checks, commands


class ActivityPay(commands.Cog):
    """Grant Red bank credits for chat activity."""

    def __init__(self, bot):
        self.bot = bot
        # In-memory cooldown tracker: {(guild_id, user_id): last_reward_timestamp}
        self._cooldowns: Dict[Tuple[int, int], float] = {}
        self.config = Config.get_conf(self, identifier=9482716503, force_registration=True)
        self.config.register_guild(
            enabled=True,
            min_amount=5,
            max_amount=15,
            cooldown=60,
            min_length=5,
            ignored_channels=[],
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot:
            return

        # Ignore bot command invocations
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return

        settings = await self.config.guild(message.guild).all()
        if not settings["enabled"]:
            return

        if message.channel.id in settings["ignored_channels"]:
            return

        if len(message.content.strip()) < settings["min_length"]:
            return

        now = time.monotonic()
        key = (message.guild.id, message.author.id)
        last = self._cooldowns.get(key, 0.0)
        if now - last < settings["cooldown"]:
            return

        self._cooldowns[key] = now
        amount = random.randint(settings["min_amount"], settings["max_amount"])
        if amount > 0:
            await bank.deposit_credits(message.author, amount)

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @commands.group(name="activityset", invoke_without_command=True)
    async def activityset(self, ctx):
        """View or configure chat activity currency rewards."""
        s = await self.config.guild(ctx.guild).all()
        ignored = ", ".join(f"<#{cid}>" for cid in s["ignored_channels"]) or "None"
        await ctx.send(
            f"**ActivityPay Settings:**\n"
            f"• **Enabled:** {s['enabled']}\n"
            f"• **Payout range:** {s['min_amount']} – {s['max_amount']} credits\n"
            f"• **Cooldown:** {s['cooldown']}s per user\n"
            f"• **Min message length:** {s['min_length']} chars\n"
            f"• **Ignored channels:** {ignored}"
        )

    @activityset.command(name="toggle")
    async def activityset_toggle(self, ctx, enabled: bool):
        """Enable or disable activity rewards (true/false)."""
        await self.config.guild(ctx.guild).enabled.set(enabled)
        await ctx.send(f"Activity rewards set to **{enabled}**.")

    @activityset.command(name="payout")
    async def activityset_payout(self, ctx, min_amount: int, max_amount: int):
        """Set min and max credits earned per qualifying message."""
        if min_amount < 0 or max_amount < min_amount:
            return await ctx.send("Invalid range. Ensure `0 <= min_amount <= max_amount`.")
        await self.config.guild(ctx.guild).min_amount.set(min_amount)
        await self.config.guild(ctx.guild).max_amount.set(max_amount)
        await ctx.send(f"Payout range set to **{min_amount}** – **{max_amount}** credits.")

    @activityset.command(name="cooldown")
    async def activityset_cooldown(self, ctx, seconds: int):
        """Set cooldown in seconds between payouts per user."""
        if seconds < 0:
            return await ctx.send("Cooldown cannot be negative.")
        await self.config.guild(ctx.guild).cooldown.set(seconds)
        await ctx.send(f"Cooldown set to **{seconds}s**.")

    @activityset.command(name="minlength")
    async def activityset_minlength(self, ctx, chars: int):
        """Set minimum character length required for a message to earn credits."""
        if chars < 0:
            return await ctx.send("Minimum length cannot be negative.")
        await self.config.guild(ctx.guild).min_length.set(chars)
        await ctx.send(f"Minimum message length set to **{chars}** characters.")

    @activityset.command(name="ignore")
    async def activityset_ignore(self, ctx, channel: discord.TextChannel):
        """Toggle ignoring a channel (e.g. bot-spam channels)."""
        async with self.config.guild(ctx.guild).ignored_channels() as ignored:
            if channel.id in ignored:
                ignored.remove(channel.id)
                state = "removed from"
            else:
                ignored.append(channel.id)
                state = "added to"
        await ctx.send(f"{channel.mention} {state} ignored channels.")