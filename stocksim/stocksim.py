import asyncio
import math
import random
import time
from typing import Dict, List, Optional

from redbot.core import Config, bank, checks, commands
from redbot.core.errors import BalanceTooHigh

# Default tick length in seconds (how long one price step represents).
DEFAULT_TICK_SECONDS = 300

# Upper bound on how many ticks we simulate in one catch-up after downtime.
# Keeps a bot that was offline for a week from producing absurd prices.
MAX_CATCHUP_TICKS = 288

# Prices never fall to zero (keeps shares worth at least something, and stops
# the log-return maths from blowing up). Stocks can still fall arbitrarily low.
MIN_PRICE = 0.01

# How much history each stock keeps (for the sparkline / chart command).
HISTORY_LEN = 60

# How many recent market events are remembered per guild.
EVENT_LEN = 15

# Per-tick chance of a rare event, as a percentage (default 1%).
DEFAULT_EVENT_CHANCE = 1.0

# Broker fee, as a percentage of trade value (default 1%).
DEFAULT_FEE_PCT = 1.0

# Inflation: extra upward drift added to every stock's price per tick, in
# percent (0.02 = +0.02% per tick). It raises nominal prices and therefore the
# nominal size of trades and fees, while cash balances stay the same — so
# holding credits slowly loses purchasing power against the market.
DEFAULT_INFLATION_PCT = 0.02

SPARK = "▁▂▃▄▅▆▇█"

# Seeded on first use per guild. Tune freely, or let admins add their own
# with [p]marketset add. `drift` is the per-tick upward bias (0.0005 = +0.05%
# per tick expected); there is no mean reversion, so a stock with positive
# drift and lucky rolls can run a very long way up — and one with bad luck can
# slide a long way down.
DEFAULT_STOCKS: Dict[str, dict] = {
    "ACME": {"name": "Acme Anvils", "price": 120.0, "vol": 0.030, "drift": 0.0005},
    "GLTR": {"name": "Glittercorp", "price": 42.50, "vol": 0.045, "drift": 0.0002},
    "MOON": {"name": "Lunar Logistics", "price": 310.00, "vol": 0.055, "drift": 0.0008},
    "POT8": {"name": "Potato Farmers Union", "price": 18.75, "vol": 0.020, "drift": 0.0001},
    "VOLT": {"name": "Voltaic Motors", "price": 88.00, "vol": 0.040, "drift": 0.0003},
    "ZPCL": {"name": "Zephyr Cloud", "price": 64.20, "vol": 0.036, "drift": 0.0004},
}

