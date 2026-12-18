import os
import random

from Dragon.net import GmgnScraper, cleanAddresses, ensureDir, log, shorten
from Dragon.trades import iterTradePages

CHAIN_FOLDERS = {"sol": "Solana", "eth": "Ethereum", "bsc": "BSC"}


class ScanAllTx:
    """Every wallet that bought a token, written to disk page by page."""

    chain = "sol"

    def getAllTxMakers(self, contractAddress: str, threads: int = 1, useProxies=False):
        if not cleanAddresses([contractAddress], self.chain):
            return
        scraper = GmgnScraper(useProxies, chain=self.chain)
        folder = ensureDir(os.path.join("Dragon", "data", CHAIN_FOLDERS[self.chain], "ScanAllTx"))
        filename = f"wallets_{shorten(contractAddress)}__{random.randint(1111, 9999)}.txt"
        path = os.path.join(folder, filename)

        seen = set()
        trades = 0
        log("Scanning every trade. Wallets are saved as each page arrives.")
        with open(path, "a", encoding="utf-8") as fileObj:
            for page, history in enumerate(iterTradePages(scraper, self.chain, contractAddress), 1):
                trades += len(history)
                for trade in history:
                    maker = trade.get("maker")
                    if trade.get("event") == "buy" and maker and maker not in seen:
                        # Each buyer is written once; the old scan wrote a line per buy.
                        seen.add(maker)
                        fileObj.write(maker + "\n")
                fileObj.flush()
                log(f"Page {page}: {len(history)} trades, {len(seen)} unique buyers so far.")

        log(f"Finished: {trades} trades scanned, {len(seen)} unique buyers saved to {filename}")


class EthScanAllTx(ScanAllTx):
    chain = "eth"
