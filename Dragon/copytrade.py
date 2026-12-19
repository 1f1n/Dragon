"""Copy Trade Finder: which wallets make money, and would you make money copying them?

A wallet can be a great trader and still be useless to copy. If it buys in the
launch block, flips in a few seconds or makes 3% per trade, by the time your
copy lands it has already sold, and slippage and fees eat the rest. So every
wallet gets two scores:

* Track record (0-100): is the profit real skill? Win rate, return on the
  money it puts in, how rarely it takes big losses, whether it is still
  winning this week, and whether there are enough trades to judge.
* Copyability (0-100): can a follower capture that profit? How long it holds,
  how fast and how early it trades, and the return left after your delay,
  slippage and fees ("est. copy ROI").

Wallets that fail a hard rule (bots, snipers, token creators, losing money,
too few trades, negative copy ROI) are marked SKIP with the reason. The rest
are COPY (strong on both scores) or WATCH.

Candidates come from the top traders of tokens you give it, from a wallet
list, or (with a GMGN API key) from GMGN's smart money and KOL trade feeds.
"""

import csv
import math
import os
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from Dragon.net import (
    GmgnApiError, GmgnScraper, cleanAddresses, ensureDir, log, officialApi,
    shorten, toFloat,
)
from Dragon.traders import TopTraders, EthTopTraders, BscTopTraders

CHAIN_FOLDERS = {"sol": "Solana", "eth": "Ethereum", "bsc": "BSC"}
TOP_TRADERS = {"sol": TopTraders, "eth": EthTopTraders, "bsc": BscTopTraders}

# GMGN wallet tags that mean the profit cannot be copied.
UNCOPYABLE_TAGS = {
    "sandwich_bot": "MEV sandwich bot",
    "sniper": "launch sniper (buys in the first blocks)",
    "bundler": "bundles buys with the token creator",
    "dev": "token creator",
}


@dataclass
class Settings:
    minProfit30d: float = 500.0     # USD realised in 30 days
    minTrades: int = 8              # tokens traded in 30 days
    maxBuys30d: int = 3000          # ~100 buys a day is bot territory
    minHoldSeconds: float = 60.0    # average hold below this cannot be followed
    latencySeconds: float = 3.0     # how long after the wallet your copy lands
    slippage: float = 0.03          # per side
    botFee: float = 0.01            # copy-trade bot fee, per side
    txFeeUsd: float = 0.30          # gas / priority fee per transaction, USD


@dataclass
class WalletProfile:
    wallet: str
    realized30d: Optional[float] = None
    realized7d: Optional[float] = None
    roi30d: Optional[float] = None          # realised profit / money put in
    winrate30d: Optional[float] = None
    winrate7d: Optional[float] = None
    buys30d: Optional[float] = None
    sells30d: Optional[float] = None
    tokens30d: Optional[float] = None
    avgHoldSeconds: Optional[float] = None
    avgBuyUsd: Optional[float] = None
    bigWins: Optional[float] = None         # tokens with 2x or more
    bigLosses: Optional[float] = None       # tokens that lost more than 50%
    createdTokens: float = 0.0
    tags: List[str] = field(default_factory=list)
    name: str = ""
    followers: Optional[float] = None
    # From recent activity, when available.
    fastFlipRate: Optional[float] = None    # share of positions sold within 5s of buying
    earlyEntryRate: Optional[float] = None  # share of buys under $100k market cap
    medianEntryMcap: Optional[float] = None
    foundOnTokens: int = 0                  # how many of your tokens it was a top trader on


def pick(data: Dict[str, Any], *keys) -> Optional[float]:
    for key in keys:
        value = toFloat(data.get(key)) if isinstance(data, dict) else None
        if value is not None:
            return value
    return None


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


# --------------------------------------------------------------------------
# Building a profile from GMGN data
# --------------------------------------------------------------------------

