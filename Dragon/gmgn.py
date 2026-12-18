import os

from Dragon.net import GmgnScraper, ensureDir, log, shorten

BASE = "https://gmgn.ai/defi/quotation/v1"

ENDPOINTS = {
    ("Pump.Fun", "NewToken"): f"{BASE}/rank/sol/pump/1h?limit=100&orderby=created_timestamp&direction=desc&new_creation=true",
    ("Moonshot", "NewToken"): f"{BASE}/rank/sol/moonshot/1h?limit=100&orderby=created_timestamp&direction=desc&new_creation=true",
    ("Pump.Fun", "CompletingToken"): f"{BASE}/rank/sol/pump/1h?limit=100&orderby=progress&direction=desc&pump=true",
    ("Moonshot", "CompletingToken"): f"{BASE}/rank/sol/moonshot/1h?limit=100&orderby=progress&direction=desc&moonshot=true",
    ("Pump.Fun", "SoaringToken"): f"{BASE}/rank/sol/pump/1h?limit=100&orderby=market_cap_5m&direction=desc&soaring=true",
    ("Moonshot", "SoaringToken"): f"{BASE}/rank/sol/moonshot/1h?limit=100&orderby=market_cap_5m&direction=desc&soaring=true",
    ("Pump.Fun", "BondedToken"): f"{BASE}/pairs/sol/new_pairs/1h?limit=100&orderby=market_cap&direction=desc&launchpad=pump&period=1h&filters[]=not_honeypot&filters[]=pump",
    ("Moonshot", "BondedToken"): f"{BASE}/pairs/sol/new_pairs/1h?limit=100&orderby=open_timestamp&direction=desc&launchpad=moonshot&period=1h&filters[]=not_honeypot&filters[]=moonshot",
}


class GMGN:
    """Token lists from GMGN's Pump.fun and Moonshot boards."""

    def fetchContracts(self, urlIndicator, useProxies, siteChoice):
        scraper = GmgnScraper(useProxies, chain="sol")
        data = scraper.getData(ENDPOINTS[(siteChoice, urlIndicator)]) or {}
        rows = data.get("pairs" if urlIndicator == "BondedToken" else "rank", []) if isinstance(data, dict) else []
        key = "base_address" if urlIndicator == "BondedToken" else "address"
        return [row[key] for row in rows if row.get(key)]

    def contractsData(self, urlIndicator, threads, useProxies, siteChoice):
        # The board is one page of up to 100 tokens. The old code requested the
        # same page once per thread, which only invited rate limits.
        contracts = list(dict.fromkeys(self.fetchContracts(urlIndicator, useProxies, siteChoice)))
        if not contracts:
            log("No tokens returned. GMGN may be blocking requests; try again or use proxies.")
            return
        folder = ensureDir(os.path.join("Dragon", "data", "GMGN", siteChoice, urlIndicator))
        path = os.path.join(folder, f"contracts_{shorten(contracts[0])}.txt")
        with open(path, "w") as fileObj:
            fileObj.writelines(f"{address}\n" for address in contracts)
        log(f"{len(contracts)} contract addresses have been written to {path}")
