import asyncio
import logging
import math
import random
import time
from typing import Dict, List, Optional

import discord
from discord.ext import tasks
from redbot.core import Config, bank, checks, commands
from redbot.core.errors import BalanceTooHigh

log = logging.getLogger("red.stocksim")

# Default tick length in seconds (how long one price step represents).
DEFAULT_TICK_SECONDS = 300

# Upper bound on how many ticks we simulate in one catch-up after downtime.
# Keeps a bot that was offline for a week from producing absurd prices.
MAX_CATCHUP_TICKS = 288

# Prices never fall to zero (keeps shares worth at least something, and stops
# the log-return maths from blowing up). Stocks can still fall arbitrarily low.
MIN_PRICE = 0.01

# Symmetric cap on a single tick's price move: a tick can move a stock by at
# most ±40%. Applied in price space (not log space) so the upside and downside
# are symmetric — a ±0.6 log clamp is +82% / -45% and quietly pumps volatile
# stocks upward.
MAX_STEP = 0.40

# Bounds that drift / volatility (and event-driven changes to them) are
# clamped to. These are the hard limits; the daily regime below works in a
# much narrower band.
MIN_DRIFT, MAX_DRIFT = -0.02, 0.02
MIN_VOL, MAX_VOL = 0.0, 0.05

# ----------------------------------------------------------------------------
# Background sync
# ----------------------------------------------------------------------------
# Movement is simulated lazily (the elapsed ticks are applied the next time
# anyone looks at the market). That alone would mean no event fires, and no
# announcement is posted, until someone happens to run a market command. So a
# background task walks every guild every hour and syncs it: ticks advance,
# events roll, and anything that happens gets announced to the configured
# channel even if nobody is trading. It applies the same locked `_sync` the
# commands use, so there is one code path and no double-counting.
AUTOSYNC_SECONDS = 3600

# ----------------------------------------------------------------------------
# Share supply
# ----------------------------------------------------------------------------
# Every listed company has a limited number of shares. Players cannot buy more
# than exist: a buy is refused if the order would exceed the shares not already
# held by anyone.
#
# INVARIANT: a player's share count is only ever changed by that player's own
# `market buy` / `market sell` commands. Nothing in the simulation — issuance,
# buybacks, events, the secret owner, a reset — reduces, replaces, redeems or
# deletes shares someone holds. Existing holders are only diluted (their shares
# keep the same count but are worth less per share) when the company issues
# more, and the float is never allowed to shrink below what players hold.
#
# The single, deliberate exception is a secret-owner TAKEOVER: if a company has
# run up 8x or more from its listing price, the owner can swallow it whole,
# paying every holder out at a premium over the market price before delisting
# it. Holders are compensated (and can't decline) — nothing is confiscated.
#
# Issuance is driven by performance. When the price has run well above the
# level the company last issued at, it sells new shares into that strength. The
# proceeds lift the company's value by less than the dilution, so the price per
# share falls. After a collapse the company does the opposite: it buys back and
# retires shares, which lifts the price of the ones that remain — capped so the
# float never drops below the shares players hold, plus one. Either action puts
# the company on a cooldown before it can act again.
#
# A bigger float also calms the stock: volatility is damped as the share count
# grows (and is not raised by buybacks).
DEFAULT_ISSUED_MARKET_CAP = 1_000_000.0  # used to size a fresh listing's float
OFFERING_TRIGGER_MULT = 1.60      # price >= this x issue price -> issue shares
BUYBACK_TRIGGER_MULT = 0.55       # price <= this x issue price -> buy back
OFFERING_SIZE = (0.10, 0.30)      # new shares as a fraction of the float
BUYBACK_SIZE = (0.05, 0.15)       # shares retired as a fraction of the float
OFFERING_DISCOUNT = (0.03, 0.10)  # new shares sold at this discount to market
OFFERING_COOLDOWN_TICKS = 48      # ticks before the company can act again
VOL_DAMPING_EXPONENT = 0.30       # vol scales as (initial_shares/issued)^exponent
MIN_SHARE_VOL_FACTOR = 0.35       # never damp volatility below this factor

# Takeover: how much of a premium the secret owner pays holders over the
# market price when it swallows a runaway company, and how far a company has to
# have run from its listing price to be a target.
TAKEOVER_PREMIUM = (0.20, 0.45)   # +20% .. +45% over the last price
TAKEOVER_TRIGGER_MULT = 8.0       # price >= this x listing price -> target

# How much history each stock keeps (for the sparkline / chart command).
HISTORY_LEN = 60

# How many recent market events are remembered per guild.
EVENT_LEN = 15

# How many events a single sync will announce to the configured channel at
# most (a long offline catch-up can otherwise produce a burst of messages).
ANNOUNCE_MAX = 5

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

# Seeded on first use per guild. `drift` here is only a placeholder — the first
# day's regime assignment overwrites it (see DAILY_* below). Tune freely, or
# let admins add their own with [p]marketset add.
DEFAULT_STOCKS: Dict[str, dict] = {
    "ACME": {"name": "Acme Anvils", "price": 120.0, "vol": 0.030, "drift": 0.0008},
    "MOON": {"name": "Lunar Logistics", "price": 310.00, "vol": 0.055, "drift": 0.0012},
    "VOLT": {"name": "Voltaic Motors", "price": 88.00, "vol": 0.040, "drift": 0.0002},
    "GLTR": {"name": "Glittercorp", "price": 42.50, "vol": 0.045, "drift": -0.0003},
    "POT8": {"name": "Potato Farmers Union", "price": 18.75, "vol": 0.020, "drift": -0.0006},
    "ZPCL": {"name": "Zephyr Cloud", "price": 64.20, "vol": 0.036, "drift": -0.0002},
}

# ----------------------------------------------------------------------------
# Daily roles
# ----------------------------------------------------------------------------
# Drift is *not* re-rolled every few ticks. Instead, once per day (ticks_per_day
# ticks — 288 at the default 300 s tick, which lands on UTC midnight), every
# listed company is handed a role for that day:
#
#   winner  — typically rises strongly
#   loser   — typically falls
#   neutral — drifts sideways
#
# The assignment is a fresh random shuffle each day, so a stock that won
# yesterday can win again, or flip into a loser — nothing is sticky except the
# secret owner, which keeps its own drift and is skipped by the shuffle.
#
# The numbers below are *median* per-tick growth targets. Volatility drag
# (vol^2/2 per tick) is added back to the effective drift before the walk, so a
# "winner" really does go up typically rather than only in expectation — a
# volatile stock no longer decays just for being volatile.
DAILY_WINNERS = 2
DAILY_LOSERS = 2
DAILY_WINNER_DRIFT = (0.0008, 0.0030)    # +0.08% .. +0.30% per tick
DAILY_LOSER_DRIFT = (-0.0030, -0.0008)   # -0.30% .. -0.08% per tick
DAILY_NEUTRAL_DRIFT = (-0.0002, 0.0002)

# Volatility is re-rolled every VOL_REROLL_TICKS ticks in [MIN_VOL, MAX_VOL],
# skewed toward the low end by VOL_REROLL_POWER (vol = MAX_VOL * U^POWER, so
# larger POWER means calmer stocks on average). The secret owner is exempt.
VOL_REROLL_TICKS = 20
VOL_REROLL_POWER = 2.0

# Rare events. "scope": "all" hits every listed stock, "one" hits a random
# single stock. "impact" is a range for the immediate price multiplier applied
# on top of the normal random walk.
#
# Optional fields:
#   "flavor"    list of strings; one is picked and shown as the event detail.
#               "{name}" is replaced with the company's name.
#   "drift_add" permanent change to the stock's per-tick drift. Note that the
#               next day's role assignment replaces it, so this only sticks for
#               the secret owner (which is exempt from the daily shuffle).
#   "vol_mult"  permanent multiplier on the stock's volatility (until the next
#               vol re-roll, or forever for the secret owner).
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

