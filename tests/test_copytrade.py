"""Offline tests for the Copy Trade Finder."""

import glob
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_dragon import Base, FakeResponse, SOL_TOKEN, SOL_TOKEN_2, WALLETS, ok, readCsv, trader  # noqa: E402

from Dragon import net  # noqa: E402
from Dragon.copytrade import (  # noqa: E402
    CopyTradeFinder, Settings, WalletProfile, applyActivity, estimateCopyRoi,
    profileFromOfficial, scoreWallet,
)


def good(**overrides):
    """A steady swing trader: should be worth copying."""
    values = dict(wallet=WALLETS[0], realized30d=12000, realized7d=3000, roi30d=0.8,
                  winrate30d=0.62, winrate7d=0.6, buys30d=120, sells30d=110, tokens30d=60,
                  avgHoldSeconds=3 * 3600, avgBuyUsd=400, bigWins=12, bigLosses=3,
                  fastFlipRate=0.02, earlyEntryRate=0.2)
    values.update(overrides)
    return WalletProfile(**values)


class ScoringTests(unittest.TestCase):
    def test_steady_profitable_wallet_is_copy(self):
        result = scoreWallet(good())
        self.assertEqual(result["verdict"], "COPY", result)
        self.assertGreater(result["estCopyRoi"], 0.5)
        self.assertEqual(result["reasons"], [])

    def test_bot_and_flipper_are_skipped(self):
        bot = scoreWallet(good(buys30d=9000, avgHoldSeconds=8, fastFlipRate=0.6))
        self.assertEqual(bot["verdict"], "SKIP")
        text = " ".join(bot["reasons"])
        self.assertIn("bot", text)
        self.assertIn("too fast to copy", text)
        self.assertIn("within 5s", text)

    def test_thin_margin_loses_after_costs(self):
        # 6% per trade: a follower pays ~8% in slippage and bot fees alone.
        result = scoreWallet(good(roi30d=0.06))
        self.assertEqual(result["verdict"], "SKIP")
        self.assertTrue(any("copying would lose" in r for r in result["reasons"]))

    def test_lucky_and_slumping_and_tagged_wallets(self):
        self.assertIn("too few", " ".join(scoreWallet(good(tokens30d=3))["reasons"]))
        self.assertIn("last 7d", " ".join(scoreWallet(good(realized7d=-9000))["reasons"]))
        self.assertIn("sniper", " ".join(scoreWallet(good(tags=["sniper"]))["reasons"]))
        self.assertIn("created", " ".join(scoreWallet(good(createdTokens=50))["reasons"]))
        self.assertIn("under", " ".join(scoreWallet(good(realized30d=100))["reasons"]))

    def test_delay_costs_more_for_early_short_holds(self):
        settings = Settings()
        early = estimateCopyRoi(good(earlyEntryRate=1.0, avgHoldSeconds=120), settings)
        late = estimateCopyRoi(good(earlyEntryRate=0.0, avgHoldSeconds=86400), settings)
        self.assertLess(early, late)

    def test_missing_data_does_not_crash(self):
        result = scoreWallet(WalletProfile(wallet=WALLETS[0], realized30d=5000, roi30d=0.5, tokens30d=20))
        self.assertIn(result["verdict"], ("COPY", "WATCH"))
        self.assertIsNotNone(result["trackScore"])

    def test_activity_flip_and_entry_rates(self):
        profile = WalletProfile(wallet=WALLETS[0])
        token = {"address": SOL_TOKEN, "total_supply": "1000000000"}
        token2 = {"address": SOL_TOKEN_2, "total_supply": "1000000000"}
        applyActivity(profile, [
            {"event_type": "buy", "timestamp": 100, "price_usd": "0.00001", "token": token},   # $10k
            {"event_type": "sell", "timestamp": 103, "token": token},                          # 3s flip
            {"event_type": "buy", "timestamp": 200, "price_usd": "0.001", "token": token2},    # $1M
            {"event_type": "sell", "timestamp": 5000, "token": token2},
            {"event_type": "transferIn", "timestamp": 300, "token": token2},
        ])
        self.assertEqual(profile.fastFlipRate, 0.5)
        self.assertEqual(profile.earlyEntryRate, 0.5)

    def test_profile_from_official_reads_nested_pnl_stat(self):
        stats30 = {"realized_profit": "5000", "total_cost": "10000", "buy_count": 50, "pnl": 0.5,
                   "pnl_stat": {"winrate": 0.55, "token_num": 40, "avg_holding_period": 7200,
                                "pnl_gt_5x_num": 2, "pnl_2x_5x_num": 5, "pnl_lt_nd5_num": 4},
                   "common": {"tags": ["smart_degen"], "created_token_count": 0}}
        profile = profileFromOfficial(WALLETS[0], {"realized_profit": "800"}, stats30)
        self.assertEqual(profile.winrate30d, 0.55)
        self.assertEqual(profile.tokens30d, 40)
        self.assertEqual(profile.bigWins, 7)
        self.assertEqual(profile.avgBuyUsd, 200)
        self.assertEqual(profile.tags, ["smart_degen"])


