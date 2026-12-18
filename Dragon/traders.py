import json
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from Dragon.net import (
    GmgnApiError, GmgnScraper, cleanAddresses, ensureDir, log, officialApi,
    shorten, toFloat, usd,
)

CHAIN_FOLDERS = {"sol": "Solana", "eth": "Ethereum", "bsc": "BSC"}


def traderRow(trader: dict) -> dict:
    """Normalise one trader/holder row from either the website or the official API."""
    cost = trader.get("total_cost", trader.get("history_bought_cost"))
    realized = toFloat(trader.get("realized_profit")) or 0.0
    unrealized = toFloat(trader.get("unrealized_profit")) or 0.0
    multiplier = toFloat(trader.get("profit_change"))
    if multiplier is None and toFloat(cost):
        multiplier = (realized + unrealized) / toFloat(cost)
    return {
        "boughtUsd": usd(cost),
        "totalProfit": usd(realized),
        "unrealizedProfit": usd(unrealized),
        "multiplier": f"{multiplier:.2f}x" if multiplier is not None else "?",
        "buys": str(trader.get("buy_tx_count_cur", trader.get("buy_count", "?"))),
        "sells": str(trader.get("sell_tx_count_cur", trader.get("sell_count", "?"))),
        "tags": trader.get("tags") or trader.get("maker_token_tags") or [],
        "_profit": realized + unrealized,
    }


class TopTraders:
    """Top 100 traders of each token, and the wallets that show up on several tokens."""

    chain = "sol"
    kind = "TopTraders"
    label = "top traders"

    def __init__(self):
        self.allData = {}
        self.allAddresses = set()
        self.addressFrequency = defaultdict(int)
        self.totalTraders = 0
        self.scraper = None

    # -- fetching -------------------------------------------------------------
    def websiteUrl(self, contractAddress: str) -> str:
        return (f"https://gmgn.ai/vas/api/v1/token_traders/{self.chain}/{contractAddress}"
                f"?orderby=realized_profit&direction=desc&limit=100")

    def fetchOfficial(self, api, contractAddress: str):
        return api.topTraders(self.chain, contractAddress, limit=100, orderBy="profit")

    def fetchTopTraders(self, contractAddress: str, useProxies=False):
        api = officialApi()
        if api:
            try:
                rows = self.fetchOfficial(api, contractAddress)
                log(f"Grabbed {len(rows)} {self.label} for {contractAddress} (official API)")
                return rows
            except GmgnApiError as error:
                log(f"Official API failed for {contractAddress} ({error}), using the website instead.")

        if self.scraper is None:
            self.scraper = GmgnScraper(useProxies, chain=self.chain)
        data = self.scraper.getData(self.websiteUrl(contractAddress))
        rows = data.get("list", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if rows:
            log(f"Grabbed {len(rows)} {self.label} for {contractAddress}")
        else:
            log(f"No {self.label} found for {contractAddress}")
        return rows

    def keep(self, row: dict, normalised: dict) -> bool:
        # Only wallets that made money on the token. The old check kept any
        # non-zero multiplier, so losing wallets ended up in the list too.
        return normalised["_profit"] > 0

    # -- collecting -----------------------------------------------------------
    def collect(self, contractAddress: str, rows):
        self.totalTraders += len(rows)
        for row in rows:
            address = row.get("address") or row.get("maker")
            if not address:
                continue
            normalised = traderRow(row)
            if not self.keep(row, normalised):
                continue
            normalised.pop("_profit", None)
            self.addressFrequency[address] += 1
            self.allAddresses.add(address)
            # Keep every token a wallet appears on. The old code overwrote the
            # entry, so the most interesting wallets (repeat winners) lost data.
            entry = self.allData.setdefault(address, {"appearances": 0, "tokens": {}})
            entry["tokens"][contractAddress] = normalised
            entry["appearances"] = len(entry["tokens"])

    def topTraderData(self, contractAddresses, threads=10, useProxies=False):
        contractAddresses = cleanAddresses(contractAddresses, self.chain)
        if not contractAddresses:
            log("No valid contract addresses to scan.")
            return
        self.scraper = GmgnScraper(useProxies, chain=self.chain)

        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(contractAddresses)))) as executor:
            futures = {executor.submit(self.fetchTopTraders, address, useProxies): address
                       for address in contractAddresses}
            for future in as_completed(futures):
                self.collect(futures[future], future.result() or [])

        self.save(contractAddresses)

    # -- output ---------------------------------------------------------------
    def save(self, contractAddresses):
        if not self.allAddresses:
            log(f"No profitable {self.label} found for {len(contractAddresses)} token(s).")
            return

        folder = ensureDir(os.path.join("Dragon", "data", CHAIN_FOLDERS[self.chain], self.kind))
        identifier = shorten(contractAddresses[0])
        repeated = sorted((a for a, c in self.addressFrequency.items() if c > 1),
                          key=lambda a: -self.addressFrequency[a])
        ordered = sorted(self.allAddresses, key=lambda a: -self.addressFrequency[a])

        with open(os.path.join(folder, f"allTopAddresses_{identifier}.txt"), "w") as fileObj:
            fileObj.writelines(f"{address}\n" for address in ordered)

        if repeated:
            name = f"repeated{self.kind}_{identifier}.txt"
            with open(os.path.join(folder, name), "w") as fileObj:
                fileObj.writelines(f"{address}\n" for address in repeated)
            log(f"Saved {len(repeated)} wallets found on more than one token to {name}")

        with open(os.path.join(folder, f"{self.kind}_{identifier}.json"), "w") as fileObj:
            json.dump({a: self.allData[a] for a in ordered}, fileObj, indent=4)

        log(f"Checked {self.totalTraders} {self.label} across {len(contractAddresses)} token(s).")
        log(f"Saved {len(self.allAddresses)} profitable addresses to allTopAddresses_{identifier}.txt "
            f"and {self.kind}_{identifier}.json")


class EthTopTraders(TopTraders):
    chain = "eth"


class BscTopTraders(TopTraders):
    chain = "bsc"
