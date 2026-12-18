"""Paging through a token's trade history on GMGN.

The old modules walked every page once to collect cursors, then downloaded
every page a second time in parallel, with a fixed 1 second sleep between
pages. Cursor paging is sequential by nature, so the second pass only doubled
the requests. This pager reads each page once and keeps what it needs as it goes.
"""

import time
from typing import Dict, Iterator, List, Optional

from Dragon.net import GmgnScraper, log


def tradeEndpoints(chain: str, contractAddress: str) -> List[str]:
    return [
        f"https://gmgn.ai/vas/api/v1/token_trades/{chain}/{contractAddress}",
        f"https://gmgn.ai/defi/quotation/v1/trades/{chain}/{contractAddress}",
    ]


def tradeTimestamp(trade: Dict) -> int:
    try:
        return int(trade.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0


def iterTradePages(scraper: GmgnScraper, chain: str, contractAddress: str,
                   params: Optional[Dict] = None, maxPages: Optional[int] = None,
                   pause: float = 0.15) -> Iterator[List[Dict]]:
    """Yield each page of trades (newest first unless params ask otherwise)."""
    baseParams = {"limit": 100}
    baseParams.update(params or {})
    endpoints = tradeEndpoints(chain, contractAddress)
    endpoint = None
    cursor = None
    page = 0

    while maxPages is None or page < maxPages:
        query = dict(baseParams)
        if cursor:
            query["cursor"] = cursor

        data = None
        for candidate in ([endpoint] if endpoint else endpoints):
            data = scraper.getData(candidate, params=query, quiet=endpoint is None)
            if isinstance(data, dict):
                endpoint = candidate
                break
        if not isinstance(data, dict):
            log(f"Could not load page {page + 1} of trades for {contractAddress}.")
            return

        history = data.get("history") or data.get("list") or []
        page += 1
        yield history

        cursor = data.get("next")
        if not cursor or not history:
            return
        if pause:
            time.sleep(pause)
