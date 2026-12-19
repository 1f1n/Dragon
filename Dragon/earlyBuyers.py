import json
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from Dragon.net import GmgnScraper, cleanAddresses, ensureDir, log, shorten, usd
from Dragon.trades import iterTradePages

INSIDER_TAGS = {"creator", "dev_team", "dev"}


class EarlyBuyers:
    """The first N wallets to buy each token, leaving out the dev and its team."""

    chain = "sol"

    def __init__(self):
        self.allData = {}
        self.allAddresses = set()
        self.addressFrequency = defaultdict(int)
        self.totalBuyers = 0
        self.scraper = None

    def fetchEarlyBuyers(self, contractAddress: str, useProxies=False, buyers: int = 40):
        """Oldest trades first, keeping only buys by wallets that are not the dev.

        The old version returned the whole first page (sells, dev buys and
        repeat buys included) and never read past it.
        """
        found = []
        seen = set()
        pages = iterTradePages(self.scraper, self.chain, contractAddress,
                               params={"revert": "true"}, maxPages=10)
        for history in pages:
            for trade in history:
                maker = trade.get("maker")
                if trade.get("event") != "buy" or not maker or maker in seen:
                    continue
                tags = set(trade.get("maker_token_tags") or []) | set(trade.get("maker_tags") or [])
                if tags & INSIDER_TAGS:
                    continue
                seen.add(maker)
                found.append(trade)
                if len(found) >= buyers:
                    break
            if len(found) >= buyers:
                break
        log(f"Found {len(found)} early buyers for {contractAddress}")
        return found

    def earlyBuyersdata(self, contractAddresses, threads=10, useProxies=False, buyers=40):
        contractAddresses = cleanAddresses(contractAddresses, self.chain)
        if not contractAddresses:
            log("No valid contract addresses to scan.")
            return
        self.scraper = GmgnScraper(useProxies, chain=self.chain)

        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(contractAddresses)))) as executor:
            futures = {executor.submit(self.fetchEarlyBuyers, address, useProxies, buyers): address
                       for address in contractAddresses}
            for future in as_completed(futures):
                contractAddress = futures[future]
                earlyBuyers = future.result() or []
                self.totalBuyers += len(earlyBuyers)
                entries = self.allData.setdefault(contractAddress, [])
                for trade in earlyBuyers:
                    address = trade["maker"]
                    self.addressFrequency[address] += 1
                    self.allAddresses.add(address)
                    entries.append({address: {
                        "boughtUsd": usd(trade.get("amount_usd")),
                        "totalProfit": usd(trade.get("realized_profit")),
                        "unrealizedProfit": usd(trade.get("unrealized_profit")),
                        "trades": str(trade.get("total_trade", "?")),
                        "timestamp": trade.get("timestamp"),
                    }})

        if not self.allAddresses:
            log(f"No early buyers found for {len(contractAddresses)} token(s).")
            return

        folder = ensureDir(os.path.join("Dragon", "data", "Solana", "EarlyBuyers"))
        identifier = shorten(contractAddresses[0])
        repeated = sorted((a for a, c in self.addressFrequency.items() if c > 1),
                          key=lambda a: -self.addressFrequency[a])

        with open(os.path.join(folder, f"allTopAddresses_{identifier}.txt"), "w") as fileObj:
            fileObj.writelines(f"{a}\n" for a in sorted(self.allAddresses, key=lambda a: -self.addressFrequency[a]))
        if repeated:
            with open(os.path.join(folder, f"repeatedEarlyBuyers_{identifier}.txt"), "w") as fileObj:
                fileObj.writelines(f"{a}\n" for a in repeated)
            log(f"Saved {len(repeated)} wallets that bought early on more than one token to "
                f"repeatedEarlyBuyers_{identifier}.txt")
        with open(os.path.join(folder, f"EarlyBuyers_{identifier}.json"), "w") as fileObj:
            json.dump(self.allData, fileObj, indent=4)

        log(f"Saved {self.totalBuyers} early buys from {len(self.allAddresses)} wallets "
            f"across {len(contractAddresses)} token(s) to EarlyBuyers_{identifier}.json")
