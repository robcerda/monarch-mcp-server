"""Tests for settlement-spike detection (pure logic, no client)."""

import asyncio
import json

from monarch_mcp_server.spikes import detect_settlement_spikes
from monarch_mcp_server.tools import accounts as accounts_module
from monarch_mcp_server.tools.accounts import find_settlement_spikes


def _series(start_day, values, month="2026-10"):
    return {f"{month}-{start_day + i:02d}": v for i, v in enumerate(values)}


class TestDetectSettlementSpikes:
    def test_trade_lands_before_cash_leaves(self):
        # Brokerage buy shows on the 8th; the cash account debits on the 9th.
        histories = {
            "brokerage": _series(6, [10_000, 10_000, 40_000, 40_000, 40_000]),
            "cash": _series(6, [200_000, 200_000, 200_000, 170_000, 170_000]),
        }
        names = {"brokerage": "Brokerage", "cash": "Cash"}
        result = detect_settlement_spikes(histories, names, min_amount=1000)

        assert len(result["spikes"]) == 1
        spike = result["spikes"][0]
        assert spike["start_date"] == "2026-10-08"
        assert spike["revert_date"] == "2026-10-09"
        assert spike["spike_amount"] == 30_000
        assert [leg["account_id"] for leg in spike["lagging_legs"]] == ["cash"]
        assert result["corrections"] == {"cash": {"2026-10-08": 170_000}}

    def test_multiple_lagging_legs_and_market_noise_ignored(self):
        # Card credited 19.25k on the 13th; checking (-10.5k) and bank (-2.5k)
        # debit on the 14th; a brokerage drifts -1.5k on the 14th (noise).
        histories = {
            "card": _series(12, [-10_500, 8_750, 8_750]),
            "savings": _series(12, [55_500, 50_000, 50_000]),
            "checking": _series(12, [11_000, 11_000, 500]),
            "bank": _series(12, [5_000, 5_000, 2_500]),
            "broker": _series(12, [70_000, 70_000, 68_500]),
        }
        result = detect_settlement_spikes(histories, {}, min_amount=1000)

        assert len(result["spikes"]) == 1
        legs = [leg["account_id"] for leg in result["spikes"][0]["lagging_legs"]]
        assert legs == ["checking", "bank"]
        assert result["corrections"] == {
            "checking": {"2026-10-13": 500},
            "bank": {"2026-10-13": 2_500},
        }

    def test_weekend_lag_corrects_every_inflated_day(self):
        # Buy shows Friday the 2nd, cash leaves Monday the 5th.
        histories = {
            "brokerage": _series(1, [0, 100_000, 100_000, 100_000, 100_000]),
            "cash": _series(1, [150_000, 150_000, 150_000, 150_000, 50_000]),
        }
        result = detect_settlement_spikes(histories, {}, min_amount=1000)
        assert result["corrections"] == {
            "cash": {"2026-10-02": 50_000, "2026-10-03": 50_000, "2026-10-04": 50_000}
        }

    def test_market_noise_between_investment_accounts_is_skipped(self):
        # One brokerage rallies, another drops next day: no cash moved.
        histories = {
            "etrade": _series(3, [40_000, 40_000, 41_900, 41_900]),
            "vanguard": _series(3, [43_000, 43_000, 43_000, 41_200]),
        }
        result = detect_settlement_spikes(
            histories, {}, min_amount=1000, market_accounts={"etrade", "vanguard"}
        )
        assert result["spikes"] == []

    def test_trade_funded_from_cash_survives_market_filter(self):
        histories = {
            "brokerage": _series(6, [10_000, 10_000, 40_000, 40_000]),
            "cash": _series(6, [200_000, 200_000, 200_000, 170_000]),
        }
        result = detect_settlement_spikes(
            histories, {}, min_amount=1000, market_accounts={"brokerage"}
        )
        assert len(result["spikes"]) == 1

    def test_real_move_without_revert_is_not_a_spike(self):
        histories = {"cash": _series(1, [100_000, 100_000, 150_000, 150_000])}
        result = detect_settlement_spikes(histories, {}, min_amount=1000)
        assert result["spikes"] == []
        assert result["corrections"] == {}

    def test_only_existing_snapshot_dates_are_corrected(self):
        # Cash account is sparse: no snapshot on the 8th, so Monarch carries
        # the 7th forward. The correction must target a date that exists.
        histories = {
            "brokerage": _series(6, [0, 0, 30_000, 30_000]),
            "cash": {"2026-10-06": 200_000, "2026-10-09": 170_000},
        }
        result = detect_settlement_spikes(histories, {}, min_amount=1000)
        assert len(result["spikes"]) == 1
        assert result["corrections"] == {}
        assert result["spikes"][0]["lagging_legs"][0]["uncorrectable_dates"] == [
            "2026-10-08"
        ]

    def test_window_filters_spike_start(self):
        histories = {
            "brokerage": _series(6, [0, 0, 30_000, 30_000]),
            "cash": _series(6, [200_000, 200_000, 200_000, 170_000]),
        }
        result = detect_settlement_spikes(
            histories, {}, start_date="2026-10-09", min_amount=1000
        )
        assert result["spikes"] == []


