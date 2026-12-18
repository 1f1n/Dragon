"""Offline tests: GMGN responses are faked, so these run without network access."""

import csv
import glob
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from Dragon import net  # noqa: E402

SOL_TOKEN = "So11111111111111111111111111111111111111112"
SOL_TOKEN_2 = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"
WALLETS = [
    "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9",
    "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
    "3Lp4bFtQx5ruP9cDjbStZqm8AUCpnBVVjNyL9mtfRF5o",
]


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}


class FakeSession:
    """Routes requests to a handler(url, params) -> FakeResponse and counts calls."""

    def __init__(self, handler, calls):
        self.handler = handler
        self.calls = calls

    def get(self, url, params=None, **kwargs):
        full = url + ("?" + urlencode(params, doseq=True) if params else "")
        self.calls.append(full)
        return self.handler(url, params or {})


def readCsv(pattern):
    with open(glob.glob(pattern)[0], newline="") as fileObj:
        return list(csv.DictReader(fileObj))


def ok(data):
    return FakeResponse(200, {"code": 0, "msg": "success", "data": data})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.tmp)
        os.environ.pop("GMGN_API_KEY", None)
        net._API_SINGLETON.clear()
        net.COOLDOWN.until = 0
        self.calls = []
        self.sleep = mock.patch("time.sleep", lambda s: None)
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        os.chdir(self.cwd)
        shutil.rmtree(self.tmp)
        net._API_SINGLETON.clear()

    def route(self, handler):
        calls = self.calls

        def newSession(scraper):
            session = FakeSession(handler, calls)
            scraper.local.session = session
            scraper.local.headers = {}
            scraper.local.proxy = None
            return session

        patcher = mock.patch.object(net.GmgnScraper, "newSession", newSession)
        patcher.start()
        self.addCleanup(patcher.stop)


class HelperTests(Base):
    def test_clean_addresses_dedupes_and_drops_junk(self):
        result = net.cleanAddresses([WALLETS[0], " " + WALLETS[0] + " ", "", "header", WALLETS[1]], "sol")
        self.assertEqual(result, WALLETS[:2])
        evm = "0x" + "a" * 40
        self.assertEqual(net.cleanAddresses([evm, evm.upper().replace("0X", "0x"), "0x123"], "eth"), [evm])

    def test_proxy_formats(self):
        self.assertEqual(net.formatProxy("1.2.3.4:80:u:p"), "http://u:p@1.2.3.4:80")
        self.assertEqual(net.formatProxy("u:p@1.2.3.4:80"), "http://u:p@1.2.3.4:80")
        self.assertEqual(net.formatProxy("1.2.3.4:80"), "http://1.2.3.4:80")
        self.assertIsNone(net.formatProxy("  "))

    def test_profiles_exist_in_installed_tls_client(self):
        self.assertTrue(net.availableProfiles())


class ScraperTests(Base):
    def test_retries_cloudflare_then_succeeds(self):
        answers = [FakeResponse(403, "<html>challenge</html>"), FakeResponse(200, "<!DOCTYPE html>"), ok({"x": 1})]
        self.route(lambda url, params: answers.pop(0))
        self.assertEqual(net.GmgnScraper().getData("https://gmgn.ai/a"), {"x": 1})
        self.assertEqual(len(self.calls), 3)

    def test_gives_up_instead_of_looping_forever(self):
        self.route(lambda url, params: FakeResponse(500, "{}"))
        self.assertIsNone(net.GmgnScraper(retries=3).getData("https://gmgn.ai/a", quiet=True))
        self.assertEqual(len(self.calls), 3)

    def test_429_triggers_shared_cooldown(self):
        answers = [FakeResponse(429, "{}", {"Retry-After": "2"}), ok([1])]
        self.route(lambda url, params: answers.pop(0))
        self.assertEqual(net.GmgnScraper().getData("https://gmgn.ai/a"), [1])
        self.assertGreater(net.COOLDOWN.until, 0)

    def test_session_is_reused_between_requests(self):
        created = []
        self.route(lambda url, params: ok({}))
        original = net.GmgnScraper.newSession

        def counting(scraper):
            created.append(1)
            return original(scraper)

        with mock.patch.object(net.GmgnScraper, "newSession", counting):
            scraper = net.GmgnScraper()
            for _ in range(5):
                scraper.getData("https://gmgn.ai/a")
        self.assertEqual(len(created), 1)


def trader(address, realized, unrealized=0.0, cost=100.0):
    return {"address": address, "realized_profit": realized, "unrealized_profit": unrealized,
            "total_cost": cost, "profit_change": (realized + unrealized) / cost,
            "buy_tx_count_cur": 2, "sell_tx_count_cur": 1}


