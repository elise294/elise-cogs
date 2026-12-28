import asyncio
import random
from typing import List, Tuple
from redbot.core import Config, bank, checks, commands

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = [
    ("A", 11),
    ("2", 2),
    ("3", 3),
    ("4", 4),
    ("5", 5),
    ("6", 6),
    ("7", 7),
    ("8", 8),
    ("9", 9),
    ("10", 10),
    ("J", 10),
    ("Q", 10),
    ("K", 10),
]

Card = Tuple[str, str, int]


def build_deck(num_decks: int = 4) -> List[Card]:
    deck = [(rank, suit, val) for _ in range(num_decks) for suit in SUITS for rank, val in RANKS]
    random.shuffle(deck)
    return deck


def hand_value(hand: List[Card]) -> int:
    total = sum(card[2] for card in hand)
    aces = sum(1 for card in hand if card[0] == "A")
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total


def format_hand(hand: List[Card], hide_second: bool = False) -> str:
    if hide_second and len(hand) >= 2:
        return f"`{hand[0][0]}{hand[0][1]}` `??`"
    return " ".join(f"`{r}{s}`" for r, s, _ in hand)


class Blackjack(commands.Cog):
    """Text-command Blackjack using Red's bank."""

    def __init__(self, bot):
        self.bot = bot
        self.active_games = set()
        self.config = Config.get_conf(self, identifier=9482716502, force_registration=True)
        self.config.register_guild(min_bet=10, max_bet=10000, payout_multiplier=2.0)

    @commands.guild_only()
    @commands.command(name="blackjack", aliases=["bj"])
    async def blackjack(self, ctx, bet: int):
        """Play a game of Blackjack against the dealer.

        During your turn, type `hit`, `stand`, or `double` in chat.
        """
        key = (ctx.guild.id, ctx.author.id)
        if key in self.active_games:
            return await ctx.send("You already have an active Blackjack game!")

        settings = await self.config.guild(ctx.guild).all()
        min_bet = settings["min_bet"]
        max_bet = settings["max_bet"]

        if bet < min_bet or bet > max_bet:
            return await ctx.send(f"Bet must be between **{min_bet}** and **{max_bet}**.")

        try:
            await bank.withdraw_credits(ctx.author, bet)
        except ValueError:
            return await ctx.send(f"You don't have enough credits to bet **{bet}**.")

        self.active_games.add(key)
        try:
            await self._play_round(ctx, bet, settings["payout_multiplier"])
        finally:
            self.active_games.discard(key)

    async def _play_round(self, ctx, bet: int, multiplier: float):
        deck = build_deck()
        player_hand = [deck.pop(), deck.pop()]
        dealer_hand = [deck.pop(), deck.pop()]

        player_total = hand_value(player_hand)
        dealer_total = hand_value(dealer_hand)

        # Natural Blackjack check
        if player_total == 21 or dealer_total == 21:
            if player_total == 21 and dealer_total == 21:
                await bank.deposit_credits(ctx.author, bet)
                return await ctx.send(
                    f"**Both hit Blackjack — Push!**\n"
                    f"Your hand: {format_hand(player_hand)} (**21**)\n"
                    f"Dealer hand: {format_hand(dealer_hand)} (**21**)\n"
                    f"Your bet of **{bet}** was returned."
                )
            elif player_total == 21:
                winnings = int(bet * 2.5)
                await bank.deposit_credits(ctx.author, winnings)
                return await ctx.send(
                    f"**Natural Blackjack! You win {winnings}!**\n"
                    f"Your hand: {format_hand(player_hand)} (**21**)\n"
                    f"Dealer hand: {format_hand(dealer_hand)} (**{dealer_total}**)"
                )
            else:
                return await ctx.send(
                    f"**Dealer has Blackjack! You lose {bet}.**\n"
                    f"Your hand: {format_hand(player_hand)} (**{player_total}**)\n"
                    f"Dealer hand: {format_hand(dealer_hand)} (**21**)"
                )

        first_turn = True

        def check(m):
            return (
                m.author == ctx.author
                and m.channel == ctx.channel
                and m.content.strip().lower() in ("hit", "h", "stand", "s", "double", "d")
            )

        while True:
            player_total = hand_value(player_hand)
            options = "`hit`, `stand`, or `double`" if first_turn else "`hit` or `stand`"
            await ctx.send(
                f"**Blackjack ({ctx.author.display_name})** — Bet: **{bet}**\n"
                f"Your hand: {format_hand(player_hand)} (**{player_total}**)\n"
                f"Dealer shows: {format_hand(dealer_hand, hide_second=True)}\n"
                f"Type {options} (30s timeout)."
            )

            try:
                msg = await self.bot.wait_for("message", timeout=30.0, check=check)
            except asyncio.TimeoutError:
                await ctx.send(f"{ctx.author.mention} timed out and forfeited **{bet}**.")
                return

            action = msg.content.strip().lower()

            if action in ("double", "d"):
                if not first_turn:
                    await ctx.send("You can only double down on your opening hand.")
                    continue
                try:
                    await bank.withdraw_credits(ctx.author, bet)
                except ValueError:
                    await ctx.send("You don't have enough credits to double down!")
                    continue

                bet *= 2
                player_hand.append(deck.pop())
                player_total = hand_value(player_hand)
                if player_total > 21:
                    return await ctx.send(
                        f"**Bust!** You drew {format_hand([player_hand[-1]])} (**{player_total}**).\n"
                        f"You lost **{bet}**."
                    )
                break

            elif action in ("hit", "h"):
                first_turn = False
                player_hand.append(deck.pop())
                player_total = hand_value(player_hand)
                if player_total > 21:
                    return await ctx.send(
                        f"**Bust!**\n"
                        f"Your hand: {format_hand(player_hand)} (**{player_total}**)\n"
                        f"You lost **{bet}**."
                    )
                if player_total == 21:
                    break

            elif action in ("stand", "s"):
                break

        # Dealer's turn (stands on all 17s)
        while hand_value(dealer_hand) < 17:
            dealer_hand.append(deck.pop())

        player_total = hand_value(player_hand)
        dealer_total = hand_value(dealer_hand)

        summary = (
            f"Your hand: {format_hand(player_hand)} (**{player_total}**)\n"
            f"Dealer hand: {format_hand(dealer_hand)} (**{dealer_total}**)\n"
        )

        if dealer_total > 21 or player_total > dealer_total:
            payout = int(bet * multiplier)
            await bank.deposit_credits(ctx.author, payout)
            result = f"**You win {payout}!**"
        elif player_total == dealer_total:
            await bank.deposit_credits(ctx.author, bet)
            result = f"**Push!** Your bet of **{bet}** was returned."
        else:
            result = f"**Dealer wins! You lose {bet}.**"

        await ctx.send(f"{summary}{result}")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @commands.group(name="bjset")
    async def bjset(self, ctx):
        """Configure Blackjack table limits."""

    @bjset.command(name="limits")
    async def bjset_limits(self, ctx, min_bet: int, max_bet: int):
        """Set minimum and maximum bets."""
        if min_bet <= 0 or max_bet < min_bet:
            return await ctx.send("Invalid limits. Ensure `0 < min_bet <= max_bet`.")
        await self.config.guild(ctx.guild).min_bet.set(min_bet)
        await self.config.guild(ctx.guild).max_bet.set(max_bet)
        await ctx.send(f"Blackjack limits set to **{min_bet}** – **{max_bet}**.")
