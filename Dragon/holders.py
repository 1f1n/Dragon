from Dragon.net import toFloat
from Dragon.traders import TopTraders

# Pump.fun fee account and the Raydium authority, never real holders.
EXCLUDED_ADDRESSES = {
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
    "TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM",
}


class TopHolders(TopTraders):
    """Top 100 holders of each token that are real, profitable wallets."""

    chain = "sol"
    kind = "TopHolders"
    label = "top holders"

    def websiteUrl(self, contractAddress: str) -> str:
        return (f"https://gmgn.ai/vas/api/v1/token_holders/{self.chain}/{contractAddress}"
                f"?orderby=amount_percentage&direction=desc&limit=100")

    def fetchOfficial(self, api, contractAddress: str):
        return api.topHolders(self.chain, contractAddress, limit=100)

    def keep(self, row: dict, normalised: dict) -> bool:
        if row.get("address") in EXCLUDED_ADDRESSES:
            return False
        # addr_type 2 is a liquidity pool, bonding curve or exchange. This
        # replaces a separate bonding-curve request per token.
        if str(row.get("addr_type", "0")) == "2" or row.get("exchange"):
            return False
        cost = toFloat(row.get("cost_cur", row.get("history_bought_cost", row.get("total_cost"))))
        if cost is not None and cost < 50:
            return False  # dust or airdrop
        return normalised["_profit"] > 0

    def topHolderData(self, contractAddresses, threads=10, useProxies=False):
        return self.topTraderData(contractAddresses, threads, useProxies)
