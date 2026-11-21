"""What is new about the household's homes since the last property letter (requirement FR-64, report design §52).

The property letter's figures (a six-month median, a count) absorb a new deal without saying so. This module turns the
ledger's deal sightings (`ledger.deal_news`: what a sync saw for the first time) into the letter's "since the last
letter" card: per home and per move-target complex, the trades and jeonse contracts newly filed and the trades newly
cancelled. A trade is filed within 30 days of its contract, so "new" means newly filed, and the card shows the
contract date. Complex names stay on this PC; the card is rendered by code and nothing here goes to the model.
"""
import statistics
from collections import Counter
from datetime import date
from decimal import Decimal
from typing import Any

RECENT_DAYS = 183    # The comparison median is of the same six months the letter's estimate reads.
FALLBACK_DAYS = 7    # The window of a first property letter, which has no earlier one to count from.
_KEY = ("deal_date", "area", "price", "monthly_rent", "floor")


def build(sightings: list[dict[str, Any]], deals: list[dict[str, Any]], places: list[tuple[str, str, bool]], *,
          today: date) -> list[dict[str, Any]]:
    """The news per place, in the order of `places` ((ref, label, is a move target)).

    Each place carries `trades` and `jeonse` (newly filed and not cancelled, newest contract first, each with its
    count of identical deals), `monthly_rents` (a count: a rent with a monthly payment says little about the price),
    `cancelled` (trades whose cancellation was newly filed) and the median of the earlier trades of the last six
    months (`prior_median` of `prior_basis` deals, None without one) that each new trade is set against (`vs_prior`).
    A move target carries its trades and cancellations only. A place with nothing new has empty lists.
    """
    standing = {(d["property_ref"], d["kind"], *(d[c] for c in _KEY)): int(d["active_count"]) for d in deals}
    found = []
    for ref, label, target in places:
        mine = _per_deal([s for s in sightings if s["property_ref"] == ref], ref, standing)
        trades = _filed(mine, "trade")
        median, basis = _prior(deals, ref, mine, today)
        for trade in trades:
            trade["vs_prior"] = None if median is None else trade["price"] / median - 1
        # A move target is watched for its price: its rents would only lengthen the card (six targets filed 60 rent
        # contracts in the sample week of 2026-11-21).
        rents = [] if target else _filed(mine, "rent")
        found.append({"ref": ref, "label": label, "target": target, "trades": trades,
                      "prior_median": median, "prior_basis": basis,
                      "jeonse": [r for r in rents if not r["monthly_rent"]],
                      "monthly_rents": sum(r["count"] for r in rents if r["monthly_rent"]),
                      "cancelled": [_entry(s, s["cancelled"]) for s in mine
                                    if s["kind"] == "trade" and s["cancelled"] > 0]})
    return found


def quiet(place: dict[str, Any]) -> bool:
    """Whether a place has nothing new to show."""
    return not (place["trades"] or place["jeonse"] or place["monthly_rents"] or place["cancelled"])


def _per_deal(sightings: list[dict[str, Any]], ref: str, standing: dict[tuple[str, ...], int]) -> list[dict[str, Any]]:
    """One row per deal, newest contract first, with the window's filings and cancellations added up and `live`: how
    many of the new filings stand now. A trade filed on one day and cancelled on another inside the window is a
    cancellation, not a new trade (Codex review 2026-11-21: the two sightings were read apart). A deal the store no
    longer holds falls back to the window's own sums."""
    merged: dict[tuple[str, ...], dict[str, Any]] = {}
    for s in sightings:
        key = (s["kind"], *(s[c] for c in _KEY))
        row = merged.setdefault(key, {**s, "reported": 0, "cancelled": 0})
        row["reported"] += s["reported"]
        row["cancelled"] += s["cancelled"]
        row["contract_type"] = row.get("contract_type") or s.get("contract_type")
    for (kind, *rest), row in merged.items():
        now = standing.get((ref, kind, *rest))
        row["live"] = max(0, row["reported"] - row["cancelled"] if now is None else min(row["reported"], now))
    return sorted(merged.values(), key=lambda s: s["deal_date"], reverse=True)


def _entry(sighting: dict[str, Any], count: int) -> dict[str, Any]:
    return {"deal_date": date.fromisoformat(sighting["deal_date"]), "price": Decimal(sighting["price"]),
            "monthly_rent": Decimal(sighting["monthly_rent"]), "floor": sighting["floor"], "count": count,
            "contract_type": sighting.get("contract_type")}


def _filed(sightings: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """The deals of `kind` newly filed and still standing, from `_per_deal` rows."""
    return [_entry(s, s["live"]) for s in sightings if s["kind"] == kind and s["live"] > 0]


def _prior(deals: list[dict[str, Any]], ref: str, sightings: list[dict[str, Any]], today: date
           ) -> tuple[Decimal | None, int]:
    """From `_per_deal` rows: (median, count) of the place's standing trades of the last six months without the newly filed ones, so a new
    trade is compared with the market before it and not with itself."""
    fresh: Counter[tuple[str, ...]] = Counter()
    for s in sightings:
        if s["kind"] == "trade":
            fresh[tuple(s[c] for c in _KEY)] += s["live"]
    prices: list[Decimal] = []
    for deal in deals:
        if deal["property_ref"] != ref or deal["kind"] != "trade":
            continue
        if not 0 <= (today - date.fromisoformat(deal["deal_date"])).days <= RECENT_DAYS:
            continue
        earlier = max(0, int(deal["active_count"]) - max(0, fresh[tuple(deal[c] for c in _KEY)]))
        prices.extend([Decimal(deal["price"])] * earlier)
    return (Decimal(statistics.median(prices)), len(prices)) if prices else (None, 0)