# Triggers for the secret owner of the economy. Each can be switched off
# individually with [p]marketset secret trigger <name> off.
SECRET_TRIGGERS = ("dip_buying", "pump_and_dump", "bailout", "takeover", "stealth_tax")

SECRET_DEFAULTS = {
    "secret_enabled": False,
    "secret_owner": None,          # ticker of the company that secretly owns the market
    "secret_chance": 0.3,          # percent per tick
    "secret_cooldown": 48,         # ticks between uses of the same trigger
    "secret_triggers": {t: True for t in SECRET_TRIGGERS},
    "secret_pending": [],          # [{due, ticker, impact, title, detail}]
    "secret_cooldowns": {},        # {trigger: tick number it becomes available}
    "index_history": [],           # mean price per tick, for dip detection
    # Exposure: how visible the secret owner's meddling has become. Each
    # trigger adds to it; once it reaches 100 it can leak to the public.
    "secret_exposure": 0.0,
    "secret_exposure_add": 8.0,    # added per secret action
    "secret_exposure_cap": 100.0,  # at/above this, leaks become possible
    "secret_leak_chance": 2.0,     # percent per tick that a leak fires when exposed
}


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


def default_shares(price: float) -> int:
    """A sensible opening float for a stock listed at `price`."""
    return max(100, int(round(DEFAULT_ISSUED_MARKET_CAP / max(MIN_PRICE, price))))


def seed_stocks() -> Dict[str, dict]:
    stocks = {}
    for ticker, d in DEFAULT_STOCKS.items():
        price = float(d["price"])
        shares = default_shares(price)
        stocks[ticker] = {
            "name": d["name"],
            "price": price,
            "initial": price,
            "vol": float(d["vol"]),
            "drift": float(d["drift"]),
            "role": "neutral",
            "shares_issued": shares,
            "initial_shares": shares,
            "issue_price": price,
            "offering_cooldown": 0,
            "history": [price],
        }
    return stocks


def ticks_per_day(tick_seconds: int) -> int:
    """How many simulated ticks make up a day."""
    return max(1, int(round(86400 / max(10, tick_seconds))))