def profileFromOfficial(wallet: str, stats7d: Dict[str, Any], stats30d: Dict[str, Any]) -> WalletProfile:
    """From /v1/user/wallet_stats (7d and 30d)."""
    pnl = stats30d.get("pnl_stat") or {}
    pnl7 = stats7d.get("pnl_stat") or {}
    common = stats30d.get("common") or stats7d.get("common") or {}
    realized = pick(stats30d, "realized_profit")
    cost = pick(stats30d, "total_cost", "bought_cost")
    buys = pick(stats30d, "buy_count", "buy")
    roi = pick(stats30d, "pnl", "realized_profit_pnl")
    if roi is None and realized is not None and cost:
        roi = realized / cost
    tags = common.get("tags") or []
    return WalletProfile(
        wallet=wallet,
        realized30d=realized,
        realized7d=pick(stats7d, "realized_profit"),
        roi30d=roi,
        winrate30d=pick(pnl, "winrate") if pick(pnl, "winrate") is not None else pick(stats30d, "winrate"),
        winrate7d=pick(pnl7, "winrate") if pick(pnl7, "winrate") is not None else pick(stats7d, "winrate"),
        buys30d=buys,
        sells30d=pick(stats30d, "sell_count", "sell"),
        tokens30d=pick(pnl, "token_num"),
        avgHoldSeconds=pick(pnl, "avg_holding_period") or pick(stats30d, "avg_holding_period"),
        avgBuyUsd=(cost / buys) if cost and buys else None,
        bigWins=_sum(pick(pnl, "pnl_gt_5x_num"), pick(pnl, "pnl_2x_5x_num")),
        bigLosses=pick(pnl, "pnl_lt_nd5_num", "pnl_lt_minus_dot5_num"),
        createdTokens=pick(common, "created_token_count") or 0.0,
        tags=[str(t) for t in tags] if isinstance(tags, list) else [str(tags)],
        name=str(common.get("twitter_username") or common.get("name") or common.get("ens") or ""),
        followers=pick(common, "follow_count"),
    )


def profileFromWebsite(wallet: str, data7d: Dict[str, Any], data30d: Dict[str, Any]) -> WalletProfile:
    """From the website's walletNew endpoint (period=7d and period=30d)."""
    realized = pick(data30d, "realized_profit_30d", "realized_profit")
    buys = pick(data30d, "buy_30d", "buy")
    return WalletProfile(
        wallet=wallet,
        realized30d=realized,
        realized7d=pick(data7d, "realized_profit_7d", "realized_profit"),
        roi30d=pick(data30d, "pnl_30d", "realized_profit_pnl", "total_profit_pnl"),
        winrate30d=pick(data30d, "winrate"),
        winrate7d=pick(data7d, "winrate"),
        buys30d=buys,
        sells30d=pick(data30d, "sell_30d", "sell"),
        tokens30d=pick(data30d, "token_num"),
        avgHoldSeconds=pick(data30d, "avg_holding_peroid", "avg_holding_period"),
        avgBuyUsd=pick(data30d, "token_avg_cost"),
        bigWins=_sum(pick(data30d, "pnl_gt_5x_num"), pick(data30d, "pnl_2x_5x_num")),
        bigLosses=pick(data30d, "pnl_lt_minus_dot5_num", "pnl_lt_nd5_num"),
        tags=[str(t) for t in (data30d.get("tags") or data7d.get("tags") or [])],
        name=str(data30d.get("twitter_username") or data30d.get("name") or ""),
    )


