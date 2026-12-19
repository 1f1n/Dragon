import json
import os
import random
from collections import defaultdict

from Dragon.net import GmgnScraper, ensureDir, shorten, toFloat
from Dragon.trades import iterTradePages


def tradeAmount(trade: dict) -> float:
    for key in ("base_amount", "token_amount", "amount"):
        value = toFloat(trade.get(key))
        if value is not None:
            return value
    return 0.0


class BundleFinder:
    """Checks whether a Solana token's dev and team buys were bundled.

    Buys are grouped by transaction and by timestamp straight from GMGN's trade
    data. The old version looked up every transaction twice on solana.fm,
    one at a time, and crashed if GMGN failed three times.
    """

    chain = "sol"

    def __init__(self, useProxies=False):
        self.scraper = GmgnScraper(useProxies, chain=self.chain)
        self.trades = []

    def teamTrades(self, contractAddress):
        info = self.scraper.getData(f"https://gmgn.ai/defi/quotation/v1/tokens/{self.chain}/{contractAddress}") or {}
        token = info.get("token", info) if isinstance(info, dict) else {}
        totalSupply = toFloat(token.get("total_supply")) or 0.0

        params = {"tag[]": ["creator", "dev_team"]}
        self.trades = [
            trade
            for history in iterTradePages(self.scraper, self.chain, contractAddress, params=params, maxPages=5)
            for trade in history
            if trade.get("event") == "buy"
        ]
        txHashes = {trade.get("tx_hash") for trade in self.trades if trade.get("tx_hash")}
        return txHashes, totalSupply

    def checkBundle(self, txHashes, totalSupply):
        byTx = defaultdict(list)
        bySecond = defaultdict(set)
        for trade in self.trades:
            byTx[trade.get("tx_hash")].append(trade)
            bySecond[trade.get("timestamp")].add(trade.get("maker"))

        details = {}
        totalAmount = 0.0
        for txHash, trades in byTx.items():
            amounts = [tradeAmount(trade) for trade in trades]
            totalAmount += sum(amounts)
            details[txHash] = {
                "makers": sorted({trade.get("maker") for trade in trades if trade.get("maker")}),
                "amounts": amounts,
                "amountsPercentages": [a / totalSupply * 100 if totalSupply else None for a in amounts],
            }

        multiWalletTx = [tx for tx, trades in byTx.items() if len({t.get("maker") for t in trades}) > 1]
        sameSecond = [ts for ts, makers in bySecond.items() if ts and len(makers) > 1]

        return {
            "transactions": len(byTx),
            "totalAmount": totalAmount,
            "bundleDetected": bool(multiWalletTx or sameSecond),
            "multiWalletTransactions": multiWalletTx,
            "sameSecondBuys": len(sameSecond),
            "transactionDetails": details,
            "developerInfo": {
                "bundledAmount": totalAmount,
                "percentageOfSupply": totalAmount / totalSupply if totalSupply else 0.0,
            },
        }

    def prettyPrint(self, bundleData: dict, contractAddress: str):
        developer = bundleData["developerInfo"]
        text = (
            f"[🐲] Bundled: {'✅' if bundleData['bundleDetected'] else '❌'}\n"
            f"[🐲] Dev/team buy transactions: {bundleData['transactions']:,}\n"
            f"[🐲] Transactions with several wallets: {len(bundleData['multiWalletTransactions'])}\n"
            f"[🐲] Seconds with buys from several dev/team wallets: {bundleData['sameSecondBuys']}\n"
            f"[🐲] Total Amount: {developer['bundledAmount']:,.2f}\n"
            f"[🐲] Total Percentage: {developer['percentageOfSupply'] * 100:,.2f}%"
        )
        folder = ensureDir(os.path.join("Dragon", "data", "Solana", "bundleData"))
        filename = f"bundle_{shorten(contractAddress)}_{random.randint(1111, 9999)}.json"
        with open(os.path.join(folder, filename), "w") as fileObj:
            json.dump(bundleData, fileObj, indent=4)
        return text + f"\n[🐲] Saved data to {filename}\n"