class StockMarket(commands.Cog):
    """Simulated stock market paid for with Red's bank currency.

    Each stock follows a geometric random walk. `drift` is the intended
    *median* per-tick growth of the price; volatility drag (vol^2/2) is added
    back before the walk so a stock with a positive drift typically rises even
    if it is very jumpy, and a stock with a negative drift typically falls:

        r = drift + inflation + vol * N(0, 1)

    (bounded to a symmetric +-40% per tick). There is no mean reversion — a
    stock with positive drift can compound for a long time, and one with
    negative drift can decay toward the floor.

    Drift is not re-rolled every few ticks. Instead, once per day (ticks_per_day
    ticks — 288 at the default 300 s tick, landing on UTC midnight) every listed
    company is handed a role: a few winners that typically climb, a few losers
    that typically slide, and the rest sideways. The assignment is a fresh
    random shuffle every day, so a stock can win two days running, or flip from
    winner to loser. The secret owner is exempt and keeps its own drift.
    Volatility is still re-rolled every 20 ticks, skewed low.

    Every company has a limited number of shares. Players cannot buy more than
    exist (a buy is refused if the float has nothing left for sale). Existing
    shares are never taken, redeemed or deleted: a player's share count changes
    only when that player buys or sells — with one deliberate exception, a
    takeover bid (below) that pays holders out in full at a premium. When a
    company performs well and its price runs well above the level it last
    issued at, it sells new shares into the strength, which dilutes existing
    holders — the price per share falls by the dilution factor. After a
    collapse it buys shares back and retires them, which lifts the price of
    those that remain (the float is never taken below what players hold, plus
    one share). A bigger float also dampens the stock's volatility.

    Rare events (crashes, rallies, scandals, natural disasters, and companies
    inventing things they really shouldn't) hit one stock or the whole market;
    they can also change a company's drift and volatility (though the next day's
    shuffle replaces the drift for non-owner stocks). Every trade pays a
    configurable broker fee removed from circulation. Movement is simulated
    lazily: when anyone looks at the market, any ticks elapsed since the last
    look are applied in one go, so no background task is *needed* for prices to
    move. New events can be announced to a designated channel with
    [p]marketset announce. A background task also walks every guild once an hour
    and runs the same sync the commands do, so ticks still advance, events roll
    and announcements get posted while nobody is trading.

    Secret owner: optionally, something with very deep pockets quietly owns
    the whole economy — and it can be an actual listed company, designated
    with [p]marketset secret owner ACME. When enabled, a small per-tick chance
    fires one of a set of triggers: propping up a crash, pumping and dumping
    a stock, bailing out a dying company, bidding up a runaway winner, or
    skimming a little off everything. Takeover swallows a company that has run
    up 8x or more from its listing price: every holder is bought out at a
    premium over the market price (credits are paid to their bank) and the
    company is delisted. When a company is designated as the owner, its own
    share price benefits (or pays) for each action. These show up in the event
    log as "unexplained" until the owner's meddling becomes too visible and a
    whistleblower blows the whole thing open.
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
            daily_winners=DAILY_WINNERS,
            daily_losers=DAILY_LOSERS,
            events=[],
            announce_channel=None,
            autosync=True,
            **SECRET_DEFAULTS,
        )
        # holdings: {ticker: {"shares": int, "cost": int}}  (cost = credits paid)
        self.config.register_member(holdings={}, fees_paid=0)
        # Serialises trades and market updates so concurrent commands can't
        # clobber each other's read-modify-write of the config dicts.
        self._lock = asyncio.Lock()
        # Background sync: same locked path as the commands, run hourly.
        self._autosync.start()

    async def cog_unload(self):
        self._autosync.cancel()

    # ------------------------------------------------------------------ background sync

    @tasks.loop(seconds=AUTOSYNC_SECONDS)
    async def _autosync(self):
        """Tick every guild's market once an hour, so events fire while idle."""
        if self.bot.is_closed():
            return
        for guild in list(self.bot.guilds):
            try:
                data = await self.config.guild(guild).all()
                if not data.get("stocks"):
                    continue
                if not data.get("autosync", True):
                    continue
                async with self._lock:
                    await self._sync(guild)
            except Exception:  # never let one bad guild kill the loop
                log.exception("Background market sync failed for guild %s", guild.id)

    @_autosync.before_loop
    async def _before_autosync(self):
        await self.bot.wait_until_ready()

    @staticmethod
    def _flow(value: float) -> str:
        return f"+{value:,.0f}" if value >= 0 else f"{value:,.0f}"

    @staticmethod
    def _fee(amount: int, fee_pct: float) -> int:
        """Fee in whole credits for a trade of `amount` credits."""
        if fee_pct <= 0 or amount <= 0:
            return 0
        return int(round(amount * fee_pct / 100.0))

    @staticmethod
    def _initial(s: dict) -> float:
        """The price a stock was listed at (used for takeover/bailout tests)."""
        val = s.get("initial")
        if val:
            return float(val)
        hist = s.get("history") or [s["price"]]
        return float(hist[0])

    @staticmethod
    def _apply_impact(stocks, ticker, impact):
        if ticker is None:
            for s in stocks.values():
                s["price"] = max(MIN_PRICE, s["price"] * (1.0 + impact))
        elif ticker in stocks:
            s = stocks[ticker]
            s["price"] = max(MIN_PRICE, s["price"] * (1.0 + impact))

    @staticmethod
    def _resolve_owner(stocks: Dict[str, dict], owner_ticker) -> Optional[str]:
        if not owner_ticker:
            return None
        t = str(owner_ticker).upper()
        return t if t in stocks else None

    @staticmethod
    def _assign_daily_roles(stocks: Dict[str, dict], protected: Optional[str],
                           n_winners: int, n_losers: int) -> None:
        """Hand every non-owner stock a role (winner/loser/neutral) for the day.

        The order is a fresh random shuffle every time, so a stock that was a
        winner yesterday is just as likely to be one again as any other.
        """
        tickers = [t for t in stocks if t != protected]
        if not tickers:
            return
        random.shuffle(tickers)
        total = len(tickers)

        n_losers = max(0, min(int(n_losers), total))
        n_winners = max(0, min(int(n_winners), total - n_losers))
        if total >= 2:
            # Make sure the day has at least one winner and one loser.
            if n_winners == 0:
                n_winners = 1
                n_losers = min(n_losers, total - 1)
            if n_losers == 0:
                n_losers = 1
                n_winners = max(0, min(n_winners, total - 1))

        for i, ticker in enumerate(tickers):
            s = stocks[ticker]
            if i < n_winners:
                s["drift"] = random.uniform(*DAILY_WINNER_DRIFT)
                s["role"] = "winner"
            elif i < n_winners + n_losers:
                s["drift"] = random.uniform(*DAILY_LOSER_DRIFT)
                s["role"] = "loser"
            else:
                s["drift"] = random.uniform(*DAILY_NEUTRAL_DRIFT)
                s["role"] = "neutral"

    @staticmethod
    def _reroll_vol(stocks: Dict[str, dict], protected: Optional[str], tick_no: int) -> None:
        """Re-roll volatility every VOL_REROLL_TICKS ticks (owner exempt)."""
        if tick_no % VOL_REROLL_TICKS != 0:
            return
        for ticker, s in stocks.items():
            if ticker == protected:
                continue
            # Skewed toward the low end: U^POWER has mean 1/(POWER+1) of MAX_VOL.
            u = random.random() ** VOL_REROLL_POWER
            s["vol"] = MIN_VOL + (MAX_VOL - MIN_VOL) * u

    @staticmethod
    def _effective_vol(s: dict) -> float:
        """Volatility after the damping effect of a larger share float."""
        vol = float(s.get("vol", 0.03))
        initial_shares = int(s.get("initial_shares", 0) or 0)
        issued = int(s.get("shares_issued", 0) or 0)
        if initial_shares > 0 and issued > 0:
            damp = (initial_shares / issued) ** VOL_DAMPING_EXPONENT
            vol *= max(MIN_SHARE_VOL_FACTOR, min(1.0, damp))
        return vol

    @staticmethod
    def _maybe_issue(s: dict, ticker: str, tick_no: int, held: int) -> Optional[dict]:
        """Issue new shares after a big run-up, or buy shares back after a fall.

        `held` is how many shares players hold. Nothing here ever changes a
        player's share count: issuance only dilutes the price, and buybacks are
        capped so the float never drops below `held + 1`.

        Returns an event record if the company acted, otherwise None.
        """
        issued = int(s.get("shares_issued", 0) or 0)
        if issued <= 0:
            return None
        if tick_no < int(s.get("offering_cooldown", 0) or 0):
            return None
        price = float(s["price"])
        issue_price = float(s.get("issue_price", price) or price)
        if issue_price <= 0:
            return None

        if price >= issue_price * OFFERING_TRIGGER_MULT:
            frac = random.uniform(*OFFERING_SIZE)
            new_shares = max(1, int(round(issued * frac)))
            discount = random.uniform(*OFFERING_DISCOUNT)
            # Market value before, plus the proceeds the company actually gets
            # for the new shares (sold at a discount).
            proceeds = new_shares * price * (1.0 - discount)
            total_shares = issued + new_shares
            new_price = max(MIN_PRICE, (price * issued + proceeds) / total_shares)
            s["shares_issued"] = total_shares
            s["price"] = new_price
            s["issue_price"] = new_price
            s["offering_cooldown"] = tick_no + OFFERING_COOLDOWN_TICKS
            return {
                "time": int(time.time()),
                "title": "Secondary offering",
                "ticker": ticker,
                "change": new_price / price - 1.0,
                "detail": (
                    f"{s['name']} issues {new_shares:,} new shares ({frac * 100:.0f}% of the "
                    f"float) at a {discount * 100:.0f}% discount. Existing shares are diluted "
                    f"— nobody's holdings change."
                ),
            }

        if price <= issue_price * BUYBACK_TRIGGER_MULT:
            # Never retire so many that the float would dip below what players
            # hold; they must always be able to sell, and their shares are
            # never bought in against their will.
            headroom = issued - held - 1
            if headroom <= 0:
                return None
            frac = random.uniform(*BUYBACK_SIZE)
            retired = min(headroom, max(1, int(round(issued * frac))))
            if retired <= 0:
                return None
            total_shares = issued - retired
            new_price = max(MIN_PRICE, price * issued / total_shares)
            s["shares_issued"] = total_shares
            s["price"] = new_price
            s["issue_price"] = new_price
            s["offering_cooldown"] = tick_no + OFFERING_COOLDOWN_TICKS
            return {
                "time": int(time.time()),
                "title": "Share buyback",
                "ticker": ticker,
                "change": new_price / price - 1.0,
                "detail": (
                    f"{s['name']} buys back and retires {retired:,} shares "
                    f"({frac * 100:.0f}% of the float). The remaining shares are worth more; "
                    f"holders keep every share they had."
                ),
            }

        return None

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
                s["drift"] = max(
                    MIN_DRIFT, min(MAX_DRIFT, float(s.get("drift", 0.0)) + drift_add)
                )
            if vol_mult != 1.0:
                s["vol"] = max(
                    MIN_VOL, min(MAX_VOL, float(s.get("vol", 0.03)) * vol_mult)
                )

        return {
            "time": int(time.time()),
            "title": tpl["title"],
            "ticker": ticker,
            "change": impact,
            "detail": detail,
        }

    async def _takeover(self, guild, stocks, ticker: str) -> dict:
        """Swallow a runaway company whole: pay every holder out, then delist it.

        Holders receive `buyout_price` per share in credits (no fee) and the
        stock is removed from the listing. Credits are deposited before the
        holding is cleared, so a holder is never left without either.
        """
        s = stocks[ticker]
        name = s["name"]
        premium = random.uniform(*TAKEOVER_PREMIUM)
        buyout_price = s["price"] * (1.0 + premium)

        holders = 0
        paid_total = 0
        member_data = await self.config.all_members(guild)
        for mid in member_data:
            member = guild.get_member(mid)
            if member is None:
                continue
            conf = self.config.member(member)
            holdings = await conf.holdings()
            h = holdings.get(ticker)
            if not h or int(h.get("shares", 0)) <= 0:
                continue
            shares = int(h["shares"])
            payout = max(1, int(round(buyout_price * shares)))
            try:
                await bank.deposit_credits(member, payout)
            except BalanceTooHigh:
                # Their bank is full; leave the position intact rather than
                # taking the shares without paying for them.
                continue
            holdings.pop(ticker, None)
            await conf.holdings.set(holdings)
            holders += 1
            paid_total += payout

        stocks.pop(ticker, None)

        return {
            "time": int(time.time()),
            "title": "Takeover completed",
            "ticker": ticker,
            "change": premium,
            "detail": (
                f"An unknown conglomerate swallows {name} ({ticker}) whole, buying out "
                f"{holders} holder(s) for {paid_total:,} credits at {buyout_price:,.2f} "
                f"per share (+{premium * 100:.0f}% over market). {ticker} is delisted."
            ),
            "secret": True,
        }

    async def _run_secret_trigger(
        self, guild, stocks, tick_no, pending, cooldowns, cooldown_ticks,
        index_hist, triggers_on, owner, exposure_add,
    ):
        """Try to fire one eligible secret-owner trigger.

        None of these touch player holdings except a takeover, which buys every
        holder out at a premium before delisting the company. The rest only
        move prices and the owner's own stock. Returns (event_or_None,
        exposure_added).
        """
        names = [
            n for n in SECRET_TRIGGERS
            if triggers_on.get(n, True) and int(cooldowns.get(n, 0)) <= tick_no
        ]
        random.shuffle(names)
        now = int(time.time())

        for name in names:
            ev = None
            added = 0.0

            if name == "dip_buying":
                if len(index_hist) >= 13 and index_hist[-13] > 0:
                    drop = index_hist[-1] / index_hist[-13] - 1.0
                    if drop <= -0.10:
                        impact = random.uniform(0.06, 0.15)
                        self._apply_impact(stocks, None, impact)
                        if owner:
                            # The owner is the buyer, so it gains the most.
                            self._apply_impact(stocks, owner, impact * 1.5)
                        ev = {
                            "time": now,
                            "title": "Unidentified buyer steps in",
                            "ticker": None,
                            "change": impact,
                            "detail": "A mysterious buyer props up the entire market.",
                            "secret": True,
                        }
                        added = exposure_add

            elif name == "pump_and_dump":
                victims = [t for t in stocks if t != owner]
                if victims:
                    ticker = random.choice(victims)
                    up = random.uniform(0.25, 0.60)
                    self._apply_impact(stocks, ticker, up)
                    pending.append({
                        "due": tick_no + random.randint(2, 4),
                        "ticker": ticker,
                        "impact": -random.uniform(0.30, 0.60),
                        "title": "Mystery seller dumps everything",
                        "detail": f"The mystery buyer unloads every {ticker} share at once.",
                    })
                    if owner:
                        # Booking the pump's profits quietly lifts the owner.
                        self._apply_impact(stocks, owner, random.uniform(0.02, 0.06))
                    ev = {
                        "time": now,
                        "title": "Mysterious buying frenzy",
                        "ticker": ticker,
                        "change": up,
                        "detail": f"Someone is quietly accumulating {ticker}...",
                        "secret": True,
                    }
                    added = exposure_add

            elif name == "bailout":
                doomed = [
                    (t, s) for t, s in stocks.items()
                    if t != owner and s["price"] < 0.25 * self._initial(s)
                ]
                if doomed:
                    ticker, s = min(doomed, key=lambda kv: kv[1]["price"])
                    impact = random.uniform(0.80, 1.50)
                    self._apply_impact(stocks, ticker, impact)
                    if owner:
                        # The rescue comes out of the owner's own pocket.
                        self._apply_impact(stocks, owner, -random.uniform(0.01, 0.03))
                    ev = {
                        "time": now,
                        "title": "Secret bailout",
                        "ticker": ticker,
                        "change": impact,
                        "detail": f"{ticker} is quietly rescued from the brink.",
                        "secret": True,
                    }
                    added = exposure_add

            elif name == "takeover":
                runaway = [
                    (t, s) for t, s in stocks.items()
                    if t != owner and s["price"] >= TAKEOVER_TRIGGER_MULT * self._initial(s)
                ]
                if runaway:
                    ticker, _ = max(runaway, key=lambda kv: kv[1]["price"])
                    ev = await self._takeover(guild, stocks, ticker)
                    if owner:
                        # A profitable acquisition lifts the owner's own stock.
                        self._apply_impact(stocks, owner, random.uniform(0.10, 0.20))
                    added = exposure_add

            elif name == "stealth_tax":
                impact = -random.uniform(0.01, 0.04)
                self._apply_impact(stocks, None, impact)
                if owner:
                    # The owner pockets the skim.
                    self._apply_impact(stocks, owner, random.uniform(0.01, 0.03))
                ev = {
                    "time": now,
                    "title": "Unexplained dip",
                    "ticker": None,
                    "change": impact,
                    "detail": "Nothing to see here. Prices are just... a little lower.",
                    "secret": True,
                }
                added = exposure_add

            if ev:
                cooldowns[name] = tick_no + max(1, int(cooldown_ticks))
                return ev, added

        return None, 0.0

    async def _held_map(self, guild) -> Dict[str, int]:
        """Shares held per ticker by all players in this guild."""
        held: Dict[str, int] = {}
        for mdata in (await self.config.all_members(guild)).values():
            for ticker, h in (mdata.get("holdings") or {}).items():
                n = int(h.get("shares", 0))
                if n > 0:
                    held[ticker] = held.get(ticker, 0) + n
        return held

    # ------------------------------------------------------------------ announce

    @staticmethod
    def _format_announcement(ev: dict) -> str:
        who = "the whole market" if ev.get("ticker") is None else f"**{ev['ticker']}**"
        line = f"📢 **Market event:** {ev['title']} hit {who} ({ev['change'] * 100:+.0f}%)"
        if ev.get("secret"):
            line += " *(unexplained)*"
        detail = ev.get("detail")
        if detail:
            line += f"\n> {detail}"
        return line

    async def _announce_events(self, guild, channel_id, events: List[dict]) -> None:
        """Post newly generated events to the configured announce channel."""
        if not channel_id or not events:
            return
        channel = guild.get_channel(int(channel_id))
        if channel is None or not hasattr(channel, "send"):
            return

        chunk = ""
        for ev in events[-ANNOUNCE_MAX:]:
            line = self._format_announcement(ev)
            if len(chunk) + len(line) + 2 > 1900:
                try:
                    await channel.send(chunk)
                except Exception:
                    return
                chunk = ""
            chunk += line + "\n"
        if chunk:
            try:
                await channel.send(chunk)
            except Exception:
                pass

    async def _sync(self, guild) -> Dict[str, dict]:
        """Advance the simulated market to 'now' and return the stocks dict."""
        conf = self.config.guild(guild)
        data = await conf.all()
        stocks = data["stocks"]
        now = int(time.time())

        n_winners = int(data.get("daily_winners", DAILY_WINNERS))
        n_losers = int(data.get("daily_losers", DAILY_LOSERS))
        owner_ticker = data.get("secret_owner")
        protected = str(owner_ticker).upper() if owner_ticker else None

        if not stocks:
            stocks = seed_stocks()
            self._assign_daily_roles(
                stocks, self._resolve_owner(stocks, owner_ticker), n_winners, n_losers
            )
            await conf.stocks.set(stocks)
            await conf.last_tick.set(now)
            return stocks

        # Shares held by players, used to keep the float honest. Read once per
        # sync; the simulation never writes to member holdings (except a
        # takeover buyout, which pays holders out and removes their position).
        held_map = await self._held_map(guild)

        # Migrate stock entries created before companies had a limited share
        # supply: give each one a float sized from its current price, and never
        # smaller than what players already hold.
        migrated = False
        for ticker, s in stocks.items():
            if "shares_issued" not in s:
                sh = max(default_shares(float(s["price"])), held_map.get(ticker, 0) + 1)
                s["shares_issued"] = sh
                s["initial_shares"] = sh
                s["issue_price"] = float(s["price"])
                s["offering_cooldown"] = 0
                migrated = True

        tick = max(10, int(data["tick_seconds"]))
        last = int(data["last_tick"] or now)
        steps = (now - last) // tick
        if steps <= 0:
            if migrated:
                await conf.stocks.set(stocks)
            return stocks

        steps = min(steps, MAX_CATCHUP_TICKS)

        event_chance = float(data.get("event_chance", DEFAULT_EVENT_CHANCE)) / 100.0
        inflation = float(data.get("inflation_pct", DEFAULT_INFLATION_PCT)) / 100.0
        events = list(data.get("events", []))
        events_changed = False
        new_events: List[dict] = []

        secret_on = bool(data.get("secret_enabled", False))
        secret_chance = float(data.get("secret_chance", SECRET_DEFAULTS["secret_chance"])) / 100.0
        cooldown_ticks = int(data.get("secret_cooldown", SECRET_DEFAULTS["secret_cooldown"]))
        triggers_on = dict(data.get("secret_triggers", SECRET_DEFAULTS["secret_triggers"]))
        pending = list(data.get("secret_pending", []))
        cooldowns = dict(data.get("secret_cooldowns", {}))
        index_hist = list(data.get("index_history", []))
        exposure = float(data.get("secret_exposure", 0.0))
        exposure_add = float(data.get("secret_exposure_add", SECRET_DEFAULTS["secret_exposure_add"]))
        exposure_cap = float(data.get("secret_exposure_cap", SECRET_DEFAULTS["secret_exposure_cap"]))
        leak_chance = float(data.get("secret_leak_chance", SECRET_DEFAULTS["secret_leak_chance"])) / 100.0

        owner = self._resolve_owner(stocks, owner_ticker) if secret_on else None
        secret_state_changed = False
        if secret_on and owner_ticker and owner is None:
            # The designated owner is no longer listed; keep the owner dormant
            # rather than silently attacking a vanished company.
            secret_state_changed = True

        # Log-space bounds of the symmetric price-space step cap.
        step_lo = math.log(1.0 - MAX_STEP)
        step_hi = math.log(1.0 + MAX_STEP)

        day = ticks_per_day(tick)
        tick_no = last // tick

        def record(ev: dict) -> None:
            nonlocal events_changed
            if ev:
                events.append(ev)
                new_events.append(ev)
                events_changed = True

        for _ in range(steps):
            tick_no += 1

            # A new day: reshuffle who is a winner, a loser and who just sits
            # there. The secret owner is skipped and keeps its own drift.
            if tick_no % day == 0:
                self._assign_daily_roles(stocks, protected, n_winners, n_losers)

            # Volatility still wanders on its own clock.
            self._reroll_vol(stocks, protected, tick_no)

            for s in stocks.values():
                price = float(s["price"])
                # A bigger share float quiets the stock down.
                vol = self._effective_vol(s)
                drift = float(s.get("drift", 0.0))

                # `drift` is the intended *median* per-tick growth. Volatility
                # drag subtracts vol^2/2 each tick, so add it back first: the
                # drag cancels and what is left is
                #     r = drift + inflation + vol * N(0, 1)
                # A stock whose compensated drift would be out of bounds
                # saturates at the hard limit.
                eff = max(MIN_DRIFT, min(MAX_DRIFT, drift + 0.5 * vol * vol))
                r = eff + inflation - 0.5 * vol * vol + vol * random.gauss(0.0, 1.0)

                # Clamp the *price* move to +-MAX_STEP, symmetrically. Clamping
                # in log space would be asymmetric in price terms (+82%/-45%
                # for a 0.6 bound) and would slowly pump volatile stocks.
                r = max(step_lo, min(step_hi, r))
                s["price"] = max(MIN_PRICE, price * math.exp(r))

            # Companies act on their own performance: issue shares into a
            # big run-up, buy them back after a collapse. Neither ever changes
            # how many shares a player holds.
            for ticker, s in list(stocks.items()):
                offering = self._maybe_issue(s, ticker, tick_no, held_map.get(ticker, 0))
                if offering:
                    record(offering)

            if stocks:
                index = sum(s["price"] for s in stocks.values()) / len(stocks)
                index_hist.append(index)
                if len(index_hist) > HISTORY_LEN:
                    del index_hist[: len(index_hist) - HISTORY_LEN]

            # Resolve anything the secret owner had queued for this tick.
            if secret_on and pending:
                keep = []
                for p in pending:
                    if int(p["due"]) <= tick_no:
                        self._apply_impact(stocks, p.get("ticker"), float(p["impact"]))
                        record({
                            "time": int(time.time()),
                            "title": p["title"],
                            "ticker": p.get("ticker"),
                            "change": float(p["impact"]),
                            "detail": p.get("detail"),
                            "secret": True,
                        })
                    else:
                        keep.append(p)
                pending = keep

            if event_chance > 0 and random.random() < event_chance:
                record(self._apply_event(stocks))

            # Whistleblower leak: once exposure is at the cap, the secret can
            # spill into public view.
            if secret_on and owner and exposure >= exposure_cap and leak_chance > 0:
                if random.random() < leak_chance:
                    leak_impact = -random.uniform(0.15, 0.35)
                    self._apply_impact(stocks, owner, leak_impact)
                    owner_name = stocks[owner]["name"]
                    record({
                        "time": int(time.time()),
                        "title": "Whistleblower exposes secret owner",
                        "ticker": owner,
                        "change": leak_impact,
                        "detail": (
                            f"Leaked documents reveal that {owner_name} ({owner}) "
                            f"secretly owns the entire market. Shares react badly."
                        ),
                    })
                    exposure = 0.0
                    secret_state_changed = True

            if secret_on and secret_chance > 0:
                if random.random() < secret_chance:
                    ev, added = await self._run_secret_trigger(
                        guild, stocks, tick_no, pending, cooldowns,
                        cooldown_ticks, index_hist, triggers_on, owner,
                        exposure_add,
                    )
                    if ev:
                        record(ev)
                        if owner:
                            exposure = min(exposure_cap * 3, exposure + added)
                            secret_state_changed = True

            for s in stocks.values():
                hist = s.setdefault("history", [])
                hist.append(s["price"])
                if len(hist) > HISTORY_LEN:
                    del hist[: len(hist) - HISTORY_LEN]

        await conf.stocks.set(stocks)
        await conf.last_tick.set(last + steps * tick)
        await conf.index_history.set(index_hist)
        if events_changed:
            await conf.events.set(events[-EVENT_LEN:])
        if secret_on:
            await conf.secret_pending.set(pending)
            await conf.secret_cooldowns.set(cooldowns)
            if secret_state_changed:
                await conf.secret_exposure.set(exposure)

        # Post any newly generated events to the configured channel.
        await self._announce_events(guild, data.get("announce_channel"), new_events)
        return stocks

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
        """Show details, the share float and a chart for one stock."""
        ticker = ticker.upper()
        async with self._lock:
            stocks = await self._sync(ctx.guild)

        s = stocks.get(ticker)
        if not s:
            return await ctx.send(f"`{ticker}` is not listed. Try `{ctx.prefix}market list`.")

        held = await self._held_shares(ctx.guild, ticker)
        offered = int(s.get("shares_issued", 0) or 0)
        hist = s.get("history", [])
        start = hist[0] if hist else s["price"]
        lines = [
            f"**{ticker} — {s['name']}**",
            f"Price: **{fmt_price(s['price'])}** credits",
            f"Change over last {len(hist)} ticks: **{fmt_delta(start, s['price'])}**",
        ]
        if offered > 0:
            available = max(0, offered - held)
            lines.append(
                f"Shares issued: **{offered:,}** — **{held:,}** held by players, "
                f"**{available:,}** available to buy"
            )
        lines += [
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
            if ev.get("secret"):
                line += " *(unexplained)*"
            detail = ev.get("detail")
            if detail:
                line += f"\n> {detail}"
            lines.append(line)
        await ctx.send("**Recent market events**\n" + "\n".join(lines))

    async def _held_shares(self, guild, ticker: str) -> int:
        """How many shares of `ticker` are held by players in this guild."""
        return (await self._held_map(guild)).get(ticker, 0)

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

            # Limited supply: only shares the company has issued and nobody
            # holds yet can be bought.
            offered = int(s.get("shares_issued", 0) or 0)
            if offered > 0:
                held = await self._held_shares(ctx.guild, ticker)
                available = max(0, offered - held)
                if shares > available:
                    if available == 0:
                        return await ctx.send(
                            f"All **{offered:,}** issued **{ticker}** shares are already held — "
                            f"there are none left for sale."
                        )
                    return await ctx.send(
                        f"Only **{available:,}** of the **{offered:,}** issued **{ticker}** "
                        f"shares are left to buy."
                    )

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

    @marketset.command(name="announce", aliases=["channel"])
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_announce(self, ctx, channel: Optional[str] = None):
        """Set the channel where rare market events are announced.

        Use `[p]marketset announce #market` to enable, or `[p]marketset announce off`
        to disable.
        """
        if channel is None or channel.lower() in ("off", "none", "disable", "disabled", "reset"):
            await self.config.guild(ctx.guild).announce_channel.set(None)
            return await ctx.send("Market event announcements disabled.")

        try:
            ch = await commands.TextChannelConverter().convert(ctx, channel)
        except commands.BadArgument:
            return await ctx.send(
                "Give me a channel mention or ID, or `off` to disable announcements."
            )
        if ch.guild != ctx.guild:
            return await ctx.send("That channel isn't in this server.")

        await self.config.guild(ctx.guild).announce_channel.set(ch.id)
        await ctx.send(
            f"Rare market events (incl. offerings, buybacks, takeovers and the secret "
            f"owner's unexplained moves) will be announced in {ch.mention}."
        )

    @marketset.command(name="autosync")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_autosync(self, ctx, state: str = ""):
        """Toggle the hourly background sync that keeps the market moving while idle.

        `[p]marketset autosync off` pauses it for this server; `on` resumes it.
        """
        if not state:
            current = await self.config.guild(ctx.guild).autosync()
            return await ctx.send(
                f"Background sync is **{'on' if current else 'off'}** — when on, this "
                f"server's market is advanced every {AUTOSYNC_SECONDS // 60} minutes "
                f"(events fire and get announced even if nobody is trading)."
            )
        if state.lower() not in ("on", "off", "true", "false", "yes", "no"):
            return await ctx.send("Say `on` or `off`.")
        enabled = state.lower() in ("on", "true", "yes")
        await self.config.guild(ctx.guild).autosync.set(enabled)
        await ctx.send(
            f"Background market sync is now **{'on' if enabled else 'off'}** for this server."
        )

    @marketset.command(name="drift")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_drift(self, ctx, ticker: str, drift: float):
        """Set a stock's drift now (the next day's reshuffle replaces it)."""
        ticker = ticker.upper()
        if not (MIN_DRIFT <= drift <= MAX_DRIFT):
            return await ctx.send(
                f"Drift must be between {MIN_DRIFT} and {MAX_DRIFT} per tick."
            )
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            if ticker not in stocks:
                return await ctx.send(f"`{ticker}` is not listed.")
            stocks[ticker]["drift"] = float(drift)
            stocks[ticker]["role"] = "manual"
            await self.config.guild(ctx.guild).stocks.set(stocks)
        extra = "" if drift >= 0 else " This is a structural loser."
        await ctx.send(
            f"**{ticker}** now drifts **{drift * 100:+.3f}%** per tick before inflation.{extra}\n"
            f"Heads up: drift is re-drawn when the day rolls over, so this only holds "
            f"until then unless `{ticker}` is the secret owner."
        )

    @marketset.command(name="shares")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_shares(self, ctx, ticker: str, shares: int):
        """Set how many shares a company has issued (can't go below shares held)."""
        ticker = ticker.upper()
        if shares < 1:
            return await ctx.send("A company must have at least one share issued.")
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            if ticker not in stocks:
                return await ctx.send(f"`{ticker}` is not listed.")
            held = await self._held_shares(ctx.guild, ticker)
            if shares < held:
                return await ctx.send(
                    f"Players already hold **{held:,}** shares of **{ticker}**, so it "
                    f"can't have fewer than that issued. Nobody's holdings are ever reduced."
                )
            s = stocks[ticker]
            s["shares_issued"] = int(shares)
            s["initial_shares"] = int(shares)
            s["issue_price"] = float(s["price"])
            s["offering_cooldown"] = 0
            await self.config.guild(ctx.guild).stocks.set(stocks)
        await ctx.send(
            f"**{ticker}** now has **{shares:,}** shares issued "
            f"({held:,} held by players, {shares - held:,} available)."
        )

    @marketset.group(name="regime", invoke_without_command=True)
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_regime(self, ctx):
        """Show today's winner/loser roles and when they reshuffle."""
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            data = await self.config.guild(ctx.guild).all()

        if not stocks:
            return await ctx.send("The market is empty.")

        tick = max(10, int(data.get("tick_seconds", DEFAULT_TICK_SECONDS)))
        day = ticks_per_day(tick)
        tick_no = int(data.get("last_tick", 0)) // tick
        remaining = day - (tick_no % day)
        hours = remaining * tick / 3600.0

        buckets = {"winner": [], "loser": [], "neutral": [], "manual": [], "owner": []}
        owner = str(data.get("secret_owner") or "").upper() or None
        for ticker in sorted(stocks):
            if owner and ticker == owner:
                buckets["owner"].append(ticker)
            else:
                buckets.setdefault(stocks[ticker].get("role", "neutral"), []).append(ticker)

        lines = [
            f"Day length: **{day}** ticks ({day * tick / 3600:.1f}h); "
            f"reshuffles in **{remaining}** ticks ({hours:.1f}h)",
            f"Winners today: **{', '.join(buckets['winner']) or '—'}**",
            f"Losers today: **{', '.join(buckets['loser']) or '—'}**",
            f"Sideways: **{', '.join(buckets['neutral']) or '—'}**",
        ]
        if buckets["manual"]:
            lines.append(f"Manually set: **{', '.join(buckets['manual'])}**")
        if buckets["owner"]:
            lines.append(
                f"Secret owner (never reshuffled): **{', '.join(buckets['owner'])}**"
            )
        lines.append(
            f"Assigned per day: **{data.get('daily_winners', DAILY_WINNERS)}** winners, "
            f"**{data.get('daily_losers', DAILY_LOSERS)}** losers, rest sideways."
        )
        await ctx.send("\n".join(lines))

    @marketset_regime.command(name="winners")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_regime_winners(self, ctx, count: int):
        """How many stocks get the winner role each day."""
        if not (0 <= count <= 50):
            return await ctx.send("Count must be between 0 and 50.")
        await self.config.guild(ctx.guild).daily_winners.set(int(count))
        await ctx.send(f"Each day **{count}** stocks will be designated winners.")

    @marketset_regime.command(name="losers")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_regime_losers(self, ctx, count: int):
        """How many stocks get the loser role each day."""
        if not (0 <= count <= 50):
            return await ctx.send("Count must be between 0 and 50.")
        await self.config.guild(ctx.guild).daily_losers.set(int(count))
        await ctx.send(f"Each day **{count}** stocks will be designated losers.")

    @marketset.command(name="stocks", aliases=["params", "audit", "overview"])
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_stocks(self, ctx):
        """Show every stock's hidden simulation parameters and the market settings."""
        async with self._lock:
            stocks = await self._sync(ctx.guild)
            data = await self.config.guild(ctx.guild).all()

        if not stocks:
            return await ctx.send("The market is empty.")

        held_by = await self._held_map(ctx.guild)

        inflation = float(data.get("inflation_pct", DEFAULT_INFLATION_PCT)) / 100.0
        owner = data.get("secret_owner")
        owner = str(owner).upper() if owner else None
        tick = max(10, int(data.get("tick_seconds", DEFAULT_TICK_SECONDS)))
        day = ticks_per_day(tick)
        fee = float(data.get("fee_pct", DEFAULT_FEE_PCT))
        ev_chance = float(data.get("event_chance", DEFAULT_EVENT_CHANCE))
        secret_on = bool(data.get("secret_enabled", False))
        pending = data.get("secret_pending", []) or []
        exposure = float(data.get("secret_exposure", 0.0))
        exposure_cap = float(data.get("secret_exposure_cap", 100.0))
        tick_no = int(data.get("last_tick", 0)) // tick
        remaining = day - (tick_no % day)
        announce_id = data.get("announce_channel")
        announce_ch = None
        if announce_id:
            announce_ch = ctx.guild.get_channel(int(announce_id))
        announce_txt = announce_ch.mention if announce_ch else (
            f"none (id {announce_id} not found)" if announce_id else "off"
        )

        lines = [
            f"{'Ticker':<6} {'Vol':>6} {'Drift':>9} {'+Infl':>8} {'Med':>8} "
            f"{'Shares':>10} {'Held':>5} {'vsInit':>8}  Role",
            "-" * 92,
        ]
        for ticker in sorted(stocks):
            s = stocks[ticker]
            vol = self._effective_vol(s)
            drift = float(s.get("drift", 0.0))
            eff = max(MIN_DRIFT, min(MAX_DRIFT, drift + 0.5 * vol * vol))
            median = drift + inflation                      # typical (median) growth/tick
            expected = eff + inflation + 0.5 * vol * vol    # E[price] growth/tick
            initial = self._initial(s)
            mult = s["price"] / initial if initial > 0 else 0.0
            issued = int(s.get("shares_issued", 0) or 0)
            held_pct = (held_by.get(ticker, 0) / issued * 100.0) if issued else 0.0

            role = "SECRET OWNER" if (owner and ticker == owner) else str(
                s.get("role", "neutral")
            ).upper()
            flags = [role]
            if s["price"] <= MIN_PRICE * 1.001:
                flags.append("AT FLOOR")
            if abs(drift + 0.5 * vol * vol) > MAX_DRIFT:
                flags.append("drift clamped")
            if vol >= MAX_VOL - 1e-9 or vol <= MIN_VOL + 1e-9:
                flags.append("vol clamped")

            lines.append(
                f"{ticker:<6} {vol:>6.3f} {drift * 100:>+8.3f}% {inflation * 100:>+7.3f}% "
                f"{median * 100:>+7.3f}% {issued:>10,} {held_pct:>4.0f}% {mult:>7.2f}x  "
                + ", ".join(flags)
            )

        lines.append("")
        lines.append(
            f"tick {tick}s ({day}/day)  fee {fee:g}%  inflation "
            f"{inflation * 100:.3f}%/tick  events {ev_chance:g}%/tick"
        )
        lines.append(f"announce channel: {announce_txt}")
        lines.append(
            f"background sync: {'on' if data.get('autosync', True) else 'off'} "
            f"(every {AUTOSYNC_SECONDS // 60}m; advances ticks and fires events while idle)"
        )
        lines.append(
            f"day: {data.get('daily_winners', DAILY_WINNERS)} winners / "
            f"{data.get('daily_losers', DAILY_LOSERS)} losers / rest neutral; "
            f"reshuffles in {remaining} ticks"
            + (f"; owner {owner} exempt" if owner else "")
        )
        lines.append(
            f"win drift [{DAILY_WINNER_DRIFT[0] * 100:+.2f}%, {DAILY_WINNER_DRIFT[1] * 100:+.2f}%]/tick  "
            f"lose drift [{DAILY_LOSER_DRIFT[0] * 100:+.2f}%, {DAILY_LOSER_DRIFT[1] * 100:+.2f}%]/tick  "
            f"sideways +-{DAILY_NEUTRAL_DRIFT[1] * 100:.2f}%/tick"
        )
        lines.append(
            f"vol re-roll every {VOL_REROLL_TICKS} ticks in [{MIN_VOL:g}, {MAX_VOL:g}] "
            f"(skew power {VOL_REROLL_POWER:g}); damped by float growth "
            f"(exp {VOL_DAMPING_EXPONENT:g}, floor {MIN_SHARE_VOL_FACTOR:g})"
        )
        lines.append(
            f"supply: issue at {OFFERING_TRIGGER_MULT:g}x issue price "
            f"(+{OFFERING_SIZE[0] * 100:.0f}-{OFFERING_SIZE[1] * 100:.0f}% float, "
            f"{OFFERING_DISCOUNT[0] * 100:.0f}-{OFFERING_DISCOUNT[1] * 100:.0f}% discount); "
            f"buyback at {BUYBACK_TRIGGER_MULT:g}x "
            f"(-{BUYBACK_SIZE[0] * 100:.0f}-{BUYBACK_SIZE[1] * 100:.0f}% float, never below "
            f"shares held + 1); cooldown {OFFERING_COOLDOWN_TICKS} ticks"
        )
        lines.append(
            f"takeover: price at {TAKEOVER_TRIGGER_MULT:g}x listing price or more -> owners "
            f"paid out at +{TAKEOVER_PREMIUM[0] * 100:.0f}-{TAKEOVER_PREMIUM[1] * 100:.0f}% "
            f"over market, then delisted"
        )
        lines.append(
            "holdings are only changed by a player's own buy/sell — except a takeover, "
            "which pays every holder out at a premium before delisting"
        )
        lines.append(
            f"secret owner: {'ON' if secret_on else 'off'}"
            f" (owner {owner or 'generic'}, exposure {exposure:.0f}/{exposure_cap:.0f}, "
            f"{len(pending)} pending)"
        )
        lines.append(
            f"bounds: drift {MIN_DRIFT * 100:+.1f}%..{MAX_DRIFT * 100:+.1f}%/tick, "
            f"vol {MIN_VOL}..{MAX_VOL}, step +-{MAX_STEP * 100:.0f}%/tick, "
            f"floor {MIN_PRICE}"
        )
        lines.append(
            "Med = typical (median) growth/tick after vol drag (drag is compensated, "
            "so drift = median); Held = share of the float held by players"
        )
        await ctx.send("```\n" + "\n".join(lines) + "\n```")

    @marketset.group(name="secret", invoke_without_command=True)
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret(self, ctx):
        """Configure the secret owner of the economy and its triggers."""
        async with self._lock:
            await self._sync(ctx.guild)
        data = await self.config.guild(ctx.guild).all()
        owner = data.get("secret_owner")
        owner_line = (
            f"`{owner}` (listed company)" if owner else "none — generic deep pockets"
        )
        lines = [
            f"Secret owner: **{'enabled' if data['secret_enabled'] else 'disabled'}**",
            f"Owner: {owner_line}",
            f"Chance: **{data['secret_chance']:g}%** per tick",
            f"Cooldown: **{data['secret_cooldown']}** ticks between uses",
            f"Exposure: **{data.get('secret_exposure', 0.0):.0f} / "
            f"{data.get('secret_exposure_cap', 100.0):.0f}** "
            f"(leaks at {data.get('secret_leak_chance', 2.0):g}% per tick once full)",
            f"Pending actions: **{len(data.get('secret_pending', []))}**",
            "Triggers:",
        ]
        for name in SECRET_TRIGGERS:
            on = data["secret_triggers"].get(name, True)
            lines.append(f"- `{name}`: **{'on' if on else 'off'}**")
        await ctx.send("\n".join(lines))

    @marketset_secret.command(name="owner")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_owner(self, ctx, ticker: str):
        """Designate a listed company as the secret owner: `owner ACME` or `owner none`."""
        if ticker.lower() in ("none", "off", "clear"):
            await self.config.guild(ctx.guild).secret_owner.set(None)
            return await ctx.send("Cleared the designated secret owner.")

        ticker = ticker.upper()
        async with self._lock:
            stocks = await self._sync(ctx.guild)
        if ticker not in stocks:
            return await ctx.send(f"`{ticker}` is not listed. Try `{ctx.prefix}market list`.")

        await self.config.guild(ctx.guild).secret_owner.set(ticker)
        await ctx.send(
            f"**{ticker} — {stocks[ticker]['name']}** has been designated the secret owner "
            f"of the economy. It will quietly steer events in its own favour, and it is "
            f"skipped by both the daily winner/loser reshuffle and the volatility re-roll."
        )

    @marketset_secret.command(name="enable")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_enable(self, ctx):
        """Turn the secret owner on."""
        await self.config.guild(ctx.guild).secret_enabled.set(True)
        await ctx.send("The secret owner is now active. Nobody tell the shareholders.")

    @marketset_secret.command(name="disable")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_disable(self, ctx):
        """Turn the secret owner off and clear anything it had queued."""
        await self.config.guild(ctx.guild).secret_enabled.set(False)
        await self.config.guild(ctx.guild).secret_pending.set([])
        await self.config.guild(ctx.guild).secret_cooldowns.set({})
        await self.config.guild(ctx.guild).secret_exposure.set(0.0)
        await ctx.send("The secret owner has gone quiet; pending actions cleared.")

    @marketset_secret.command(name="chance")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_chance(self, ctx, percent_per_tick: float):
        """Per-tick chance that a secret trigger fires, in percent."""
        if not (0.0 <= percent_per_tick <= 100.0):
            return await ctx.send("Chance must be between 0 and 100 percent.")
        await self.config.guild(ctx.guild).secret_chance.set(float(percent_per_tick))
        await ctx.send(
            f"Secret triggers now roll with a **{percent_per_tick:g}%** chance per tick."
        )

    @marketset_secret.command(name="cooldown")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_cooldown(self, ctx, ticks: int):
        """Ticks a trigger must wait before it can fire again."""
        if ticks < 1:
            return await ctx.send("Cooldown must be at least 1 tick.")
        await self.config.guild(ctx.guild).secret_cooldown.set(ticks)
        await ctx.send(f"Secret trigger cooldown set to **{ticks}** ticks.")

    @marketset_secret.command(name="exposure")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_exposure(self, ctx, amount: float):
        """Set how exposed the secret owner currently is (0–300)."""
        if not (0.0 <= amount <= 300.0):
            return await ctx.send("Exposure must be between 0 and 300.")
        await self.config.guild(ctx.guild).secret_exposure.set(float(amount))
        await ctx.send(f"Secret owner exposure set to **{amount:g}**.")

    @marketset_secret.command(name="leakchance")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_leakchance(self, ctx, percent_per_tick: float):
        """Per-tick chance the owner is exposed once exposure is full."""
        if not (0.0 <= percent_per_tick <= 100.0):
            return await ctx.send("Chance must be between 0 and 100 percent.")
        await self.config.guild(ctx.guild).secret_leak_chance.set(float(percent_per_tick))
        await ctx.send(
            f"Once fully exposed, leaks now have a **{percent_per_tick:g}%** chance per tick."
        )

    @marketset_secret.command(name="trigger")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_secret_trigger(self, ctx, name: str, state: str):
        """Switch one trigger on or off: `[p]marketset secret trigger takeover on`."""
        name = name.lower()
        if name not in SECRET_TRIGGERS:
            return await ctx.send(
                "Unknown trigger. Valid ones: " + ", ".join(f"`{t}`" for t in SECRET_TRIGGERS)
            )
        if state.lower() not in ("on", "off", "true", "false", "yes", "no"):
            return await ctx.send("Say `on` or `off`.")
        enabled = state.lower() in ("on", "true", "yes")
        async with self._lock:
            triggers = dict(await self.config.guild(ctx.guild).secret_triggers())
            triggers[name] = enabled
            await self.config.guild(ctx.guild).secret_triggers.set(triggers)
        await ctx.send(f"Trigger `{name}` is now **{'on' if enabled else 'off'}**.")

    # --- stocks --------------------------------------------------------------

    @marketset.command(name="add")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_add(
        self, ctx, ticker: str, price: float, volatility: float = 0.03,
        drift: float = 0.0, *, name: str
    ):
        """List a new stock: `[p]marketset add ACME 120 0.03 0.0005 Acme Anvils`.

        `volatility` is the standard deviation of the per-tick return (0.03 =
        about 3% swings per tick). `price` is in credits. `drift` is the median
        per-tick price growth; negative values make a structural loser. Both are
        only starting values — drift is re-drawn daily, volatility every 20 ticks.
        The opening float is sized so the company starts worth roughly
        $1,000,000; change it afterwards with `[p]marketset shares`.
        """
        ticker = ticker.upper()
        if price < MIN_PRICE:
            return await ctx.send(f"Price must be at least {MIN_PRICE:.2f}.")
        if not (MIN_VOL <= volatility <= MAX_VOL):
            return await ctx.send(
                f"Volatility must be between {MIN_VOL} and {MAX_VOL}."
            )
        if not (MIN_DRIFT <= drift <= MAX_DRIFT):
            return await ctx.send(
                f"Drift must be between {MIN_DRIFT} and {MAX_DRIFT} per tick."
            )
        if not ticker.isalnum() or len(ticker) > 8:
            return await ctx.send("Ticker must be letters/digits only, up to 8 characters.")

        async with self._lock:
            stocks = await self._sync(ctx.guild)
            if ticker in stocks:
                return await ctx.send(f"`{ticker}` is already listed.")
            start = float(price)
            shares = default_shares(start)
            stocks[ticker] = {
                "name": name[:32],
                "price": start,
                "initial": start,
                "vol": float(volatility),
                "drift": float(drift),
                "role": "manual",
                "shares_issued": shares,
                "initial_shares": shares,
                "issue_price": start,
                "offering_cooldown": 0,
                "history": [start],
            }
            await self.config.guild(ctx.guild).stocks.set(stocks)

        await ctx.send(
            f"Listed **{ticker} — {name[:32]}** at **{fmt_price(price)}** credits "
            f"({shares:,} shares issued, vol {volatility:g}, drift {drift:+.3%}/tick)."
        )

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
            owner = await self.config.guild(ctx.guild).secret_owner()
            if owner and str(owner).upper() == ticker:
                await self.config.guild(ctx.guild).secret_owner.set(None)
                await ctx.send(
                    f"Delisted **{ticker}**. It was the designated secret owner, "
                    f"so the owner designation has been cleared. Holders keep their shares."
                )
                return

        await ctx.send(f"Delisted **{ticker}**. Holders keep their shares.")

    @marketset.command(name="reset")
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def marketset_reset(self, ctx):
        """Reset the market to the default stock list (holdings are kept)."""
        async with self._lock:
            stocks = seed_stocks()
            data = await self.config.guild(ctx.guild).all()
            owner_ticker = data.get("secret_owner")
            held_map = await self._held_map(ctx.guild)
            for ticker, s in stocks.items():
                # Never issue fewer shares than players already hold.
                floor = held_map.get(ticker, 0) + 1
                if s["shares_issued"] < floor:
                    s["shares_issued"] = floor
                    s["initial_shares"] = floor
            self._assign_daily_roles(
                stocks,
                self._resolve_owner(stocks, owner_ticker),
                int(data.get("daily_winners", DAILY_WINNERS)),
                int(data.get("daily_losers", DAILY_LOSERS)),
            )
            await self.config.guild(ctx.guild).stocks.set(stocks)
            await self.config.guild(ctx.guild).last_tick.set(int(time.time()))

        await ctx.send(
            "Market reset to the default stocks, today's roles assigned. "
            "Holdings are untouched."
        )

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