# Rare events. "scope": "all" hits every listed stock, "one" hits a random
# single stock. "impact" is a range for the immediate price multiplier applied
# on top of the normal random walk.
#
# Optional fields:
#   "flavor"    list of strings; one is picked and shown as the event detail.
#               "{name}" is replaced with the company's name.
#   "drift_add" permanent change to the stock's per-tick drift.
#   "vol_mult"  permanent multiplier on the stock's volatility.
#   "weight"    relative likelihood when picking an event (default 1.0).
#               Good natural events use a lower weight so they stay rare.
EVENT_TEMPLATES = [
    # --- whole-market events -------------------------------------------------
    {"title": "Market crash", "scope": "all", "impact": (-0.30, -0.12)},
    {"title": "Broad rally", "scope": "all", "impact": (0.10, 0.25)},
    {"title": "Flash crash", "scope": "all", "impact": (-0.20, -0.08)},
    {"title": "Central bank cuts rates", "scope": "all", "impact": (0.06, 0.15)},
    # --- single-stock events -------------------------------------------------
    {"title": "Scandal", "scope": "one", "impact": (-0.45, -0.18)},
    {"title": "Takeover bid", "scope": "one", "impact": (0.15, 0.35)},
    {"title": "Factory outage", "scope": "one", "impact": (-0.25, -0.10)},
    {"title": "Buyback announced", "scope": "one", "impact": (0.05, 0.15)},
    # --- inventions ----------------------------------------------------------
    {
        "title": "Company invents something big",
        "scope": "one",
        "impact": (0.30, 1.00),
        "drift_add": 0.0006,
        "vol_mult": 1.20,
        "flavor": [
            "{name} invents a perpetual motion machine!",
            "{name} invents cold fusion!",
            "{name} invents a self-sharpening anvil!",
            "{name} invents a teleporting delivery van!",
            "{name} invents a toaster that predicts the weather!",
            "{name} invents a battery that runs on mondays!",
            "{name} invents a cure for meetings!",
            "{name} invents a font that makes you smarter!",
            "{name} invents a potato that never rots!",
            "{name} invents gravity control!",
            "{name} invents a language model with a soul!",
            "{name} invents cheese that stays at perfect temperature forever!",
            "{name} invents an honest politician (prototype)!",
        ],
    },
    {
        "title": "Company invents something catastrophic",
        "scope": "one",
        "impact": (-0.50, -0.20),
        "drift_add": -0.0004,
        "vol_mult": 1.15,
        "flavor": [
            "{name} invents a machine that only destroys!",
            "{name} invents a new colour nobody can look at!",
            "{name} invents a sandwich that eats back!",
            "{name} invents an alarm clock that can't be stopped!",
            "{name} invents a cloud that rains indoors!",
            "{name} invents a lock that opens for everyone!",
            "{name} invents a perpetual motion machine that runs backwards!",
        ],
    },
    {
        "title": "Company invents something useful",
        "scope": "one",
        "impact": (0.10, 0.30),
        "drift_add": 0.0003,
        "flavor": [
            "{name} patents a cheaper way to make anvils!",
            "{name} invents a slightly better battery!",
            "{name} invents a delivery drone that doesn't get stuck!",
            "{name} invents a potato storage method that works!",
            "{name} invents a cloud service that's actually up!",
        ],
    },
    # --- natural disasters ---------------------------------------------------
    {
        "title": "Earthquake",
        "scope": "all",
        "impact": (-0.25, -0.10),
        "vol_mult": 1.10,
    },
    {
        "title": "Hurricane season",
        "scope": "all",
        "impact": (-0.20, -0.08),
        "flavor": [
            "A hurricane tears through the region, shutting down supply chains!",
            "A superstorm floods the ports for a week!",
            "A hurricane parks itself over the industrial district!",
        ],
    },
    {
        "title": "Wildfire",
        "scope": "one",
        "impact": (-0.40, -0.15),
        "drift_add": -0.0002,
        "flavor": [
            "{name}'s main warehouse burns down!",
            "{name}'s flagship factory is reduced to ash!",
            "{name}'s server farm is lost to the flames!",
        ],
    },
    {
        "title": "Flood",
        "scope": "one",
        "impact": (-0.30, -0.10),
        "drift_add": -0.0002,
        "flavor": [
            "{name}'s logistics hub is underwater!",
            "{name}'s headquarters floods from the basement up!",
            "{name}'s warehouses are lost to a broken dam!",
        ],
    },
    {
        "title": "Volcanic eruption",
        "scope": "one",
        "impact": (-0.50, -0.20),
        "drift_add": -0.0003,
        "vol_mult": 1.20,
        "flavor": [
            "{name}'s main plant is buried under ash!",
            "{name}'s boneheaded CEO built the factory next to an active volcano!",
        ],
    },
    {
        "title": "Drought",
        "scope": "one",
        "impact": (-0.18, -0.05),
        "drift_add": -0.0002,
        "flavor": [
            "A long drought ruins {name}'s harvest!",
            "{name}'s water supply dries up!",
        ],
    },
    # --- rare natural good events --------------------------------------------
    {
        "title": "Bumper harvest",
        "scope": "all",
        "impact": (0.05, 0.15),
        "weight": 0.4,
    },
    {
        "title": "Mild winter",
        "scope": "all",
        "impact": (0.03, 0.10),
        "weight": 0.4,
    },
    {
        "title": "Resource discovery",
        "scope": "one",
        "impact": (0.25, 0.60),
        "drift_add": 0.0004,
        "vol_mult": 1.10,
        "weight": 0.4,
        "flavor": [
            "A huge lithium deposit is found on {name}'s land!",
            "A rare-earth vein is discovered under {name}'s parking lot!",
            "Oil is struck beneath {name}'s headquarters!",
            "{name} discovers a naturally perfect geothermal site!",
        ],
    },
    {
        "title": "Perfect growing season",
        "scope": "one",
        "impact": (0.08, 0.20),
        "weight": 0.4,
        "flavor": [
            "Unseasonably perfect weather makes {name}'s crops thrive!",
            "A warm, gentle season gives {name} a record year!",
        ],
    },
    {
        "title": "Natural harbour opens",
        "scope": "one",
        "impact": (0.10, 0.25),
        "weight": 0.3,
        "flavor": [
            "A storm reshapes the coast, creating a natural harbour for {name}!",
            "Erosion reveals a deep-water channel right next to {name}'s docks!",
        ],
    },
    # --- macro ---------------------------------------------------------------
    {
        "title": "Inflation spike",
        "scope": "all",
        "impact": (-0.05, 0.05),
        "weight": 0.5,
    },
]


