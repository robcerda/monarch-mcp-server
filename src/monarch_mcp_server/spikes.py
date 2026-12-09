"""Detect one-day net-worth spikes caused by settlement timing.

When money moves between two linked accounts, the receiving institution can
report it a day (or a weekend) before the sending one debits it. Monarch
snapshots each account independently, so the amount is counted twice until
the slower side catches up: net worth jumps on day D and falls back on day R.

The fix is to pull the lagging account's move forward onto D..R-1. This
module finds those spikes and the per-snapshot corrections, in the shape
``upload_account_balance_history`` accepts. It never writes anything.
"""

from datetime import date, timedelta
from typing import Dict, List, Optional, Set


def _days(first: date, last: date) -> List[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _carry_forward(snapshots: Dict[str, float], days: List[date]) -> Dict[date, float]:
    """Daily balances with gaps filled from the last known snapshot (0 before any)."""
    out: Dict[date, float] = {}
    last = 0.0
    for d in days:
        value = snapshots.get(d.isoformat())
        if value is not None:
            last = float(value)
        out[d] = last
    return out


def detect_settlement_spikes(
    histories: Dict[str, Dict[str, float]],
    names: Dict[str, str],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    min_amount: float = 1000.0,
    tolerance: float = 0.15,
    max_lag_days: int = 4,
    market_accounts: Optional[Set[str]] = None,
) -> dict:
    """Find spike-and-revert days in net worth and the legs that lagged.

    Args:
        histories: account_id -> {ISO date: balance} for every net-worth account.
        names: account_id -> display name (missing ids fall back to the id).
        start_date / end_date: only report spikes starting in this ISO range.
        min_amount: ignore net-worth moves and account legs smaller than this.
        tolerance: how closely the revert must cancel the spike, and how
            closely the lagging legs must add up to it (fraction, 0.15 = 15%).
        max_lag_days: longest settlement gap to look across (covers weekends).
        market_accounts: ids whose balances move with prices (brokerages).
            A spike whose legs are all market accounts is price noise, not
            settlement, and is skipped.

    Returns:
        {"spikes": [...], "corrections": {account_id: {ISO date: balance}}}
    """
    all_dates = [date.fromisoformat(d) for h in histories.values() for d in h]
    if not all_dates:
        return {"spikes": [], "corrections": {}}

    days = _days(min(all_dates), max(all_dates))
    daily = {aid: _carry_forward(h, days) for aid, h in histories.items()}

    def delta(aid: str, i: int) -> float:
        return daily[aid][days[i]] - daily[aid][days[i - 1]]

    net = [sum(daily[aid][d] for aid in daily) for d in days]
    lo = date.fromisoformat(start_date) if start_date else days[0]
    hi = date.fromisoformat(end_date) if end_date else days[-1]

    spikes: List[dict] = []
    corrections: Dict[str, Dict[str, float]] = {}

    i = 1
    while i < len(days):
        spike = net[i] - net[i - 1]
        if abs(spike) < min_amount or not (lo <= days[i] <= hi):
            i += 1
            continue

        revert_i = None
        for k in range(1, max_lag_days + 1):
            j = i + k
            if j >= len(days):
                break
            move = net[j] - net[j - 1]
            if move * spike < 0 and abs(move + spike) <= tolerance * abs(spike):
                revert_i = j
                break
        if revert_i is None:
            i += 1
            continue

        revert = net[revert_i] - net[revert_i - 1]
        target = min(abs(spike), abs(revert))
        sign = 1 if spike > 0 else -1

        candidates = sorted(
            (
                (aid, delta(aid, revert_i))
                for aid in daily
                if -sign * delta(aid, revert_i) >= min_amount
            ),
            key=lambda c: -abs(c[1]),
        )
        legs: List[dict] = []
        fixes: Dict[str, Dict[str, float]] = {}
        covered = 0.0
        for aid, move in candidates:
            if covered >= target * (1 - tolerance):
                break
            if covered + abs(move) > target * (1 + tolerance):
                continue
            covered += abs(move)
            fixed, missing = [], []
            for d in days[i:revert_i]:
                iso = d.isoformat()
                if iso in histories[aid]:
                    fixes.setdefault(aid, {})[iso] = round(daily[aid][d] + move, 2)
                    fixed.append(iso)
                else:
                    missing.append(iso)
            legs.append({
                "account_id": aid,
                "account_name": names.get(aid, aid),
                "delta": round(move, 2),
                "corrected_dates": fixed,
                "uncorrectable_dates": missing,
            })

        leads = [
            {"account_id": aid, "account_name": names.get(aid, aid), "delta": round(delta(aid, i), 2)}
            for aid in daily
            if sign * delta(aid, i) >= min_amount
        ]
        involved = {leg["account_id"] for leg in leads + legs}
        if market_accounts is not None and involved <= market_accounts:
            i += 1  # price noise across brokerages, not a settlement gap
            continue

        for aid, by_date in fixes.items():
            corrections.setdefault(aid, {}).update(by_date)
        spikes.append({
            "start_date": days[i].isoformat(),
            "revert_date": days[revert_i].isoformat(),
            "spike_amount": round(spike, 2),
            "revert_amount": round(revert, 2),
            "lead_legs": leads,
            "lagging_legs": legs,
            "unexplained": round(target - covered, 2),
        })
        i = revert_i + 1

    return {"spikes": spikes, "corrections": corrections}