class TopTradersTests(Base):
    def test_keeps_profitable_and_merges_repeat_wallets(self):
        from Dragon.traders import TopTraders
        lists = {
            SOL_TOKEN: [trader(WALLETS[0], 500), trader(WALLETS[1], -80), trader(WALLETS[2], 0, 0)],
            SOL_TOKEN_2: [trader(WALLETS[0], 900)],
        }
        self.route(lambda url, params: ok({"list": lists[url.split("/")[-1].split("?")[0]]}))
        tool = TopTraders()
        tool.topTraderData([SOL_TOKEN, SOL_TOKEN_2, SOL_TOKEN], threads=4)

        self.assertEqual(len(self.calls), 2, "duplicate token should be fetched once")
        self.assertEqual(tool.allAddresses, {WALLETS[0]})
        data = json.load(open(glob.glob("Dragon/data/Solana/TopTraders/TopTraders_*.json")[0]))
        self.assertEqual(set(data[WALLETS[0]]["tokens"]), {SOL_TOKEN, SOL_TOKEN_2})
        repeated = open(glob.glob("Dragon/data/Solana/TopTraders/repeatedTopTraders_*.txt")[0]).read().split()
        self.assertEqual(repeated, [WALLETS[0]])

    def test_holders_skip_pools_and_dust(self):
        from Dragon.holders import TopHolders
        rows = [
            dict(trader(WALLETS[0], 300), cost_cur=200),
            dict(trader(WALLETS[1], 300), cost_cur=200, addr_type=2, exchange="pump_amm"),
            dict(trader(WALLETS[2], 300), cost_cur=10),
        ]
        self.route(lambda url, params: ok({"list": rows}))
        tool = TopHolders()
        tool.topHolderData([SOL_TOKEN], threads=1)
        self.assertEqual(tool.allAddresses, {WALLETS[0]})


class WalletTests(Base):
    def handler(self, url, params):
        wallet = url.split("/walletNew/")[1].split("?")[0]
        period = url.split("period=")[1]
        stats = {
            WALLETS[0]: {"buy_30d": 12, "buy_7d": 3, "winrate": 0.6 if period == "7d" else 0.55,
                         "realized_profit_7d": 100, "realized_profit_30d": 1000, "total_profit_pnl": 0.5,
                         "sol_balance": "4.2", "avg_holding_peroid": 7200, "tags": ["smart_degen"]},
            WALLETS[1]: {"buy_30d": 0, "winrate": None},
            WALLETS[2]: {"buy_30d": 5, "buy_7d": 1, "winrate": 0.4, "realized_profit_7d": 5,
                         "realized_profit_30d": 5000, "total_profit_pnl": 2.0, "sol_balance": None,
                         "avg_holding_peroid": 30, "tags": []},
        }
        return ok(stats[wallet])

    def test_bulk_wallet_check_skips_inactive_and_sorts_by_profit(self):
        from Dragon.wallet import BulkWalletChecker
        self.route(self.handler)
        tool = BulkWalletChecker()
        tool.fetchWalletData(WALLETS + [WALLETS[0], "not-a-wallet"], threads=3, skipWallets=True)
        self.assertEqual(tool.skippedWallets, 1)
        rows = readCsv("Dragon/data/Solana/BulkWallet/*.csv")
        self.assertEqual([r["Identifier"] for r in rows], [WALLETS[2], WALLETS[0]])
        first = rows[1]
        self.assertEqual(first["winrate_7d"], "60.00%")
        self.assertEqual(first["winrate_30d"], "55.00%")
        self.assertEqual(first["averageHoldingTime"], "2.00h")
        self.assertEqual(first["tags"], "smart_degen")


class TradeHistoryTests(Base):
    def pages(self, url, params):
        if "/vas/" not in url:
            return FakeResponse(404, "{}")
        cursor = params.get("cursor")
        if params.get("revert") == "true":
            book = {
                None: ([{"event": "buy", "maker": WALLETS[0], "maker_token_tags": ["creator"], "timestamp": 1},
                        {"event": "sell", "maker": WALLETS[1], "timestamp": 2},
                        {"event": "buy", "maker": WALLETS[1], "timestamp": 3, "amount_usd": "10"}], "c2"),
                "c2": ([{"event": "buy", "maker": WALLETS[1], "timestamp": 4},
                        {"event": "buy", "maker": WALLETS[2], "timestamp": 5}], None),
            }
        else:
            book = {
                None: ([{"event": "buy", "maker": WALLETS[0], "timestamp": 300},
                        {"event": "buy", "maker": WALLETS[0], "timestamp": 250}], "p2"),
                "p2": ([{"event": "sell", "maker": WALLETS[1], "timestamp": 200},
                        {"event": "buy", "maker": WALLETS[2], "timestamp": 150}], "p3"),
                "p3": ([{"event": "buy", "maker": WALLETS[1], "timestamp": 50}], None),
            }
        history, nxt = book[cursor]
        return ok({"history": history, "next": nxt})

    def test_scan_reads_each_page_once_and_dedupes(self):
        from Dragon.scan import ScanAllTx
        self.route(self.pages)
        ScanAllTx().getAllTxMakers(SOL_TOKEN, 4)
        self.assertEqual(len(self.calls), 3)
        wallets = open(glob.glob("Dragon/data/Solana/ScanAllTx/*.txt")[0]).read().split()
        self.assertEqual(wallets, [WALLETS[0], WALLETS[2], WALLETS[1]])

    def test_timestamp_window_follows_cursor_and_stops_early(self):
        from Dragon.timestamp import TimestampTransactions
        self.route(self.pages)
        TimestampTransactions().getTxByTimestamp(SOL_TOKEN, 4, 260, 160)
        self.assertEqual(len(self.calls), 2, "should stop once trades are older than the window")
        self.assertIn("cursor=p2", self.calls[1])
        wallets = open(glob.glob("Dragon/data/Solana/TimestampTxns/*.txt")[0]).read().split()
        self.assertEqual(wallets, [WALLETS[0], WALLETS[1]])

    def test_early_buyers_skip_dev_sells_and_repeats(self):
        from Dragon.earlyBuyers import EarlyBuyers
        self.route(self.pages)
        tool = EarlyBuyers()
        tool.earlyBuyersdata([SOL_TOKEN], threads=1, buyers=2)
        self.assertEqual([list(e)[0] for e in tool.allData[SOL_TOKEN]], [WALLETS[1], WALLETS[2]])


