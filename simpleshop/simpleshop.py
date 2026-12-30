from typing import List, Optional
import discord
from redbot.core import Config, bank, checks, commands


class SimpleShop(commands.Cog):
    """Simple guild-scoped shop with inventory, role rewards, passwords, and consumables."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9482716501, force_registration=True)
        # items schema:
        # {
        #   "Item Name": {
        #       "price": int,
        #       "role_id": Optional[int],
        #       "passwords": List[str],
        #       "consumable": bool,
        #       "use_message": Optional[str],
        #   }
        # }
        self.config.register_guild(items={})
        # inventory schema: { "Item Name": count }, unlocked_passwords: ["secret1", ...]
        self.config.register_member(inventory={}, unlocked_passwords=[])

    @staticmethod
    def _find_item_key(items: dict, name: str) -> Optional[str]:
        target = name.strip().lower()
        return next((k for k in items if k.lower() == target), None)

    @staticmethod
    def _normalize_item(data) -> dict:
        if isinstance(data, int):
            return {
                "price": data,
                "role_id": None,
                "passwords": [],
                "consumable": False,
                "use_message": None,
            }
        passwords = data.get("passwords", [])
        if isinstance(passwords, str):
            passwords = [passwords] if passwords else []
        return {
            "price": data.get("price", 0),
            "role_id": data.get("role_id"),
            "passwords": passwords,
            "consumable": bool(data.get("consumable", False)),
            "use_message": data.get("use_message"),
        }

    @staticmethod
    def _is_unlocked(item_data: dict, unlocked_passwords: List[str]) -> bool:
        required = item_data.get("passwords", [])
        if not required:
            return True
        unlocked_set = {p.lower() for p in unlocked_passwords}
        return any(p.lower() in unlocked_set for p in required)

    @commands.guild_only()
    @commands.group(name="shop", invoke_without_command=True)
    async def shop(self, ctx):
        """List items available to you in the shop."""
        items = await self.config.guild(ctx.guild).items()
        unlocked = await self.config.member(ctx.author).unlocked_passwords()

        lines = []
        for name, raw in items.items():
            data = self._normalize_item(raw)
            if not self._is_unlocked(data, unlocked):
                continue
            price = data["price"]
            role_id = data["role_id"]
            role = ctx.guild.get_role(role_id) if role_id else None
            role_tag = f" *(grants @{role.name})*" if role else ""
            consumable_tag = " *(consumable)*" if data["consumable"] else ""
            lock_tag = " 🔓" if data["passwords"] else ""
            lines.append(f"**{name}**{lock_tag} — {price}{role_tag}{consumable_tag}")

        if not lines:
            return await ctx.send("The shop is empty.")

        await ctx.send("\n".join(lines))

    @commands.guild_only()
    @shop.command(name="unlock")
    async def shop_unlock(self, ctx, *, password: str):
        """Enter a secret password to reveal hidden shop items."""
        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass

        attempt = password.strip()
        if not attempt:
            return await ctx.send(f"{ctx.author.mention}, please provide a password.")

        items = await self.config.guild(ctx.guild).items()
        matched_items = []
        canonical_pw = None

        for name, raw in items.items():
            data = self._normalize_item(raw)
            for pw in data["passwords"]:
                if pw.lower() == attempt.lower():
                    matched_items.append(name)
                    canonical_pw = pw.lower()
                    break

        if not matched_items:
            return await ctx.send(f"{ctx.author.mention}, invalid shop password.")

        async with self.config.member(ctx.author).unlocked_passwords() as unlocked:
            if canonical_pw not in {p.lower() for p in unlocked}:
                unlocked.append(canonical_pw)

        unlocked_list = ", ".join(f"**{item}**" for item in matched_items)
        await ctx.send(
            f"{ctx.author.mention} unlocked {len(matched_items)} hidden item(s): {unlocked_list}!"
        )

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="admin")
    async def shop_admin(self, ctx):
        """Admin view: List all shop items including hidden items, passwords, and flags."""
        items = await self.config.guild(ctx.guild).items()
        if not items:
            return await ctx.send("The shop is empty.")

        lines = []
        for name, raw in items.items():
            data = self._normalize_item(raw)
            price = data["price"]
            role = ctx.guild.get_role(data["role_id"]) if data["role_id"] else None
            role_tag = f" *(grants @{role.name})*" if role else ""
            cons_tag = " | Consumable" if data["consumable"] else ""
            pw_list = data["passwords"]
            pw_tag = f" | 🔒 Passwords: `{', '.join(pw_list)}`" if pw_list else " | Public"
            lines.append(f"**{name}** — {price}{role_tag}{cons_tag}{pw_tag}")

        await ctx.send("\n".join(lines))

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="add")
    async def shop_add(self, ctx, price: int, role: Optional[discord.Role], *, name: str):
        """Add or overwrite a shop item. Role is optional.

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
                "passwords": [],
                "consumable": False,
                "use_message": None,
            }

        role_msg = f" (grants **{role.name}**)" if role else ""
        await ctx.send(f"Saved **{key}** for {price}{role_msg}.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.group(name="edit", invoke_without_command=True)
    async def shop_edit(self, ctx):
        """Edit an existing shop item's price, role, name, password(s), or consumable settings."""
        await ctx.send_help(ctx.command)

    @shop_edit.command(name="price")
    async def shop_edit_price(self, ctx, price: int, *, name: str):
        """Change the price of an existing shop item.

        Example: !shop edit price 500 VIP Membership
        """
        if price <= 0:
            return await ctx.send("Price must be greater than 0.")

        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            data = self._normalize_item(items[match])
            old_price = data["price"]
            data["price"] = price
            items[match] = data

        await ctx.send(f"Updated **{match}** price: {old_price} → **{price}**.")

    @shop_edit.command(name="role")
    async def shop_edit_role(self, ctx, role: Optional[discord.Role], *, name: str):
        """Set or clear the role reward on an existing shop item.

        Examples:
        !shop edit role @VIP VIP Membership
        !shop edit role none VIP Membership
        """
        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            data = self._normalize_item(items[match])
            data["role_id"] = role.id if role else None
            items[match] = data

        if role:
            await ctx.send(f"Updated **{match}** to grant **{role.name}**.")
        else:
            await ctx.send(f"Cleared role reward from **{match}**.")

    @shop_edit.command(name="name")
    async def shop_edit_name(self, ctx, old_name: str, *, new_name: str):
        """Rename an existing shop item (use quotes if old_name has spaces).

        Example: !shop edit name "VIP Membership" Platinum Pass
        """
        new_key = new_name.strip()
        if not new_key:
            return await ctx.send("New name cannot be empty.")

        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, old_name)
            if not match:
                return await ctx.send("Item not found.")
            if match.lower() != new_key.lower() and self._find_item_key(items, new_key):
                return await ctx.send(f"An item named **{new_key}** already exists.")
            items[new_key] = items.pop(match)

        await ctx.send(f"Renamed **{match}** → **{new_key}**.")

    @shop_edit.command(name="password", aliases=["pw"])
    async def shop_edit_password(self, ctx, password: str, *, name: str):
        """Set password(s) to hide an item, or use 'none' to make it public again.

        Examples:
        !shop edit password dragonSecret Secret Sword
        !shop edit password "code1, code2" Secret Sword
        !shop edit password none Secret Sword
        """
        raw_pw = password.strip()
        if raw_pw.lower() in ("none", "clear", "off"):
            pw_list = []
        else:
            pw_list = [p.strip() for p in raw_pw.split(",") if p.strip()]

        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            data = self._normalize_item(items[match])
            data["passwords"] = pw_list
            items[match] = data

        if pw_list:
            await ctx.send(
                f"🔒 **{match}** is now hidden behind password(s): `{', '.join(pw_list)}`"
            )
        else:
            await ctx.send(f"🔓 **{match}** is now public in the shop.")

    @shop_edit.command(name="consumable")
    async def shop_edit_consumable(self, ctx, consumable: bool, *, name: str):
        """Set whether an item can be consumed with !use (true/false).

        Example: !shop edit consumable true Health Potion
        """
        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            data = self._normalize_item(items[match])
            data["consumable"] = consumable
            items[match] = data

        state = "now **consumable** via `!use`" if consumable else "**no longer consumable**"
        await ctx.send(f"**{match}** is {state}.")

    @shop_edit.command(name="usemsg")
    async def shop_edit_usemsg(self, ctx, message: str, *, name: str):
        """Set a custom message shown when a user consumes the item (use 'none' to reset).

        Wrap the message in quotes if it contains spaces.
        Example: !shop edit usemsg "You chugged the potion and restored 50 HP!" Health Potion
        """
        msg_clean = message.strip()
        new_msg = None if msg_clean.lower() in ("none", "clear", "default") else msg_clean

        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            data = self._normalize_item(items[match])
            data["use_message"] = new_msg
            items[match] = data

        if new_msg:
            await ctx.send(f"Updated **{match}** use message to: *{new_msg}*")
        else:
            await ctx.send(f"Reset **{match}** use message to default.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @shop.command(name="remove")
    async def shop_remove(self, ctx, *, name: str):
        """Remove a shop item."""
        async with self.config.guild(ctx.guild).items() as items:
            match = self._find_item_key(items, name)
            if not match:
                return await ctx.send("Item not found.")
            del items[match]
        await ctx.send(f"Removed **{match}**.")

    @commands.guild_only()
    @shop.command(name="buy")
    async def shop_buy(self, ctx, *, name: str):
        """Buy an item using Red bank credits."""
        items = await self.config.guild(ctx.guild).items()
        match = self._find_item_key(items, name)
        if not match:
            return await ctx.send("Item not found.")

        data = self._normalize_item(items[match])
        unlocked = await self.config.member(ctx.author).unlocked_passwords()

        if not self._is_unlocked(data, unlocked):
            return await ctx.send("Item not found.")

        price = data["price"]
        role_id = data["role_id"]
        role = ctx.guild.get_role(role_id) if role_id else None

        if role and role in ctx.author.roles:
            return await ctx.send(f"You already have the **{role.name}** role!")

        try:
            await bank.withdraw_credits(ctx.author, price)
        except ValueError:
            return await ctx.send(f"You don't have enough credits for **{match}** ({price}).")

        async with self.config.member(ctx.author).inventory() as inv:
            inv[match] = inv.get(match, 0) + 1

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
    @commands.command(name="use", aliases=["consume"])
    async def use_item(self, ctx, *, name: str):
        """Consume a usable item from your inventory."""
        items = await self.config.guild(ctx.guild).items()

        async with self.config.member(ctx.author).inventory() as inv:
            inv_match = self._find_item_key(inv, name)
            if not inv_match or inv[inv_match] <= 0:
                return await ctx.send(f"You don't have **{name.strip()}** in your inventory.")

            shop_match = self._find_item_key(items, inv_match)
            if not shop_match:
                return await ctx.send(f"**{inv_match}** cannot be used (no longer configured in shop).")

            data = self._normalize_item(items[shop_match])
            if not data["consumable"]:
                return await ctx.send(f"**{inv_match}** is not a consumable item.")

            remaining = inv[inv_match] - 1
            if remaining <= 0:
                del inv[inv_match]
            else:
                inv[inv_match] = remaining

        custom_msg = data["use_message"]
        if custom_msg:
            await ctx.send(f"{ctx.author.mention} used **{inv_match}**! {custom_msg} *(Remaining: {remaining})*")
        else:
            await ctx.send(f"{ctx.author.mention} used **{inv_match}**! *(Remaining: {remaining})*")

    @commands.guild_only()
    @commands.command(name="inventory", aliases=["inv"])
    async def inventory(self, ctx, member: Optional[discord.Member] = None):
        """View your inventory (or another member's)."""
        target = member or ctx.author
        inv = await self.config.member(target).inventory()
        items = await self.config.guild(ctx.guild).items()

        lines = []
        for item, qty in inv.items():
            if qty <= 0:
                continue
            shop_match = self._find_item_key(items, item)
            is_cons = self._normalize_item(items[shop_match])["consumable"] if shop_match else False
            tag = " *(consumable)*" if is_cons else ""
            lines.append(f"**{item}** ×{qty}{tag}")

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
            match = self._find_item_key(inv, key)
            if not match or inv[match] <= 0:
                return await ctx.send(f"{member.display_name} doesn't have **{key}**.")
            new_qty = inv[match] - qty
            if new_qty <= 0:
                del inv[match]
            else:
                inv[match] = new_qty
        await ctx.send(f"Removed **{qty}× {match}** from {member.mention}.")