class TestFindSettlementSpikesTool:
    async def test_only_net_worth_accounts_are_scanned(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [
                {"id": "1", "displayName": "Brokerage", "includeInNetWorth": True},
                {"id": "2", "displayName": "Cash", "includeInNetWorth": True},
                {"id": "3", "displayName": "House", "includeInNetWorth": False},
            ]
        }
        data = {
            1: _series(6, [0, 0, 30_000, 30_000]),
            2: _series(6, [200_000, 200_000, 200_000, 170_000]),
        }

        async def history(account_id):
            return [{"date": d, "signedBalance": b} for d, b in data[account_id].items()]

        mock_monarch_client.get_account_history.side_effect = history
        result = json.loads(
            await find_settlement_spikes(start_date="2026-10-01", end_date="2026-10-31")
        )
        assert result["corrections"] == {"2": {"2026-10-08": 170_000}}
        assert result["spikes"][0]["lagging_legs"][0]["account_name"] == "Cash"
        called = {c.kwargs["account_id"] for c in mock_monarch_client.get_account_history.call_args_list}
        assert called == {1, 2}

    async def test_history_fetches_are_capped(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [{"id": str(i), "displayName": f"A{i}"} for i in range(1, 21)]
        }
        running = peak = 0

        async def history(account_id):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            running -= 1
            return []

        mock_monarch_client.get_account_history.side_effect = history
        result = json.loads(await find_settlement_spikes(start_date="2026-10-01"))

        assert "error" not in result
        assert mock_monarch_client.get_account_history.call_count == 20
        assert 1 < peak <= accounts_module._HISTORY_CONCURRENCY

    async def test_one_failing_account_is_skipped_and_reported(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [
                {"id": "1", "displayName": "Brokerage"},
                {"id": "2", "displayName": "Cash"},
                {"id": "3", "displayName": "Flaky"},
            ]
        }
        data = {
            1: _series(6, [0, 0, 30_000, 30_000]),
            2: _series(6, [200_000, 200_000, 200_000, 170_000]),
        }

        async def history(account_id):
            if account_id == 3:
                raise RuntimeError("boom")
            return [{"date": d, "signedBalance": b} for d, b in data[account_id].items()]

        mock_monarch_client.get_account_history.side_effect = history
        result = json.loads(
            await find_settlement_spikes(start_date="2026-10-01", end_date="2026-10-31")
        )

        assert result["corrections"] == {"2": {"2026-10-08": 170_000}}
        assert result["skipped_accounts"] == [
            {"account_id": "3", "account_name": "Flaky", "error": "boom"}
        ]

    async def test_every_account_failing_is_an_error(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [{"id": "1", "displayName": "A"}, {"id": "2", "displayName": "B"}]
        }
        mock_monarch_client.get_account_history.side_effect = RuntimeError("boom")
        result = await find_settlement_spikes(start_date="2026-10-01")
        assert "skipped_accounts" not in result
        assert "boom" in result
