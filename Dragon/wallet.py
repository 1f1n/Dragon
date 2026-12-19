import csv
import os
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from Dragon.net import (
    GmgnApiError, GmgnScraper, cleanAddresses, ensureDir, log, officialApi,
    percent, shorten, toFloat, usd,
)

CHAIN_FOLDERS = {"sol": "Solana", "eth": "Ethereum", "bsc": "BSC"}
BALANCE_FIELDS = {"sol": "sol_balance", "eth": "eth_balance", "bsc": "bnb_balance"}

# Buckets of per-token return over 30 days, used on EVM chains. The old
# buckets skipped 199-200% and 499-500%, so those tokens were never counted.
DISTRIBUTION_BUCKETS = [
    ("-50% +", None, -50),
    ("0% - -50%", -50, 0),
    ("0 - 50%", 0, 50),
    ("50% - 199%", 50, 200),
    ("200% - 499%", 200, 500),
    ("500% - 600%", 500, 600),
    ("600% +", 600, None),
]


def holdingTime(seconds) -> str:
    seconds = toFloat(seconds)
    if seconds is None:
        return "?"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.2f}m"
    return f"{seconds / 3600:.2f}h"


class BulkWalletChecker:
    """PnL, win rate and activity for a list of wallets."""

    chain = "sol"
    tokenDistribution = False

    def __init__(self):
        self.results = []
        self.lock = threading.Lock()
        self.totalGrabbed = 0
        self.skippedWallets = 0
        self.totalFailed = 0
        self.scraper = None

    # -- website --------------------------------------------------------------
    def walletUrl(self, wallet: str, period: str) -> str:
        return f"https://gmgn.ai/defi/quotation/v1/smartmoney/{self.chain}/walletNew/{wallet}?period={period}"

    def getTokenDistro(self, wallet: str):
        url = f"https://gmgn.ai/defi/quotation/v1/rank/{self.chain}/wallets/{wallet}/unique_token_7d?interval=30d"
        data = self.scraper.getData(url, quiet=True)
        tokens = data.get("tokens", []) if isinstance(data, dict) else []
        counts = {name: 0 for name, _, _ in DISTRIBUTION_BUCKETS}
        for token in tokens:
            pnl = toFloat(token.get("total_profit_pnl"))
            if pnl is None:
                continue
            value = pnl * 100
            for name, low, high in DISTRIBUTION_BUCKETS:
                if (low is None or value >= low) and (high is None or value < high):
                    counts[name] += 1
                    break
        return counts

    def fromWebsite(self, wallet: str, skipWallets: bool):
        data7d = self.scraper.getData(self.walletUrl(wallet, "7d"))
        if not isinstance(data7d, dict):
            return "failed"
        if skipWallets and not (toFloat(data7d.get("buy_30d")) or 0) > 0:
            return "skipped"
        # 30d win rate comes from a separate 30d request. The old Solana
        # checker never asked for it, and labelled the 7d figure as the only one.
        data30d = self.scraper.getData(self.walletUrl(wallet, "30d"), quiet=True) or {}
        row = {
            "totalProfitPercent": percent(data7d.get("total_profit_pnl")),
            "7dUSDProfit": usd(data7d.get("realized_profit_7d")),
            "30dUSDProfit": usd(data7d.get("realized_profit_30d")),
            "winrate_7d": percent(data7d.get("winrate")),
            "winrate_30d": percent(data30d.get("winrate")) if isinstance(data30d, dict) else "?",
            "buy_7d": data7d.get("buy_7d", "?"),
            "buy_30d": data7d.get("buy_30d", "?"),
            "averageHoldingTime": holdingTime(data7d.get("avg_holding_peroid", data7d.get("avg_holding_period"))),
            "balance": f"{toFloat(data7d.get(BALANCE_FIELDS[self.chain])):.2f}"
                       if toFloat(data7d.get(BALANCE_FIELDS[self.chain])) is not None else "?",
            "tags": ", ".join(data7d.get("tags") or []),
            "_sort": toFloat(data7d.get("realized_profit_30d")) or 0.0,
        }
        if self.tokenDistribution:
            row.update(self.getTokenDistro(wallet))
        return row

    # -- official API ---------------------------------------------------------
    def fromOfficial(self, api, wallet: str, skipWallets: bool, activeWallets=None):
        if skipWallets and activeWallets is not None and wallet not in activeWallets:
            return "skipped"
        stats7d = api.walletStats(self.chain, wallet, "7d")
        stats30d = api.walletStats(self.chain, wallet, "30d")
        if skipWallets and activeWallets is None and not (toFloat(stats30d.get("buy_count")) or 0) > 0:
            return "skipped"
        common = stats30d.get("common") or stats7d.get("common") or {}
        tags = common.get("tags") or []
        return {
            "totalProfitPercent": percent(stats30d.get("pnl")),
            "7dUSDProfit": usd(stats7d.get("realized_profit")),
            "30dUSDProfit": usd(stats30d.get("realized_profit")),
            "winrate_7d": percent(stats7d.get("winrate")),
            "winrate_30d": percent(stats30d.get("winrate")),
            "buy_7d": stats7d.get("buy_count", "?"),
            "buy_30d": stats30d.get("buy_count", "?"),
            "averageHoldingTime": holdingTime(stats30d.get("avg_holding_period")),
            "balance": "?",
            "tags": ", ".join(tags) if isinstance(tags, list) else str(tags),
            "_sort": toFloat(stats30d.get("realized_profit")) or 0.0,
        }

    def activeWallets(self, api, wallets):
        """One batch call per 100 wallets to find those that traded in 30 days.

        Lets "skip inactive wallets" drop dead wallets without a request each.
        """
        active = set()
        try:
            for start in range(0, len(wallets), 100):
                for row in api.walletProfits(self.chain, wallets[start:start + 100], "30d"):
                    if (toFloat(row.get("buy")) or 0) > 0:
                        active.add(row.get("wallet_address"))
        except GmgnApiError as error:
            log(f"Could not batch-filter inactive wallets ({error}); checking each one.")
            return None
        log(f"{len(active)} of {len(wallets)} wallets traded in the last 30 days.")
        return active

    # -- driver ---------------------------------------------------------------
    def getWalletData(self, wallet: str, skipWallets: bool, useProxies=False, activeWallets=None):
        api = officialApi()
        result = None
        if api:
            try:
                result = self.fromOfficial(api, wallet, skipWallets, activeWallets)
            except GmgnApiError as error:
                log(f"Official API failed for {wallet} ({error}), using the website instead.")
        if result is None:
            if self.scraper is None:
                self.scraper = GmgnScraper(useProxies, chain=self.chain)
            result = self.fromWebsite(wallet, skipWallets)

        with self.lock:
            if result == "skipped":
                self.skippedWallets += 1
                return None
            if result == "failed":
                self.totalFailed += 1
                return None
            self.totalGrabbed += 1
            log(f"Grabbed data for {wallet} ({self.totalGrabbed})")
        result["wallet"] = wallet
        result["directLink"] = f"https://gmgn.ai/{self.chain}/address/{wallet}"
        return result

    def fetchWalletData(self, wallets, threads=10, skipWallets=False, useProxies=False):
        wallets = cleanAddresses(wallets, self.chain)
        if not wallets:
            log("No valid wallet addresses to check.")
            return
        self.scraper = GmgnScraper(useProxies, chain=self.chain)
        api = officialApi()
        active = self.activeWallets(api, wallets) if (api and skipWallets) else None

        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(wallets)))) as executor:
            futures = [executor.submit(self.getWalletData, wallet, skipWallets, useProxies, active)
                       for wallet in wallets]
            for future in as_completed(futures):
                result = future.result()
                if result is not None:
                    self.results.append(result)

        log(f"Done: {self.totalGrabbed} checked, {self.skippedWallets} skipped as inactive, "
            f"{self.totalFailed} failed.")
        self.save(wallets)

    def save(self, wallets):
        if not self.results:
            log("No wallet data to save.")
            return
        # Most profitable wallets first, so the best finds are at the top of the file.
        self.results.sort(key=lambda row: row.get("_sort", 0.0), reverse=True)
        columns = {}
        for row in self.results:
            columns.update(dict.fromkeys(key for key in row if key not in ("wallet", "_sort", "directLink")))
        header = ["Identifier"] + list(columns) + ["directLink"]
        folder = ensureDir(os.path.join("Dragon", "data", CHAIN_FOLDERS[self.chain], "BulkWallet"))
        filename = f"wallets_{shorten(wallets[0])}_{random.randint(1111, 9999)}.csv"
        with open(os.path.join(folder, filename), "w", newline="", encoding="utf-8") as outfile:
            writer = csv.writer(outfile)
            writer.writerow(header)
            for row in self.results:
                writer.writerow([row["wallet"]] + [row.get(column, "") for column in header[1:]])
        log(f"Saved data for {len(self.results)} wallets to {filename}")


class EthBulkWalletChecker(BulkWalletChecker):
    chain = "eth"
    tokenDistribution = True


class BscBulkWalletChecker(BulkWalletChecker):
    chain = "bsc"
    tokenDistribution = True