class BundleTests(Base):
    def test_detects_multi_wallet_transaction(self):
        from Dragon.bundle import BundleFinder

        def handler(url, params):
            if "/tokens/" in url:
                return ok({"token": {"total_supply": 1_000_000}})
            return ok({"history": [
                {"event": "buy", "maker": WALLETS[0], "tx_hash": "t1", "timestamp": 10, "base_amount": "1000"},
                {"event": "buy", "maker": WALLETS[1], "tx_hash": "t1", "timestamp": 10, "base_amount": "3000"},
                {"event": "sell", "maker": WALLETS[2], "tx_hash": "t2", "timestamp": 11, "base_amount": "5"},
            ], "next": None})

        self.route(handler)
        finder = BundleFinder()
        hashes, supply = finder.teamTrades(SOL_TOKEN)
        result = finder.checkBundle(hashes, supply)
        self.assertTrue(result["bundleDetected"])
        self.assertAlmostEqual(result["developerInfo"]["percentageOfSupply"], 0.004)
        self.assertIn("Bundled: ✅", finder.prettyPrint(result, SOL_TOKEN))


class OfficialApiTests(Base):
    def test_rate_limit_then_success_and_auth_headers(self):
        api = net.GmgnOpenApi("key123", rate=50)
        seen = []
        replies = [
            {"code": 429, "error": "RATE_LIMIT_EXCEEDED", "reset_at": time.time()},
            {"code": 0, "data": {"list": [{"address": WALLETS[0]}]}},
        ]

        def fake(method, url, params=None, data=None, timeout=None):
            seen.append((method, url, dict(params)))
            response = mock.Mock(status_code=200, headers={})
            response.json.return_value = replies.pop(0)
            return response

        api.http.request = fake
        rows = api.topTraders("sol", SOL_TOKEN)
        self.assertEqual(rows, [{"address": WALLETS[0]}])
        self.assertEqual(api.http.headers["X-APIKEY"], "key123")
        self.assertTrue(seen[-1][1].endswith("/v1/market/token_top_traders"))
        self.assertIn("timestamp", seen[-1][2])
        self.assertIn("client_id", seen[-1][2])

    def test_wallet_check_uses_batch_filter_with_api_key(self):
        from Dragon.wallet import BulkWalletChecker
        os.environ["GMGN_API_KEY"] = "k"
        self.addCleanup(os.environ.pop, "GMGN_API_KEY", None)
        api = net.officialApi()
        calls = []

        def call(method, path, query=None, body=None, retries=3):
            calls.append(path)
            if path == "/v1/user/wallet_profits":
                return {"list": [{"wallet_address": WALLETS[0], "buy": "4"},
                                 {"wallet_address": WALLETS[1], "buy": "0"}]}
            return {"realized_profit": "250.5", "winrate": 0.7, "pnl": 1.5, "buy_count": 4,
                    "common": {"tags": ["smart_money"]}}

        api.call = call
        self.route(lambda url, params: self.fail("website should not be used"))
        tool = BulkWalletChecker()
        tool.fetchWalletData(WALLETS[:2], threads=2, skipWallets=True)
        self.assertEqual(calls.count("/v1/user/wallet_profits"), 1)
        self.assertEqual(calls.count("/v1/user/wallet_stats"), 2, "only the active wallet, 7d + 30d")
        rows = readCsv("Dragon/data/Solana/BulkWallet/*.csv")
        self.assertEqual(rows[0]["30dUSDProfit"], "$250.50")
        self.assertEqual(rows[0]["tags"], "smart_money")

    def test_leaky_bucket_spaces_requests(self):
        bucket = net.LeakyBucket(rate=5)
        slept = []
        with mock.patch("time.sleep", lambda s: slept.append(s)):
            bucket.acquire(5)
            bucket.acquire(5)
        self.assertTrue(slept and slept[0] > 0.5)


if __name__ == "__main__":
    unittest.main()
