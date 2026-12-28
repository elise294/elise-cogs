from typing import Optional
import discord
from redbot.core import Config, bank, checks, commands


class SimpleShop(commands.Cog):
    """Simple guild-scoped shop with inventory and optional role rewards."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9482716501, force_registration=True)
        # items schema: { "Item Name": {"price": int, "role_id": Optional[int]} }
        self.config.register_guild(items={})
        # inventory schema: { "Item Name": count }
        self.config.register_member(inventory={})

    @commands.guild_only()
    @commands.group(name="shop", invoke_without_command=True)
    async def shop(self, ctx):
        """List items in the shop."""
        items = await self.config.guild(ctx.guild).items()
        if not items:
            return await ctx.send("The shop is empty.")

        lines = []
        for name, data in items.items():
            # Support backwards compatibility if legacy int price existed
            if isinstance(data, int):
                price, role_id = data, None
            else:
                price = data.get("price", 0)
                role_id = data.get("role_id")

            role = ctx.guild.get_role(role_id) if role_id else None
            role_tag = f" *(grants @{role.name})*" if role else ""
            lines.append(f"**{name}** — {price}{role_tag}")

        await ctx.send("\n".join(lines))

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="add")
    async def shop_add(self, ctx, price: int, role: Optional[discord.Role], *, name: str):
        """Add or update a shop item. Role is optional.

        Examples:
        !shop add 250 Cool Hat
        !shop add 1000 @VIP VIP Membership
        """
        if price <= 0:
            return await ctx.send("Price must be greater than 0.")

        key = name.strip()
        async with self.config.guild(ctx.guild).items() as items:
            items[key] = {
                "price": price,
                "role_id": role.id if role else None,
            }

        role_msg = f" (grants **{role.name}**)" if role else ""
        await ctx.send(f"Saved **{key}** for {price}{role_msg}.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="remove")
    async def shop_remove(self, ctx, *, name: str):
        """Remove a shop item."""
        key = name.strip()
        async with self.config.guild(ctx.guild).items() as items:
            match = next((k for k in items if k.lower() == key.lower()), None)
            if not match:
                return await ctx.send("Item not found.")
            del items[match]
        await ctx.send(f"Removed **{match}**.")

    @commands.guild_only()
    @shop.command(name="buy")
    async def shop_buy(self, ctx, *, name: str):
        """Buy an item using Red bank credits."""
        items = await self.config.guild(ctx.guild).items()
        match = next((k for k in items if k.lower() == name.strip().lower()), None)
        if not match:
            return await ctx.send("Item not found.")

        data = items[match]
        price = data if isinstance(data, int) else data.get("price", 0)
        role_id = None if isinstance(data, int) else data.get("role_id")
        role = ctx.guild.get_role(role_id) if role_id else None

        if role and role in ctx.author.roles:
            return await ctx.send(f"You already have the **{role.name}** role!")

        try:
            await bank.withdraw_credits(ctx.author, price)
        except ValueError:
            return await ctx.send(f"You don't have enough credits for **{match}** ({price}).")

        # Add to user inventory
        async with self.config.member(ctx.author).inventory() as inv:
            inv[match] = inv.get(match, 0) + 1

        # Grant role if configured
        role_note = ""
        if role:
            try:
                await ctx.author.add_roles(role, reason=f"Purchased {match} from shop")
                role_note = f" and received the **{role.name}** role"
            except discord.Forbidden:
                role_note = f" *(Note: Bot lacks permission to assign **{role.name}** — contact an admin)*"
            except discord.HTTPException:
                role_note = f" *(Note: Failed to assign **{role.name}** due to an API error)*"

        await ctx.send(f"{ctx.author.mention} bought **{match}** for {price}{role_note}!")

    @commands.guild_only()
    @commands.command(name="inventory", aliases=["inv"])
    async def inventory(self, ctx, member: Optional[discord.Member] = None):
        """View your inventory (or another member's)."""
        target = member or ctx.author
        inv = await self.config.member(target).inventory()
        if not inv:
            label = "Your" if target == ctx.author else f"{target.display_name}'s"
            return await ctx.send(f"{label} inventory is empty.")

        lines = [f"**{item}** ×{qty}" for item, qty in inv.items() if qty > 0]
        if not lines:
            label = "Your" if target == ctx.author else f"{target.display_name}'s"
            return await ctx.send(f"{label} inventory is empty.")

        header = "**Your Inventory:**" if target == ctx.author else f"**{target.display_name}'s Inventory:**"
        await ctx.send(f"{header}\n" + "\n".join(lines))

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="give")
    async def shop_give(self, ctx, member: discord.Member, qty: int, *, name: str):
        """Admin command: Give items directly to a user's inventory."""
        if qty <= 0:
            return await ctx.send("Quantity must be greater than 0.")
        key = name.strip()
        async with self.config.member(member).inventory() as inv:
            inv[key] = inv.get(key, 0) + qty
        await ctx.send(f"Gave **{qty}× {key}** to {member.mention}.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="take")
    async def shop_take(self, ctx, member: discord.Member, qty: int, *, name: str):
        """Admin command: Remove items from a user's inventory."""
        if qty <= 0:
            return await ctx.send("Quantity must be greater than 0.")
        key = name.strip()
        async with self.config.member(member).inventory() as inv:
            match = next((k for k in inv if k.lower() == key.lower()), None)
            if not match or inv[match] <= 0:
                return await ctx.send(f"{member.display_name} doesn't have **{key}**.")
            new_qty = inv[match] - qty
            if new_qty <= 0:
                del inv[match]
            else:
                inv[match] = new_qty
        await ctx.send(f"Removed **{qty}× {match}** from {member.mention}.")