class FinderTests(Base):
    def test_from_tokens_with_website(self):
        def handler(url, params):
            if "token_traders" in url:
                return ok({"list": [trader(WALLETS[0], 500), trader(WALLETS[1], 300),
                                    trader(WALLETS[2], -50)]})
            if "walletNew" in url:
                wallet = url.split("walletNew/")[1].split("?")[0]
                bot = wallet == WALLETS[1]
                return ok({"realized_profit_30d": 20000, "realized_profit_7d": 4000, "pnl_30d": 0.9,
                           "winrate": 0.6, "buy_30d": 8000 if bot else 150, "token_num": 70,
                           "avg_holding_peroid": 5 if bot else 7200, "token_avg_cost": 300,
                           "pnl_lt_minus_dot5_num": 4, "tags": []})
            if "wallet_activity" in url:
                return ok({"activities": []})
            return FakeResponse(404, "")

        self.route(handler)
        finder = CopyTradeFinder()
        results = finder.findFromTokens([SOL_TOKEN, SOL_TOKEN_2], threads=2)
        verdicts = {r["profile"].wallet: r["verdict"] for r in results}
        self.assertEqual(verdicts, {WALLETS[0]: "COPY", WALLETS[1]: "SKIP"},
                         "the losing trader is never scored; the bot is skipped")
        self.assertEqual(results[0]["profile"].foundOnTokens, 2)
        rows = readCsv("Dragon/data/Solana/CopyTrade/copyTrade_*.csv")
        self.assertEqual(rows[0]["wallet"], WALLETS[0])
        with open(glob.glob("Dragon/data/Solana/CopyTrade/copyTradeWallets_*.txt")[0]) as f:
            self.assertEqual(f.read().split(), [WALLETS[0]])

    def test_api_prefilter_skips_losers_before_per_wallet_calls(self):
        os.environ["GMGN_API_KEY"] = "k"
        self.addCleanup(os.environ.pop, "GMGN_API_KEY", None)
        api = net.officialApi()
        calls = []

        def call(method, path, query=None, body=None, retries=3):
            calls.append(path)
            if path == "/v1/user/wallet_profits":
                return {"list": [{"wallet_address": WALLETS[0], "realized_profit": "9000"},
                                 {"wallet_address": WALLETS[1], "realized_profit": "-200"},
                                 {"wallet_address": WALLETS[2], "realized_profit": "100"}]}
            if path == "/v1/user/wallet_activity":
                return {"activities": [], "next": None}
            return {"realized_profit": "9000", "total_cost": "10000", "buy_count": 80, "pnl": 0.9,
                    "pnl_stat": {"winrate": 0.6, "token_num": 50, "avg_holding_period": 10800}}

        api.call = call
        self.route(lambda url, params: self.fail("website should not be used"))
        results = CopyTradeFinder().run(WALLETS, threads=2)
        self.assertEqual([r["profile"].wallet for r in results], [WALLETS[0]])
        self.assertEqual(calls.count("/v1/user/wallet_profits"), 1)
        self.assertEqual(calls.count("/v1/user/wallet_stats"), 2)

    def test_smart_money_feed_collects_makers(self):
        os.environ["GMGN_API_KEY"] = "k"
        self.addCleanup(os.environ.pop, "GMGN_API_KEY", None)
        api = net.officialApi()
        api.call = lambda method, path, query=None, body=None, retries=3: {
            "list": [{"maker": WALLETS[0]}, {"maker": WALLETS[0]}, {"maker_info": {"address": WALLETS[1]}}]}
        self.assertEqual(CopyTradeFinder().candidatesFromFeeds(), WALLETS[:2])


if __name__ == "__main__":
    unittest.main()
