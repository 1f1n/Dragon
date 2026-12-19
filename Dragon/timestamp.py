import os
import random

from Dragon.net import GmgnScraper, cleanAddresses, ensureDir, log, officialApi, GmgnApiError, shorten
from Dragon.trades import iterTradePages, tradeTimestamp

CHAIN_FOLDERS = {"sol": "Solana", "eth": "Ethereum", "bsc": "BSC"}


class TimestampTransactions:
    """Wallets that traded a token between two UNIX timestamps."""

    chain = "sol"

    def getMintTimestamp(self, contractAddress, useProxies=False):
        api = officialApi()
        if api:
            try:
                info = api.call("GET", "/v1/token/info", {"chain": self.chain, "address": contractAddress})
                created = (info or {}).get("creation_timestamp") or ((info or {}).get("pool") or {}).get("creation_timestamp")
                if created:
                    return created
            except GmgnApiError:
                pass
        scraper = GmgnScraper(useProxies, chain=self.chain)
        data = scraper.getData(f"https://gmgn.ai/defi/quotation/v1/tokens/{self.chain}/{contractAddress}")
        try:
            return data["token"]["creation_timestamp"]
        except (TypeError, KeyError):
            return None

    def getTxByTimestamp(self, contractAddress, threads=1, start=0, end=0, useProxies=False):
        if not cleanAddresses([contractAddress], self.chain):
            return
        start, end = int(start), int(end)
        if start > end:
            start, end = end, start
        scraper = GmgnScraper(useProxies, chain=self.chain)
        wallets = []
        seen = set()

        log("Starting... please wait.")
        # Trades arrive newest first: keep those in the window and stop as soon
        # as a page reaches past the start time. The old code built the URL
        # without "?", so the cursor was ignored and paging never moved on.
        for history in iterTradePages(scraper, self.chain, contractAddress):
            for trade in history:
                timestamp = tradeTimestamp(trade)
                maker = trade.get("maker")
                if start <= timestamp <= end and maker and maker not in seen:
                    seen.add(maker)
                    wallets.append(maker)
            if history and tradeTimestamp(history[-1]) < start:
                break

        folder = ensureDir(os.path.join("Dragon", "data", CHAIN_FOLDERS[self.chain], "TimestampTxns"))
        filename = os.path.join(folder, f"txns_{shorten(contractAddress)}__{random.randint(1111, 9999)}.txt")
        with open(filename, "w", encoding="utf-8") as fileObj:
            fileObj.writelines(f"{wallet}\n" for wallet in wallets)
        log(f"{len(wallets)} unique wallets traded in that window. Saved to {filename}")


class EthTimestampTransactions(TimestampTransactions):
    chain = "eth"
