"""Tests for account-related MCP tools."""

import json

import pytest

from monarch_mcp_server.tools.accounts import (
    get_accounts,
    get_account_holdings,
    refresh_accounts,
    update_account,
    get_account_balance_history,
    upload_account_balance_history,
)


class TestGetAccounts:
    async def test_returns_formatted_account_list(self):
        result = json.loads(await get_accounts())
        assert len(result) == 2
        assert result[0]["id"] == "acc-1"
        assert result[0]["name"] == "Checking Account"
        assert result[0]["type"] == "checking"
        assert result[0]["balance"] == 1500.00
        assert result[0]["current_balance"] == 1500.00
        assert result[0]["display_balance"] == 500.00
        assert result[0]["institution"] == "Test Bank"
        assert result[0]["is_active"] is True
        assert result[0]["is_hidden"] is False

    async def test_hidden_account_flagged(self):
        result = json.loads(await get_accounts())
        assert result[1]["is_hidden"] is True

    async def test_handles_null_type(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [
                {
                    "id": "acc-3",
                    "displayName": "Unknown",
                    "type": None,
                    "currentBalance": 0,
                    "displayBalance": 0,
                    "institution": None,
                    "deactivatedAt": None,
                    "isHidden": False,
                }
            ]
        }
        result = json.loads(await get_accounts())
        assert result[0]["type"] is None
        assert result[0]["institution"] is None
        assert result[0]["balance"] == 0
        assert result[0]["current_balance"] == 0
        assert result[0]["display_balance"] == 0

    async def test_handles_null_owned_by_user(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [{"id": "acc-3", "ownedByUser": None}]
        }
        result = json.loads(await get_accounts())
        assert result[0]["owned_by_user"] is None

    async def test_sync_status_ok_by_default(self):
        result = json.loads(await get_accounts())
        assert result[0]["sync"]["state"] == "ok"
        assert result[0]["sync"]["needs_reauth"] is False
        assert result[0]["sync"]["disconnected_at"] is None
        assert result[0]["is_manual"] is False
        assert result[0]["last_updated_at"] is None

    async def test_sync_status_surfaces_broken_connection(self, mock_monarch_client):
        """A frozen bank link is silent in Monarch; get_accounts must say so."""
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [
                {
                    "id": "acc-reauth",
                    "displayName": "Needs Login",
                    "displayLastUpdatedAt": "2026-02-08T04:00:00+00:00",
                    "credential": {
                        "updateRequired": True,
                        "dataProvider": "PLAID",
                        "institution": {"status": "RELINK"},
                    },
                },
                {
                    "id": "acc-disc",
                    "displayName": "Dropped",
                    "credential": {
                        "updateRequired": False,
                        "disconnectedFromDataProviderAt": "2026-03-01T00:00:00+00:00",
                        "dataProvider": "FINICITY",
                    },
                },
                {
                    "id": "acc-paused",
                    "displayName": "Paused",
                    "syncDisabled": True,
                    "credential": {"updateRequired": False},
                },
                {
                    "id": "acc-manual",
                    "displayName": "House",
                    "isManual": True,
                    "credential": None,
                },
            ]
        }
        result = {a["id"]: a for a in json.loads(await get_accounts())}

        assert result["acc-reauth"]["sync"]["state"] == "needs_reauth"
        assert result["acc-reauth"]["sync"]["needs_reauth"] is True
        assert result["acc-reauth"]["sync"]["data_provider"] == "PLAID"
        assert result["acc-reauth"]["sync"]["connection_status"] == "RELINK"
        assert result["acc-reauth"]["last_updated_at"] == "2026-02-08T04:00:00+00:00"

        assert result["acc-disc"]["sync"]["state"] == "disconnected"
        assert result["acc-disc"]["sync"]["disconnected_at"] == "2026-03-01T00:00:00+00:00"

        assert result["acc-paused"]["sync"]["state"] == "sync_disabled"
        assert result["acc-paused"]["sync"]["sync_disabled"] is True

        assert result["acc-manual"]["sync"]["state"] == "manual"
        assert result["acc-manual"]["sync"]["connection_status"] is None
        assert result["acc-manual"]["is_manual"] is True

    async def test_handles_empty_accounts(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {"accounts": []}
        result = json.loads(await get_accounts())
        assert result == []

    async def test_handles_api_error(self, mock_monarch_client):
        mock_monarch_client.get_accounts.side_effect = Exception("API timeout")
        result = await get_accounts()
        assert "get_accounts" in result
        assert "API timeout" in result


class TestGetAccountHoldings:
    async def test_returns_holdings(self):
        result = json.loads(await get_account_holdings("acc-1"))
        assert result["holdings"][0]["name"] == "VTI"
        assert result["holdings"][0]["value"] == 25000.00

    async def test_passes_account_id(self, mock_monarch_client):
        await get_account_holdings("acc-99")
        mock_monarch_client.get_account_holdings.assert_called_once_with("acc-99")

    async def test_handles_api_error(self, mock_monarch_client):
        mock_monarch_client.get_account_holdings.side_effect = Exception("Not found")
        result = await get_account_holdings("bad-id")
        assert "get_account_holdings" in result


class TestRefreshAccounts:
    async def test_auto_discovers_active_visible_accounts(self, mock_monarch_client):
        """No args → fetch accounts, refresh only active+non-hidden ones."""
        result = json.loads(await refresh_accounts())
        assert result["requestAccountsRefresh"]["success"] is True
        # Default fixture: acc-1 active+visible, acc-2 hidden. Only acc-1 refreshes.
        mock_monarch_client.request_accounts_refresh.assert_awaited_once_with(["acc-1"])

    async def test_passes_explicit_account_ids(self, mock_monarch_client):
        """Explicit account_ids must be passed through unchanged."""
        result = json.loads(await refresh_accounts(account_ids=["acc-9", "acc-42"]))
        assert result["requestAccountsRefresh"]["success"] is True
        mock_monarch_client.request_accounts_refresh.assert_awaited_once_with(
            ["acc-9", "acc-42"]
        )
        # Must not have looked up accounts when caller specified the list.
        mock_monarch_client.get_accounts.assert_not_called()

    async def test_empty_list_falls_back_to_auto_discover(self, mock_monarch_client):
        """An empty list is treated as 'refresh all visible', matching no-arg."""
        await refresh_accounts(account_ids=[])
        mock_monarch_client.request_accounts_refresh.assert_awaited_once_with(["acc-1"])

    async def test_no_visible_accounts_returns_graceful_message(
        self, mock_monarch_client
    ):
        """If every account is hidden or inactive, do not call the upstream API."""
        mock_monarch_client.get_accounts.return_value = {
            "accounts": [
                {"id": "acc-h", "isHidden": True, "deactivatedAt": None},
                {"id": "acc-d", "isHidden": False, "deactivatedAt": "2025-01-01"},
            ]
        }
        result = json.loads(await refresh_accounts())
        assert result["refreshed"] == []
        assert "No active" in result["message"]
        mock_monarch_client.request_accounts_refresh.assert_not_called()

    async def test_handles_api_error(self, mock_monarch_client):
        mock_monarch_client.request_accounts_refresh.side_effect = Exception("Timeout")
        result = await refresh_accounts(account_ids=["acc-1"])
        assert "refresh_accounts" in result


class TestGetAccountBalanceHistory:
    async def test_returns_formatted_snapshots(self):
        result = json.loads(await get_account_balance_history("12345"))
        assert result["account_id"] == "12345"
        assert result["snapshot_count"] == 3
        assert result["current_balance"] == 1100.0
        assert result["earliest_balance"] == 1000.0
        assert result["highest"] == 1200.0
        assert result["lowest"] == 1000.0
        assert result["snapshots"][0] == {"date": "2026-04-20", "balance": 1000.0}

    async def test_handles_empty_history(self, mock_monarch_client):
        mock_monarch_client.get_account_history.return_value = []
        result = json.loads(await get_account_balance_history("12345"))
        assert result["snapshot_count"] == 0
        assert result["snapshots"] == []

    async def test_handles_api_error(self, mock_monarch_client):
        mock_monarch_client.get_account_history.side_effect = Exception("Not found")
        result = await get_account_balance_history("12345")
        assert "get_account_balance_history" in result


class TestUploadAccountBalanceHistory:
    async def test_applies_corrections(self, mock_monarch_client):
        corrections = json.dumps({"2026-04-21": 900.0})
        result = json.loads(await upload_account_balance_history("12345", corrections))
        assert result["updated"] is True
        assert result["dates_corrected"] == ["2026-04-21"]
        assert result["unmatched_dates"] == []
        assert result["total_snapshots"] == 3

        call_args = mock_monarch_client.upload_account_balance_history.call_args
        assert call_args.kwargs["account_id"] == "12345"
        assert len(call_args.kwargs["csv_content"]) == 3

    async def test_no_matching_dates(self, mock_monarch_client):
        corrections = json.dumps({"2026-01-01": 500.0})
        result = json.loads(await upload_account_balance_history("12345", corrections))
        assert result["updated"] is False
        assert result["unmatched_dates"] == ["2026-01-01"]
        mock_monarch_client.upload_account_balance_history.assert_not_called()

    async def test_surfaces_unmatched_alongside_applied(self, mock_monarch_client):
        corrections = json.dumps({"2026-04-21": 900.0, "2099-12-31": 1.0})
        result = json.loads(await upload_account_balance_history("12345", corrections))
        assert result["updated"] is True
        assert result["dates_corrected"] == ["2026-04-21"]
        assert result["unmatched_dates"] == ["2099-12-31"]

    async def test_dry_run_skips_upload(self, mock_monarch_client):
        corrections = json.dumps({"2026-04-21": 900.0})
        result = json.loads(
            await upload_account_balance_history("12345", corrections, dry_run=True)
        )
        assert result["dry_run"] is True
        assert result["dates_to_correct"] == ["2026-04-21"]
        assert result["total_snapshots"] == 3
        mock_monarch_client.upload_account_balance_history.assert_not_called()

    async def test_rejects_invalid_json(self, mock_monarch_client):
        result = json.loads(
            await upload_account_balance_history("12345", "not json")
        )
        assert result["error"] is True
        assert "valid JSON" in result["message"]
        mock_monarch_client.get_account_history.assert_not_called()

    async def test_rejects_non_object(self, mock_monarch_client):
        result = json.loads(
            await upload_account_balance_history("12345", "[1, 2, 3]")
        )
        assert result["error"] is True
        assert "JSON object" in result["message"]
        mock_monarch_client.get_account_history.assert_not_called()

    async def test_rejects_invalid_date_key(self, mock_monarch_client):
        result = json.loads(
            await upload_account_balance_history("12345", '{"yesterday": 100}')
        )
        assert result["error"] is True
        mock_monarch_client.get_account_history.assert_not_called()

    async def test_rejects_non_numeric_value(self, mock_monarch_client):
        result = json.loads(
            await upload_account_balance_history(
                "12345", '{"2026-04-21": "not-a-number"}'
            )
        )
        assert result["error"] is True
        mock_monarch_client.get_account_history.assert_not_called()

    async def test_handles_api_error(self, mock_monarch_client):
        mock_monarch_client.get_account_history.side_effect = Exception("Timeout")
        result = await upload_account_balance_history("12345", '{"2026-04-21": 0}')
        assert "upload_account_balance_history" in result


class TestUpdateAccount:
    """A generic aggregator name or a wrongly counted balance previously forced
    a trip to the web UI; these cover the tool that closes that gap."""

    async def test_renames_an_account(self, mock_monarch_client):
        mock_monarch_client.update_account.return_value = {
            "updateAccount": {
                "account": {
                    "displayName": "Issuer Card Product (...0000)",
                    "currentBalance": -816.78,
                    "includeInNetWorth": True,
                    "hideFromList": False,
                    "hideTransactionsFromReports": False,
                },
                "errors": None,
            }
        }
        result = json.loads(
            await update_account(
                account_id="acc-1", name="Issuer Card Product (...0000)"
            )
        )
        assert result["updated"] is True
        assert result["applied"] == {"account_name": "Issuer Card Product (...0000)"}
        mock_monarch_client.update_account.assert_awaited_once_with(
            account_id="acc-1", account_name="Issuer Card Product (...0000)"
        )

    async def test_omitted_fields_are_not_sent(self, mock_monarch_client):
        """Only what the caller passed may reach Monarch, so an unrelated
        setting cannot be reset to a default as a side effect."""
        mock_monarch_client.update_account.return_value = {
            "updateAccount": {"account": {}, "errors": None}
        }
        await update_account(account_id="acc-1", include_in_net_worth=False)
        mock_monarch_client.update_account.assert_awaited_once_with(
            account_id="acc-1", include_in_net_worth=False
        )

    async def test_false_is_a_real_value_not_an_omission(self, mock_monarch_client):
        """include_in_net_worth=False is the whole point of the flag; a falsy
        check rather than an `is not None` check would silently drop it."""
        mock_monarch_client.update_account.return_value = {
            "updateAccount": {"account": {}, "errors": None}
        }
        await update_account(
            account_id="acc-1",
            hide_from_summary_list=False,
            hide_transactions_from_reports=False,
        )
        _, kwargs = mock_monarch_client.update_account.await_args
        assert kwargs["hide_from_summary_list"] is False
        assert kwargs["hide_transactions_from_reports"] is False

    async def test_zero_balance_is_not_treated_as_omitted(self, mock_monarch_client):
        """Setting a paid-off account to 0.00 is a legitimate correction."""
        mock_monarch_client.update_account.return_value = {
            "updateAccount": {"account": {}, "errors": None}
        }
        await update_account(account_id="acc-1", balance=0.0)
        _, kwargs = mock_monarch_client.update_account.await_args
        assert kwargs["account_balance"] == 0.0

    async def test_no_fields_is_an_error_not_a_silent_noop(self, mock_monarch_client):
        result = json.loads(await update_account(account_id="acc-1"))
        assert result["error"] is True
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_dry_run_reports_current_and_proposed_without_writing(
        self, mock_monarch_client
    ):
        result = json.loads(
            await update_account(account_id="acc-1", name="Renamed", dry_run=True)
        )
        assert result["dry_run"] is True
        assert result["current"]["name"] == "Checking Account"
        assert result["proposed"] == {"account_name": "Renamed"}
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_dry_run_on_unknown_account_errors(self, mock_monarch_client):
        result = json.loads(
            await update_account(account_id="nope", name="X", dry_run=True)
        )
        assert result["error"] is True
        assert "not found" in result["message"]

    async def test_monarch_payload_errors_are_surfaced(self, mock_monarch_client):
        mock_monarch_client.update_account.return_value = {
            "updateAccount": {
                "account": None,
                "errors": [{"message": "invalid account type"}],
            }
        }
        result = json.loads(await update_account(account_id="acc-1", name="X"))
        # Rejections use the json_rejected shape shared by the other mutators
        # (see #125), rather than the json_error shape used for exceptions.
        assert result["success"] is False
        assert "invalid account type" in json.dumps(result)


def _rate_mutation_result(**account):
    return {"updateAccount": {"account": {"id": "acc-1", **account}, "errors": None}}


def _sent_input(mock_client):
    return _update_calls(mock_client)[-1].kwargs["variables"]["input"]


def _update_calls(mock_client):
    return [c for c in mock_client.gql_call.await_args_list
            if c.kwargs.get("operation") == "Common_UpdateAccount"]


def _assert_no_update_sent(mock_client):
    assert _update_calls(mock_client) == []
    mock_monarch_update = mock_client.update_account
    mock_monarch_update.assert_not_awaited()


class TestUpdateAccountRates:
    """Interest rates and payments, which the library's update_account cannot
    send, go through the same Common_UpdateAccount mutation directly."""

    async def test_sets_credit_card_apr(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(apr=29.99)

        result = json.loads(await update_account(account_id="acc-1", apr=29.99))

        assert result["updated"] is True
        assert result["account"]["apr"] == 29.99
        assert _sent_input(mock_monarch_client) == {"id": "acc-1", "apr": 29.99}
        assert (mock_monarch_client.gql_call.await_args.kwargs["operation"]
                == "Common_UpdateAccount")
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_maps_every_rate_field_to_the_api_name(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(
            account_id="acc-1",
            interest_rate=6.5,
            interest_rate_type="variable",
            minimum_payment=250.0,
            planned_payment=400.0,
            credit_limit=8400.0,
            exclude_from_debt_paydown=True,
        )

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1",
            "interestRate": 6.5,
            "interestRateType": "variable",
            "minimumPayment": 250.0,
            "plannedPayment": 400.0,
            "limit": 8400.0,
            "excludeFromDebtPaydown": True,
        }

    async def test_basic_fields_travel_in_the_same_request(self, mock_monarch_client):
        """Mixing a rename with a rate is one write, not two that can half-apply."""
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(
            account_id="acc-1", name="U.S. Bank Visa (...0852)", apr=29.99,
            include_in_net_worth=False,
        )

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1",
            "name": "U.S. Bank Visa (...0852)",
            "includeInNetWorth": False,
            "apr": 29.99,
        }
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_zero_is_a_real_value(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(account_id="acc-1", interest_rate=0.0, minimum_payment=0.0)

        sent = _sent_input(mock_monarch_client)
        assert sent["interestRate"] == 0.0
        assert sent["minimumPayment"] == 0.0

    @pytest.mark.parametrize("kwargs", [
        {"apr": 101},
        {"apr": -1},
        {"interest_rate": 250.0},
        {"minimum_payment": -5.0},
        {"credit_limit": -1.0},
        {"interest_rate_type": "FIXED"},
        {"interest_rate_type": "adjustable"},
    ])
    async def test_rejects_invalid_values_before_writing(
        self, mock_monarch_client, kwargs
    ):
        result = json.loads(await update_account(account_id="acc-1", **kwargs))

        assert result["error"] is True
        mock_monarch_client.gql_call.assert_not_awaited()
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_dry_run_shows_current_rates_without_writing(
        self, mock_monarch_client
    ):
        result = json.loads(
            await update_account(account_id="acc-1", apr=29.99, dry_run=True)
        )

        assert result["dry_run"] is True
        assert "apr" in result["current"]
        assert result["proposed"] == {"apr": 29.99}
        _assert_no_update_sent(mock_monarch_client)

    async def test_monarch_rejection_is_surfaced(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = {"updateAccount": {
            "account": None,
            "errors": {"message": "apr is not valid for this account",
                       "fieldErrors": [{"field": "apr", "messages": ["invalid"]}]},
        }}

        result = json.loads(await update_account(account_id="acc-1", apr=29.99))

        assert result["success"] is False
        assert "apr is not valid" in json.dumps(result)


class TestGetAccountsRates:
    async def test_includes_rate_and_payment_fields(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {"accounts": [{
            "id": "acc-9",
            "displayName": "U.S. Bank Visa",
            "type": {"name": "credit"},
            "apr": 29.99,
            "interestRate": None,
            "minimumPayment": 35.0,
            "limit": 8400.0,
        }]}

        account = json.loads(await get_accounts())[0]

        assert account["apr"] == 29.99
        assert account["interest_rate"] is None
        assert account["minimum_payment"] == 35.0
        assert account["credit_limit"] == 8400.0


class TestUpdateAccountNotesAndBudget:
    """notes and hideInBudget, like the rate fields, are not writable through
    the library and go through Common_UpdateAccount directly."""

    async def test_sets_notes_and_skip_paydown_budgeting(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(
            notes="Zinala operating card", hideInBudget=True)

        result = json.loads(await update_account(
            account_id="acc-1", notes="Zinala operating card", skip_paydown_budgeting=True))

        assert result["updated"] is True
        assert result["account"]["notes"] == "Zinala operating card"
        assert result["account"]["skip_paydown_budgeting"] is True
        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "notes": "Zinala operating card", "hideInBudget": True,
        }
        mock_monarch_client.update_account.assert_not_awaited()

    async def test_empty_notes_clears_rather_than_being_skipped(
        self, mock_monarch_client
    ):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(notes="")

        await update_account(account_id="acc-1", notes="")

        assert _sent_input(mock_monarch_client) == {"id": "acc-1", "notes": ""}

    async def test_false_skip_paydown_budgeting_is_sent(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(account_id="acc-1", skip_paydown_budgeting=False)

        assert _sent_input(mock_monarch_client)["hideInBudget"] is False

    async def test_other_hide_flags_ride_along_in_one_request(
        self, mock_monarch_client
    ):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(
            account_id="acc-1", hide_from_summary_list=True,
            include_in_net_worth=False, hide_transactions_from_reports=True,
            skip_paydown_budgeting=True,
        )

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "hideFromList": True, "includeInNetWorth": False,
            "hideTransactionsFromReports": True, "hideInBudget": True,
        }
        assert len(_update_calls(mock_monarch_client)) == 1


class TestGetAccountsNotesAndBudget:
    async def test_merges_notes_and_skip_paydown_budgeting(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {"accounts": [
            {"id": "acc-1", "displayName": "Checking"},
            {"id": "acc-2", "displayName": "Old card"},
        ]}
        mock_monarch_client.gql_call.return_value = {"accounts": [
            {"id": "acc-1", "notes": "Main operating account", "hideInBudget": False},
            {"id": "acc-2", "notes": None, "hideInBudget": True},
        ]}

        rows = {r["id"]: r for r in json.loads(await get_accounts())}

        assert rows["acc-1"]["notes"] == "Main operating account"
        assert rows["acc-1"]["skip_paydown_budgeting"] is False
        assert rows["acc-2"]["notes"] is None
        assert rows["acc-2"]["skip_paydown_budgeting"] is True

    async def test_listing_survives_a_failed_extras_read(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {"accounts": [
            {"id": "acc-1", "displayName": "Checking"},
        ]}
        mock_monarch_client.gql_call.side_effect = RuntimeError("field not available")

        rows = json.loads(await get_accounts())

        assert rows[0]["name"] == "Checking"
        assert "notes" not in rows[0]


class TestUpdateAccountBusinessInvertAndClose:
    """Account-level business, balance inversion and closing/reopening, all
    sent through Common_UpdateAccount as Monarch's own account form does."""

    async def test_sets_account_business(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(
            businessEntity={"id": "biz_1", "name": "Zinala Baking Supply"})

        result = json.loads(await update_account(
            account_id="acc-1", business_entity_id="biz_1"))

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "businessEntityId": "biz_1"}
        assert result["account"]["business_entity"] == "Zinala Baking Supply"
        assert result["account"]["business_entity_id"] == "biz_1"

    async def test_none_removes_account_business(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result()

        await update_account(account_id="acc-1", business_entity_id="None")

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "businessEntityId": None}

    async def test_blank_business_is_refused(self, mock_monarch_client):
        result = json.loads(await update_account(
            account_id="acc-1", business_entity_id="  "))

        assert result["error"] is True
        _assert_no_update_sent(mock_monarch_client)

    async def test_invert_synced_balance(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(
            invertSyncedBalance=True)

        result = json.loads(await update_account(
            account_id="acc-1", invert_synced_balance=True))

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "invertSyncedBalance": True}
        assert result["account"]["invert_synced_balance"] is True

    async def test_close_sends_the_closing_date(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(
            deactivatedAt="2026-11-30")

        result = json.loads(await update_account(
            account_id="acc-1", close_account_on="2026-11-30"))

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "deactivatedAt": "2026-11-30"}
        assert result["account"]["closed_on"] == "2026-11-30"

    async def test_reopen_clears_the_closing_date(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = _rate_mutation_result(
            deactivatedAt=None)

        await update_account(account_id="acc-1", reopen_account=True)

        assert _sent_input(mock_monarch_client) == {
            "id": "acc-1", "deactivatedAt": None}

    async def test_reopen_false_sends_nothing(self, mock_monarch_client):
        result = json.loads(await update_account(
            account_id="acc-1", reopen_account=False))

        assert result["error"] is True
        _assert_no_update_sent(mock_monarch_client)

    @pytest.mark.parametrize("kwargs", [
        {"close_account_on": "2026-11-30", "reopen_account": True},
        {"close_account_on": "11/30/2026"},
        {"close_account_on": "2999-01-01"},
    ])
    async def test_invalid_close_requests_are_refused(
        self, mock_monarch_client, kwargs
    ):
        result = json.loads(await update_account(account_id="acc-1", **kwargs))

        assert result["error"] is True
        _assert_no_update_sent(mock_monarch_client)

    async def test_dry_run_does_not_close(self, mock_monarch_client):
        result = json.loads(await update_account(
            account_id="acc-1", close_account_on="2026-11-30", dry_run=True))

        assert result["dry_run"] is True
        assert result["proposed"] == {"close_account_on": "2026-11-30"}
        _assert_no_update_sent(mock_monarch_client)


class TestGetAccountsBusinessAndState:
    async def test_includes_business_invert_and_closed_on(self, mock_monarch_client):
        mock_monarch_client.get_accounts.return_value = {"accounts": [
            {"id": "acc-1", "displayName": "U.S. Bank (...8995)"},
        ]}
        mock_monarch_client.gql_call.return_value = {"accounts": [{
            "id": "acc-1", "notes": None, "hideInBudget": False,
            "invertSyncedBalance": False, "deactivatedAt": None,
            "businessEntity": {"id": "biz_1", "name": "Zinala Baking Supply"},
        }]}

        row = json.loads(await get_accounts())[0]

        assert row["business_entity"] == "Zinala Baking Supply"
        assert row["business_entity_id"] == "biz_1"
        assert row["invert_synced_balance"] is False
        assert row["closed_on"] is None