def _sum(*values) -> Optional[float]:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def applyActivity(profile: WalletProfile, activities: Iterable[Dict[str, Any]]) -> None:
    """Fast-flip and early-entry rates from a page of recent buys and sells."""
    mcaps = []
    byToken = defaultdict(list)
    for row in activities or []:
        kind = str(row.get("event_type") or row.get("type") or "").lower()
        if kind not in ("buy", "sell"):
            continue
        token = row.get("token") or {}
        byToken[token.get("address") or row.get("token_address")].append((toFloat(row.get("timestamp")) or 0.0, kind))
        if kind == "buy":
            supply = toFloat(token.get("total_supply"))
            price = toFloat(row.get("price_usd"))
            if supply and price:
                mcaps.append(price * supply)

    pairs = fast = 0
    for events in byToken.values():
        lastBuy = None
        for timestamp, kind in sorted(events):
            if kind == "buy":
                lastBuy = timestamp
            elif lastBuy is not None:
                pairs += 1
                if timestamp - lastBuy <= 5:
                    fast += 1
                lastBuy = None
    if pairs:
        profile.fastFlipRate = fast / pairs
    if mcaps:
        mcaps.sort()
        profile.earlyEntryRate = sum(1 for m in mcaps if m < 100_000) / len(mcaps)
        profile.medianEntryMcap = mcaps[len(mcaps) // 2]


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

def weighted(factors: Dict[str, tuple]) -> Optional[int]:
    """0-100 from {name: (value or None, weight)}; unknown factors are left out."""
    known = [(clamp(v), w) for v, w in factors.values() if v is not None]
    if not known:
        return None
    return round(100 * sum(v * w for v, w in known) / sum(w for _, w in known))


def estimateCopyRoi(profile: WalletProfile, settings: Settings) -> Optional[float]:
    """What a follower keeps per unit traded, after delay, slippage and fees."""
    if profile.roi30d is None:
        return None
    walletRoi = clamp(profile.roi30d, -0.9, 3.0)
    early = profile.earlyEntryRate if profile.earlyEntryRate is not None else 0.5
    # Low-cap tokens move about 1%/s right after a smart wallet buys; less for later entries.
    drift = min(0.5, settings.latencySeconds * 0.01 * (0.3 + 0.7 * early))
    # A long hold makes the entry delay matter less: the move is spread over the whole trade.
    if profile.avgHoldSeconds:
        drift *= clamp(600.0 / profile.avgHoldSeconds, 0.25, 1.0)
    trading = 2 * (settings.slippage + settings.botFee)
    gas = (2 * settings.txFeeUsd / profile.avgBuyUsd) if profile.avgBuyUsd else 0.0
    return walletRoi - drift - trading - gas


def scoreWallet(profile: WalletProfile, settings: Settings = None) -> Dict[str, Any]:
    settings = settings or Settings()
    p = profile
    trades = p.tokens30d if p.tokens30d is not None else p.buys30d
    copyRoi = estimateCopyRoi(p, settings)

    reasons = []
    if p.realized30d is None:
        reasons.append("no 30d profit data")
    elif p.realized30d < settings.minProfit30d:
        reasons.append(f"30d realised profit ${p.realized30d:,.0f} is under ${settings.minProfit30d:,.0f}")
    if trades is not None and trades < settings.minTrades:
        reasons.append(f"only {trades:.0f} trades in 30d, too few to tell skill from luck")
    if p.buys30d is not None and p.buys30d > settings.maxBuys30d:
        reasons.append(f"{p.buys30d:,.0f} buys in 30d looks like a bot")
    if p.avgHoldSeconds is not None and 0 < p.avgHoldSeconds < settings.minHoldSeconds:
        reasons.append(f"holds {p.avgHoldSeconds:.0f}s on average, too fast to copy")
    if p.fastFlipRate is not None and p.fastFlipRate >= 0.3:
        reasons.append(f"{p.fastFlipRate:.0%} of positions sold within 5s of buying")
    for tag in p.tags:
        if tag in UNCOPYABLE_TAGS:
            reasons.append(f"tagged {UNCOPYABLE_TAGS[tag]}")
    if p.createdTokens and trades and p.createdTokens > 0.5 * trades:
        reasons.append(f"created {p.createdTokens:.0f} of the tokens it trades")
    if (p.realized7d is not None and p.realized30d and p.realized7d < 0
            and -p.realized7d > 0.5 * p.realized30d):
        reasons.append(f"lost ${-p.realized7d:,.0f} in the last 7d, giving back its gains")
    if copyRoi is not None and copyRoi <= 0:
        reasons.append(f"copying would lose {copyRoi:.0%} per trade after delay, slippage and fees")

    bigLossShare = (p.bigLosses / trades) if (p.bigLosses is not None and trades) else None
    recent = None
    if p.realized7d is not None and p.realized30d:
        recent = 1.0 if p.realized7d >= 0 else 1 + p.realized7d / abs(p.realized30d)
        if p.winrate7d is not None and p.winrate30d:
            recent = 0.5 * recent + 0.5 * clamp(p.winrate7d / p.winrate30d)
    track = weighted({
        "winrate": (None if p.winrate30d is None else (p.winrate30d - 0.25) / 0.4, 0.2),
        "roi": (None if p.roi30d is None else p.roi30d / 0.5, 0.2),
        "discipline": (None if bigLossShare is None else 1 - 2 * bigLossShare, 0.2),
        "recent": (recent, 0.2),
        "sample": (None if trades is None else (trades - 5) / 45, 0.2),
    })

    hold = None
    if p.avgHoldSeconds:
        # 30s -> 0, 6h -> 1 on a log scale.
        hold = math.log10(max(p.avgHoldSeconds, 1) / 30) / math.log10(21600 / 30)
    copy = weighted({
        "hold": (hold, 0.25),
        "edge": (None if copyRoi is None else copyRoi / 0.3, 0.3),
        "pace": (None if p.buys30d is None else 1 - p.buys30d / settings.maxBuys30d, 0.15),
        "entry": (None if p.earlyEntryRate is None else 1 - p.earlyEntryRate, 0.15),
        "flip": (None if p.fastFlipRate is None else 1 - 2 * p.fastFlipRate, 0.15),
    })

    if reasons:
        verdict = "SKIP"
    elif (track or 0) >= 60 and (copy or 0) >= 55:
        verdict = "COPY"
    else:
        verdict = "WATCH"
    overall = round(0.4 * (track or 0) + 0.6 * (copy or 0))
    return {
        "verdict": verdict,
        "score": overall,
        "trackScore": track,
        "copyScore": copy,
        "estCopyRoi": copyRoi,
        "reasons": reasons,
        "style": styleOf(p),
    }


def styleOf(p: WalletProfile) -> str:
    notes = []
    if p.avgHoldSeconds:
        if p.avgHoldSeconds >= 86400:
            notes.append("swing (holds days)")
        elif p.avgHoldSeconds >= 3600:
            notes.append("holds hours")
        elif p.avgHoldSeconds >= 300:
            notes.append("holds minutes")
        else:
            notes.append("scalper")
    if p.winrate30d is not None and p.winrate30d >= 0.6:
        notes.append("high win rate")
    elif (p.winrate30d is not None and p.winrate30d < 0.35 and p.bigWins and p.tokens30d
          and p.bigWins / p.tokens30d >= 0.05):
        notes.append("few big hits")
    if p.avgBuyUsd and p.avgBuyUsd >= 5000:
        notes.append("whale sizing")
    if p.earlyEntryRate is not None and p.earlyEntryRate >= 0.7:
        notes.append("buys very early")
    for tag in ("smart_degen", "kol", "pump_smart"):
        if tag in p.tags:
            notes.append(tag)
    return ", ".join(notes)


# --------------------------------------------------------------------------
# The finder
# --------------------------------------------------------------------------

class CopyTradeFinder:
    chain = "sol"

    def __init__(self, settings: Settings = None):
        self.settings = settings or Settings()
        self.scraper = None
        self.lock = threading.Lock()
        self.foundOn = defaultdict(int)
        self.failed = 0

    # -- candidates -----------------------------------------------------------
    def candidatesFromTokens(self, contracts, threads=10, useProxies=False) -> List[str]:
        """Profitable top traders of each token; wallets on several tokens first."""
        contracts = cleanAddresses(contracts, self.chain)
        traders = TOP_TRADERS[self.chain]()
        traders.scraper = GmgnScraper(useProxies, chain=self.chain)
        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(contracts) or 1))) as executor:
            futures = {executor.submit(traders.fetchTopTraders, c, useProxies): c for c in contracts}
            for future in as_completed(futures):
                traders.collect(futures[future], future.result() or [])
        for address, count in traders.addressFrequency.items():
            self.foundOn[address] = count
        return sorted(traders.allAddresses, key=lambda a: -traders.addressFrequency[a])

    def candidatesFromFeeds(self) -> List[str]:
        """Wallets in GMGN's smart money and KOL trade feeds (needs GMGN_API_KEY)."""
        api = officialApi()
        if not api:
            log("The smart money feed needs GMGN_API_KEY in .env.")
            return []
        wallets = []
        for name, method in (("smart money", api.smartMoneyTrades), ("KOL", api.kolTrades)):
            try:
                rows = method(self.chain)
            except GmgnApiError as error:
                log(f"Could not read the {name} feed ({error}).")
                continue
            makers = [row.get("maker") or (row.get("maker_info") or {}).get("address") for row in rows]
            makers = [m for m in makers if m]
            log(f"{len(set(makers))} wallets in the {name} feed.")
            wallets.extend(makers)
        return list(dict.fromkeys(wallets))

    def prefilter(self, wallets: List[str], limit: int) -> List[str]:
        """With an API key, drop wallets that lost money in 30d using batch calls of 100."""
        api = officialApi()
        if not api or len(wallets) <= 1:
            return wallets[:limit]
        profits = {}
        try:
            for start in range(0, len(wallets), 100):
                for row in api.walletProfits(self.chain, wallets[start:start + 100], "30d"):
                    profits[row.get("wallet_address")] = toFloat(row.get("realized_profit")) or 0.0
        except GmgnApiError as error:
            log(f"Could not batch-check profits ({error}); checking each wallet.")
            return wallets[:limit]
        kept = [w for w in wallets if profits.get(w, 0.0) >= self.settings.minProfit30d]
        # Wallets found on several of your tokens first, then by profit.
        kept.sort(key=lambda w: (-self.foundOn.get(w, 0), -profits.get(w, 0.0)))
        log(f"{len(kept)} of {len(wallets)} wallets made at least "
            f"${self.settings.minProfit30d:,.0f} in 30 days.")
        return kept[:limit]

    # -- one wallet -----------------------------------------------------------
    def websiteData(self, wallet: str, period: str):
        url = f"https://gmgn.ai/defi/quotation/v1/smartmoney/{self.chain}/walletNew/{wallet}?period={period}"
        data = self.scraper.getData(url, quiet=period == "7d")
        return data if isinstance(data, dict) else None

    def websiteActivity(self, wallet: str):
        url = (f"https://gmgn.ai/api/v1/wallet_activity/{self.chain}"
               f"?type=buy&type=sell&wallet={wallet}&limit=100")
        data = self.scraper.getData(url, quiet=True)
        return data.get("activities", []) if isinstance(data, dict) else []

    def profile(self, wallet: str) -> Optional[WalletProfile]:
        api = officialApi()
        if api:
            try:
                profile = profileFromOfficial(wallet, api.walletStats(self.chain, wallet, "7d"),
                                              api.walletStats(self.chain, wallet, "30d"))
                try:
                    applyActivity(profile, api.walletActivity(self.chain, wallet))
                except GmgnApiError:
                    pass
                return profile
            except GmgnApiError as error:
                log(f"Official API failed for {wallet} ({error}), using the website instead.")
        data30d = self.websiteData(wallet, "30d")
        if data30d is None:
            return None
        profile = profileFromWebsite(wallet, self.websiteData(wallet, "7d") or {}, data30d)
        applyActivity(profile, self.websiteActivity(wallet))
        return profile

    def analyse(self, wallet: str) -> Optional[Dict[str, Any]]:
        profile = self.profile(wallet)
        if profile is None:
            with self.lock:
                self.failed += 1
            return None
        profile.foundOnTokens = self.foundOn.get(wallet, 0)
        result = scoreWallet(profile, self.settings)
        result["profile"] = profile
        return result

    # -- driver ---------------------------------------------------------------
    def run(self, wallets, threads=10, useProxies=False, maxWallets=100):
        self.scraper = self.scraper or GmgnScraper(useProxies, chain=self.chain)
        wallets = cleanAddresses(wallets, self.chain)
        if not wallets:
            log("No candidate wallets to check.")
            return []
        wallets = self.prefilter(wallets, maxWallets)
        log(f"Scoring {len(wallets)} wallets for copy trading...")

        results = []
        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(wallets) or 1))) as executor:
            for future in as_completed([executor.submit(self.analyse, w) for w in wallets]):
                result = future.result()
                if result is not None:
                    results.append(result)

        order = {"COPY": 0, "WATCH": 1, "SKIP": 2}
        results.sort(key=lambda r: (order[r["verdict"]], -r["score"]))
        self.report(results)
        if results:
            self.save(results, wallets)
        return results

    def findFromTokens(self, contracts, threads=10, useProxies=False, maxWallets=100):
        self.scraper = GmgnScraper(useProxies, chain=self.chain)
        candidates = self.candidatesFromTokens(contracts, threads, useProxies)
        log(f"{len(candidates)} profitable top traders found across the tokens.")
        return self.run(candidates, threads, useProxies, maxWallets)

    def findFromFeeds(self, threads=10, useProxies=False, maxWallets=100):
        return self.run(self.candidatesFromFeeds(), threads, useProxies, maxWallets)

    # -- output ---------------------------------------------------------------
    def report(self, results):
        counts = defaultdict(int)
        for r in results:
            counts[r["verdict"]] += 1
        log(f"Done: {counts['COPY']} to copy, {counts['WATCH']} to watch, {counts['SKIP']} skipped, "
            f"{self.failed} could not be fetched.")
        best = [r for r in results if r["verdict"] != "SKIP"][:10]
        if not best:
            log("No wallet passed the copy-trade checks.")
            return
        print(f"\n{'Wallet':<14}{'Verdict':<8}{'Score':>6}{'Track':>7}{'Copy':>6}{'30d profit':>13}"
              f"{'Win':>6}{'Copy ROI':>10}  Style")
        for r in best:
            p = r["profile"]
            print(f"{shorten(p.wallet):<14}{r['verdict']:<8}{r['score']:>6}{_n(r['trackScore']):>7}"
                  f"{_n(r['copyScore']):>6}{_usd(p.realized30d):>13}{_pct(p.winrate30d):>6}"
                  f"{_pct(r['estCopyRoi']):>10}  {r['style']}")
        print()

    def save(self, results, wallets):
        folder = ensureDir(os.path.join("Dragon", "data", CHAIN_FOLDERS[self.chain], "CopyTrade"))
        identifier = shorten(wallets[0])
        csvPath = os.path.join(folder, f"copyTrade_{identifier}.csv")
        header = ["wallet", "verdict", "score", "trackScore", "copyScore", "estCopyRoi",
                  "realized30d", "realized7d", "roi30d", "winrate30d", "winrate7d", "tokens30d",
                  "buys30d", "avgHold", "avgBuyUsd", "fastFlipRate", "earlyEntryRate",
                  "foundOnTokens", "style", "tags", "name", "reasons", "link"]
        with open(csvPath, "w", newline="", encoding="utf-8") as outfile:
            writer = csv.writer(outfile)
            writer.writerow(header)
            for r in results:
                p = r["profile"]
                writer.writerow([
                    p.wallet, r["verdict"], r["score"], _n(r["trackScore"]), _n(r["copyScore"]),
                    _pct(r["estCopyRoi"]), _usd(p.realized30d), _usd(p.realized7d), _pct(p.roi30d),
                    _pct(p.winrate30d), _pct(p.winrate7d), _n(p.tokens30d), _n(p.buys30d),
                    _duration(p.avgHoldSeconds), _usd(p.avgBuyUsd), _pct(p.fastFlipRate),
                    _pct(p.earlyEntryRate), p.foundOnTokens, r["style"], ", ".join(p.tags), p.name,
                    "; ".join(r["reasons"]), f"https://gmgn.ai/{self.chain}/address/{p.wallet}",
                ])
        picks = [r["profile"].wallet for r in results if r["verdict"] == "COPY"]
        txtPath = os.path.join(folder, f"copyTradeWallets_{identifier}.txt")
        with open(txtPath, "w") as fileObj:
            fileObj.writelines(f"{w}\n" for w in picks)
        log(f"Saved {len(results)} scored wallets to {csvPath}")
        log(f"Saved {len(picks)} wallets worth copying to {txtPath}")


class EthCopyTradeFinder(CopyTradeFinder):
    chain = "eth"


class BscCopyTradeFinder(CopyTradeFinder):
    chain = "bsc"


def _n(value) -> str:
    return "?" if value is None else f"{value:.0f}"


def _pct(value) -> str:
    return "?" if value is None else f"{value * 100:.0f}%"


def _usd(value) -> str:
    return "?" if value is None else f"${value:,.0f}"


def _duration(seconds) -> str:
    if not seconds:
        return "?"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"
