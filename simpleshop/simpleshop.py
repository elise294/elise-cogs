from redbot.core import Config, bank, checks, commands


class SimpleShop(commands.Cog):
    """Simple guild-scoped shop using Red's bank."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9482716501, force_registration=True)
        self.config.register_guild(items={})

    @commands.guild_only()
    @commands.group(name="shop", invoke_without_command=True)
    async def shop(self, ctx):
        """List items in the shop."""
        items = await self.config.guild(ctx.guild).items()
        if not items:
            return await ctx.send("The shop is empty.")
        lines = [f"**{name}** — {price}" for name, price in items.items()]
        await ctx.send("\n".join(lines))

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="add")
    async def shop_add(self, ctx, price: int, *, name: str):
        """Add or update a shop item."""
        if price <= 0:
            return await ctx.send("Price must be greater than 0.")
        key = name.strip()
        async with self.config.guild(ctx.guild).items() as items:
            items[key] = price
        await ctx.send(f"Saved **{key}** for {price}.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="remove")
    async def shop_remove(self, ctx, *, name: str):
        """Remove a shop item."""
        key = name.strip()
        async with self.config.guild(ctx.guild).items() as items:
            if key not in items:
                return await ctx.send("Item not found.")
            del items[key]
        await ctx.send(f"Removed **{key}**.")

    @commands.guild_only()
    @shop.command(name="buy")
    async def shop_buy(self, ctx, *, name: str):
        """Buy an item using Red bank credits."""
        items = await self.config.guild(ctx.guild).items()
        match = next((k for k in items if k.lower() == name.strip().lower()), None)
        if not match:
            return await ctx.send("Item not found.")
        price = items[match]
        try:
            await bank.withdraw_credits(ctx.author, price)
        except ValueError:
            return await ctx.send(f"You don't have enough credits for **{match}** ({price}).")
        await ctx.send(f"{ctx.author.mention} bought **{match}** for {price}!")