def sparkline(values: List[float]) -> str:
    """Render a list of prices as a one-line block chart."""
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return SPARK[0] * len(values)
    out = []
    for v in values:
        idx = int((v - lo) / (hi - lo) * (len(SPARK) - 1))
        out.append(SPARK[idx])
    return "".join(out)


def fmt_price(value: float) -> str:
    if value < 1:
        return f"{value:,.4f}"
    return f"{value:,.2f}"


def fmt_delta(old: float, new: float) -> str:
    if old <= 0:
        return "  n/a"
    pct = (new - old) / old * 100.0
    return f"{pct:+.2f}%"


def fmt_age(ts: int) -> str:
    delta = max(0, int(time.time()) - int(ts))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def seed_stocks() -> Dict[str, dict]:
    stocks = {}
    for ticker, d in DEFAULT_STOCKS.items():
        price = float(d["price"])
        stocks[ticker] = {
            "name": d["name"],
            "price": price,
            "vol": float(d["vol"]),
            "drift": float(d["drift"]),
            "history": [price],
        }
    return stocks


class StockMarket(commands.Cog):
    """Simulated stock market paid for with Red's bank currency.

    Each stock follows a pure geometric random walk (log-price moves by drift
    plus a normal shock). There is deliberately no mean reversion: a stock can
    compound upward for a long time or decay toward zero, and nothing pulls it
    back. A configurable inflation rate adds a small upward drift to every
    stock every tick, so nominal prices (and the nominal credits needed to buy
    them, and the percentage fees) creep upward while bank balances do not —
    cash loses purchasing power relative to the market. Rare events (crashes,
    rallies, scandals, natural disasters, and companies inventing things they
    really shouldn't) occasionally hit one stock or the whole market; invention
    and disaster events can permanently change a company's drift and
    volatility. Volatility and drift are never shown to users — they have to
    read the price history. Every trade pays a configurable broker fee that is
    removed from circulation. Movement is simulated lazily: whenever anyone
    looks at the market, any ticks that elapsed since the last look are applied
    in one go, so no background task is needed and nothing runs while idle.
    """

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=7319420551, force_registration=True)
        self.config.register_guild(
            stocks={},
            tick_seconds=DEFAULT_TICK_SECONDS,
            last_tick=0,
            fee_pct=DEFAULT_FEE_PCT,
            event_chance=DEFAULT_EVENT_CHANCE,
            inflation_pct=DEFAULT_INFLATION_PCT,
            events=[],
        )
        # holdings: {ticker: {"shares": int, "cost": int}}  (cost = credits paid)
        self.config.register_member(holdings={}, fees_paid=0)
        # Serialises trades and market updates so concurrent commands can't
        # clobber each other's read-modify-write of the config dicts.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ market

    @staticmethod
    def _apply_event(stocks: Dict[str, dict]) -> Optional[dict]:
        """Apply one random rare event. Returns a record for the event log."""
        if not stocks:
            return None
        weights = [float(t.get("weight", 1.0)) for t in EVENT_TEMPLATES]
        tpl = random.choices(EVENT_TEMPLATES, weights=weights, k=1)[0]
        impact = random.uniform(*tpl["impact"])
        if tpl["scope"] == "all":
            ticker = None
            targets = list(stocks.items())
        else:
            ticker = random.choice(list(stocks))
            targets = [(ticker, stocks[ticker])]

        detail = None
        flavors = tpl.get("flavor")
        if flavors:
            detail = random.choice(flavors).format(name=stocks[ticker]["name"])

        drift_add = float(tpl.get("drift_add", 0.0))
        vol_mult = float(tpl.get("vol_mult", 1.0))

        for _, s in targets:
            s["price"] = max(MIN_PRICE, s["price"] * (1.0 + impact))
            if drift_add:
                # Clamp so repeated events can't push drift to absurd values.
                s["drift"] = max(-0.01, min(0.01, float(s.get("drift", 0.0)) + drift_add))
            if vol_mult != 1.0:
                s["vol"] = max(0.005, min(0.25, float(s.get("vol", 0.03)) * vol_mult))

        return {
            "time": int(time.time()),
            "title": tpl["title"],
            "ticker": ticker,
            "change": impact,
            "detail": detail,
        }

    async def _sync(self, guild) -> Dict[str, dict]:
        """Advance the simulated market to 'now' and return the stocks dict."""
        conf = self.config.guild(guild)
        data = await conf.all()
        stocks = data["stocks"]
        now = int(time.time())

        if not stocks:
            stocks = seed_stocks()
            await conf.stocks.set(stocks)
            await conf.last_tick.set(now)
            return stocks

        tick = max(10, int(data["tick_seconds"]))
        last = int(data["last_tick"] or now)
        steps = (now - last) // tick
        if steps <= 0:
            return stocks

        steps = min(steps, MAX_CATCHUP_TICKS)

        event_chance = float(data.get("event_chance", DEFAULT_EVENT_CHANCE)) / 100.0
        inflation = float(data.get("inflation_pct", DEFAULT_INFLATION_PCT)) / 100.0
        events = list(data.get("events", []))
        events_changed = False

        for _ in range(steps):
            for s in stocks.values():
                price = float(s["price"])
                vol = float(s.get("vol", 0.03))
                drift = float(s.get("drift", 0.0))
                # Pure geometric random walk: no anchor, no mean reversion.
                # Inflation adds a uniform upward drift to every stock.
                r = drift + inflation + vol * random.gauss(0.0, 1.0)
                r = max(-0.60, min(0.60, r))  # clamp single-step moves
                s["price"] = max(MIN_PRICE, price * math.exp(r))

            if event_chance > 0 and random.random() < event_chance:
                ev = self._apply_event(stocks)
                if ev:
                    events.append(ev)
                    events_changed = True

            for s in stocks.values():
                hist = s.setdefault("history", [])
                hist.append(s["price"])
                if len(hist) > HISTORY_LEN:
                    del hist[: len(hist) - HISTORY_LEN]

        await conf.stocks.set(stocks)
        await conf.last_tick.set(last + steps * tick)
        if events_changed:
            await conf.events.set(events[-EVENT_LEN:])
        return stocks

    @staticmethod
    def _flow(value: float) -> str:
        return f"+{value:,.0f}" if value >= 0 else f"{value:,.0f}"

    @staticmethod
    def _fee(amount: int, fee_pct: float) -> int:
        """Fee in whole credits for a trade of `amount` credits."""
        if fee_pct <= 0 or amount <= 0:
            return 0
        return int(round(amount * fee_pct / 100.0))

    # ------------------------------------------------------------------ commands

    @commands.guild_only()
    @commands.group(name="market", aliases=["stocks"], invoke_without_command=True)
    async def market(self, ctx):
        """Trade fictional stocks with your credits."""
        await ctx.invoke(self.market_list)

    @market.command(name="list", aliases=["prices", "tickers"])
    @commands.guild_only()
    async def market_list(self, ctx):
        """Show every listed stock and its recent price movement."""
        async with self._lock:
            stocks = await self._sync(ctx.guild)

        if not stocks:
            return await ctx.send("The market is empty.")

        lines = [f"{'Ticker':<6} {'Name':<22} {'Price':>12} {'Change':>8}  Trend"]
        for ticker in sorted(stocks):
            s = stocks[ticker]
            hist = s.get("history", [])
            prev = hist[-2] if len(hist) >= 2 else s["price"]
            change = fmt_delta(prev, s["price"])
            lines.append(
                f"{ticker:<6} {s['name'][:22]:<22} {fmt_price(s['price']):>12} "
                f"{change:>8}  {sparkline(hist[-30:])}"
            )

        await ctx.send("```\n" + "\n".join(lines) + "\n```")

    @market.command(name="info", aliases=["chart", "quote"])
    @commands.guild_only()
    async def market_info(self, ctx, ticker: str):
        """Show details and a chart for one stock."""
        ticker = ticker.upper()
        async with self._lock:
            stocks = await self._sync(ctx.guild)

        s = stocks.get(ticker)
        if not s:
            return await ctx.send(f"`{ticker}` is not listed. Try `{ctx.prefix}market list`.")

        hist = s.get("history", [])
        start = hist[0] if hist else s["price"]
        lines = [
            f"**{ticker} — {s['name']}**",
            f"Price: **{fmt_price(s['price'])}** credits",
            f"Change over last {len(hist)} ticks: **{fmt_delta(start, s['price'])}**",
            "",
            sparkline(hist) or "(no history yet)",
            f"{fmt_price(min(hist) if hist else s['price'])} — {fmt_price(max(hist) if hist else s['price'])}",
        ]
        await ctx.send("\n".join(lines))

    @market.command(name="events", aliases=["news"])
    @commands.guild_only()
    async def market_events(self, ctx):
        """Show the most recent rare market events."""
        async with self._lock:
            await self._sync(ctx.guild)
            events = await self.config.guild(ctx.guild).events()

        if not events:
            return await ctx.send("No market events have happened yet.")

        lines = []
        for ev in reversed(events):
            who = "the whole market" if ev["ticker"] is None else f"**{ev['ticker']}**"
            line = (
                f"`{fmt_age(ev['time'])}` — **{ev['title']}** hit {who} "
                f"({ev['change'] * 100:+.0f}%)"
            )
            detail = ev.get("detail")
            if detail:
                line += f"\n> {detail}"
            lines.append(line)
        await ctx.send("**Recent market events**\n" + "\n".join(lines))

    @market.command(name="buy")
    @commands.guild_only()
    async def market_buy(self, ctx, ticker: str, shares: int):
        """Buy shares: `[p]market buy ACME 5`."""
        ticker = ticker.upper()
        if shares <= 0:
            return await ctx.send("You must buy at least one share.")
        if shares > 1_000_000:
            return await ctx.send("That's too many shares for one order.")

        async with self._lock:
            stocks = await self._sync(ctx.guild)
            s = stocks.get(ticker)
            if not s:
                return await ctx.send(f"`{ticker}` is not listed. Try `{ctx.prefix}market list`.")

            fee_pct = float(await self.config.guild(ctx.guild).fee_pct())
            notional = max(1, int(round(s["price"] * shares)))
            fee = self._fee(notional, fee_pct)
            cost = notional + fee

            try:
                await bank.withdraw_credits(ctx.author, cost)
            except ValueError:
                balance = await bank.get_balance(ctx.author)
                return await ctx.send(
                    f"That would cost **{cost:,}** credits (including a **{fee:,}** fee) "
                    f"but you only have **{balance:,}**."
                )

            conf = self.config.member(ctx.author)
            holdings = await conf.holdings()
            h = holdings.get(ticker) or {"shares": 0, "cost": 0}
            h["shares"] += shares
            h["cost"] += cost
            holdings[ticker] = h
            await conf.holdings.set(holdings)
            if fee:
                await conf.fees_paid.set(await conf.fees_paid() + fee)

        await ctx.send(
            f"Bought **{shares:,} × {ticker}** at **{fmt_price(s['price'])}** each "
            f"for **{cost:,}** credits (value {notional:,} + fee {fee:,}).\n"
            f"You now hold **{h['shares']:,}** shares."
        )

    @market.command(name="sell")
    @commands.guild_only()
    async def market_sell(self, ctx, ticker: str, amount: str):
        """Sell shares: `[p]market sell ACME 5` or `[p]market sell ACME all`."""
        ticker = ticker.upper()

        async with self._lock:
            conf = self.config.member(ctx.author)
            holdings = await conf.holdings()
            h = holdings.get(ticker)
            if not h or h["shares"] <= 0:
                return await ctx.send(f"You don't hold any **{ticker}** shares.")

            if amount.lower() == "all":
                shares = h["shares"]
            else:
                try:
                    shares = int(amount)
                except ValueError:
                    return await ctx.send("Specify a number of shares, or `all`.")
                if shares <= 0:
                    return await ctx.send("You must sell at least one share.")
                if shares > h["shares"]:
                    return await ctx.send(
                        f"You only hold **{h['shares']:,}** shares of **{ticker}**."
                    )

            stocks = await self._sync(ctx.guild)
            s = stocks.get(ticker)
            if not s:
                return await ctx.send(
                    f"`{ticker}` is no longer listed; you can't sell it right now."
                )

            price = s["price"]
            fee_pct = float(await self.config.guild(ctx.guild).fee_pct())
            notional = max(1, int(round(price * shares)))
            fee = self._fee(notional, fee_pct)
            proceeds = max(1, notional - fee)
            # Cost basis for the shares being sold, proportional to the position.
            cost_out = int(round(h["cost"] * shares / h["shares"]))

            try:
                await bank.deposit_credits(ctx.author, proceeds)
            except BalanceTooHigh:
                return await ctx.send("Your balance is too high to accept the proceeds.")

            h["shares"] -= shares
            h["cost"] -= cost_out
            if h["shares"] <= 0:
                holdings.pop(ticker, None)
            else:
                holdings[ticker] = h
            await conf.holdings.set(holdings)
            if fee:
                await conf.fees_paid.set(await conf.fees_paid() + fee)

        pnl = proceeds - cost_out
        await ctx.send(
            f"Sold **{shares:,} × {ticker}** at **{fmt_price(price)}** for **{notional:,}** credits "
            f"minus a **{fee:,}** fee = **{proceeds:,}** credits.\n"
            f"Realised P/L on this sale: **{self._flow(pnl)}** credits."
        )

    @market.command(name="portfolio", aliases=["bag", "holdings"])
    @commands.guild_only()
    async def market_portfolio(self, ctx):
        """Show your holdings, their value, profit/loss and fees paid."""
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            conf = self.config.member(ctx.author)
            holdings = await conf.holdings()
            fees_paid = await conf.fees_paid()

        balance = await bank.get_balance(ctx.author)
        if not holdings:
            return await ctx.send(
                f"You hold no stocks. Cash balance: **{balance:,}** credits. "
                f"Fees paid so far: **{fees_paid:,}**."
            )

        lines = [
            f"{'Ticker':<6} {'Shares':>8} {'Price':>12} {'Value':>12} {'P/L':>12}",
        ]
        total_value = 0
        total_cost = 0
        for ticker in sorted(holdings):
            h = holdings[ticker]
            s = stocks.get(ticker)
            price = s["price"] if s else 0.0
            value = int(round(price * h["shares"]))
            pnl = value - h["cost"]
            total_value += value
            total_cost += h["cost"]
            lines.append(
                f"{ticker:<6} {h['shares']:>8,} {fmt_price(price):>12} "
                f"{value:>12,} {self._flow(pnl):>12}"
            )

        total_pnl = total_value - total_cost
        lines.append("")
        lines.append(f"{'Cash':<6} {'':>8} {'':>12} {balance:>12,}")
        lines.append(f"{'Equity':<6} {'':>8} {'':>12} {total_value:>12,}")
        lines.append(
            f"{'P/L':<6} {'':>8} {'':>12} {self._flow(total_pnl):>12}"
        )
        lines.append(f"Fees paid: {fees_paid:,}")
        lines.append(f"Net worth: **{balance + total_value:,}** credits")
        await ctx.send("```\n" + "\n".join(lines) + "\n```")

    # ------------------------------------------------------------------ admin

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @commands.group(name="marketset", invoke_without_command=True)
    async def marketset(self, ctx):
        """Configure the simulated stock market."""
        await ctx.send_help()

    @marketset.command(name="fee")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_fee(self, ctx, percent: float):
        """Set the broker fee as a percentage of trade value (0 to disable)."""
        if not (0.0 <= percent <= 25.0):
            return await ctx.send("Fee must be between 0 and 25 percent.")
        await self.config.guild(ctx.guild).fee_pct.set(float(percent))
        await ctx.send(
            f"Broker fee set to **{percent:g}%** of trade value, charged on buys and sells."
        )

    @marketset.command(name="events")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_events(self, ctx, chance_percent: float):
        """Set the per-tick chance of a rare event, in percent (0 to disable)."""
        if not (0.0 <= chance_percent <= 100.0):
            return await ctx.send("Chance must be between 0 and 100 percent.")
        await self.config.guild(ctx.guild).event_chance.set(float(chance_percent))
        await ctx.send(
            f"Rare events now have a **{chance_percent:g}%** chance per tick."
        )

    @marketset.command(name="inflation")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_inflation(self, ctx, percent_per_tick: float):
        """Set inflation: extra upward price drift per tick, in percent (0 to disable)."""
        if not (0.0 <= percent_per_tick <= 1.0):
            return await ctx.send("Inflation must be between 0 and 1 percent per tick.")
        async with self._lock:
            # Advance the market under the old rate before changing it.
            await self._sync(ctx.guild)
            await self.config.guild(ctx.guild).inflation_pct.set(float(percent_per_tick))
        await ctx.send(
            f"Inflation set to **{percent_per_tick:g}%** per tick — every stock's price "
            f"gets that much extra upward drift each step."
        )

    @marketset.command(name="add")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_add(
        self, ctx, ticker: str, price: float, volatility: float = 0.03, *, name: str
    ):
        """List a new stock: `[p]marketset add ACME 120 0.03 Acme Anvils`.

        `volatility` is the standard deviation of the per-tick return
        (0.03 = about 3% swings per tick). `price` is in credits.
        """
        ticker = ticker.upper()
        if price < MIN_PRICE:
            return await ctx.send(f"Price must be at least {MIN_PRICE:.2f}.")
        if not (0.001 <= volatility <= 0.5):
            return await ctx.send("Volatility must be between 0.001 and 0.5.")
        if not ticker.isalnum() or len(ticker) > 8:
            return await ctx.send("Ticker must be letters/digits only, up to 8 characters.")

        async with self._lock:
            stocks = await self._sync(ctx.guild)
            if ticker in stocks:
                return await ctx.send(f"`{ticker}` is already listed.")
            anchor = float(price)
            stocks[ticker] = {
                "name": name[:32],
                "price": anchor,
                "vol": float(volatility),
                "drift": 0.0,
                "history": [anchor],
            }
            await self.config.guild(ctx.guild).stocks.set(stocks)

        await ctx.send(f"Listed **{ticker} — {name[:32]}** at **{fmt_price(price)}** credits.")

    @marketset.command(name="remove", aliases=["delist"])
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_remove(self, ctx, ticker: str):
        """Delist a stock. Holders keep their shares but cannot sell them."""
        ticker = ticker.upper()
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            if ticker not in stocks:
                return await ctx.send(f"`{ticker}` is not listed.")
            stocks.pop(ticker)
            await self.config.guild(ctx.guild).stocks.set(stocks)

        await ctx.send(f"Delisted **{ticker}**.")

    @marketset.command(name="reset")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_reset(self, ctx):
        """Reset the market to the default stock list (holdings are kept)."""
        async with self._lock:
            await self.config.guild(ctx.guild).stocks.set(seed_stocks())
            await self.config.guild(ctx.guild).last_tick.set(int(time.time()))

        await ctx.send("Market reset to the default stocks.")

    @marketset.command(name="tick")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_tick(self, ctx, seconds: int):
        """Set how many seconds one price step represents (default 300)."""
        if seconds < 10:
            return await ctx.send("Tick length must be at least 10 seconds.")
        if seconds > 86400:
            return await ctx.send("Tick length must be at most one day.")

        async with self._lock:
            # Advance the market under the old tick length before changing it.
            await self._sync(ctx.guild)
            await self.config.guild(ctx.guild).tick_seconds.set(seconds)
            await self.config.guild(ctx.guild).last_tick.set(int(time.time()))

        await ctx.send(f"Market now advances one tick every **{seconds}** seconds.")
