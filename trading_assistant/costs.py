"""
Transaction costs for NSE cash equity at Angel One, and the slippage model.

Rates from Angel One's "Brokerage Charges, Transaction & Govt. Charges" page
(angelone.in/exchange-transaction-charges), read 2026-11-02:

                       delivery                    intraday
  brokerage            min(Rs 20, 0.1%) per executed order, floor Rs 5 (both)
  STT                  0.1% buy and sell           0.025% sell only
  NSE transaction      0.0030699% buy and sell     same
  SEBI turnover fee    Rs 10 per crore             same
  stamp duty           0.015% buy                  0.003% buy
  IPFT (NSE)           0.0000001%                  same
  GST                  18% on brokerage + transaction + SEBI + IPFT
  DP charge            Rs 20 per scrip per sell day (+GST), delivery sells only

The 30-day "Rs 0 brokerage up to Rs 500" onboarding offer is ignored on
purpose: a backtest should not depend on a promotion. Angel One may change
these with 30 days' notice — re-check before trusting a cost-sensitive result.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

VERIFIED_ON = "2026-11-02"


@dataclass(frozen=True)
class ChargeSchedule:
    brokerage_pct: float = 0.001
    brokerage_cap: float = 20.0
    brokerage_min: float = 5.0
    stt_delivery: float = 0.001
    stt_intraday_sell: float = 0.00025
    exchange_txn: float = 0.000030699
    sebi_fee: float = 10 / 1e7
    stamp_delivery_buy: float = 0.00015
    stamp_intraday_buy: float = 0.00003
    ipft: float = 0.000000001
    gst: float = 0.18
    dp_charge: float = 20.0
    source: str = f"Angel One published tariff, verified {VERIFIED_ON}"

    def to_dict(self) -> dict:
        return asdict(self)


_COMPONENTS = ("brokerage", "stt", "exchange_txn", "sebi", "stamp", "ipft", "dp", "gst")


def value_charges(side: str, value: float, product: str,
                  sched: ChargeSchedule = ChargeSchedule(), dp_applies: bool = False) -> dict:
    """All charges for one executed ORDER of total traded `value` (rupees)."""
    if value <= 0:
        return {k: 0.0 for k in _COMPONENTS} | {"total": 0.0}
    sell = side.upper() == "SELL"
    delivery = product.upper() == "DELIVERY"
    brokerage = max(sched.brokerage_min, min(sched.brokerage_cap, value * sched.brokerage_pct))
    brokerage = min(brokerage, value)                      # never more than the trade itself
    if delivery:
        stt = value * sched.stt_delivery
        stamp = 0.0 if sell else value * sched.stamp_delivery_buy
    else:
        stt = value * sched.stt_intraday_sell if sell else 0.0
        stamp = 0.0 if sell else value * sched.stamp_intraday_buy
    txn = value * sched.exchange_txn
    sebi = value * sched.sebi_fee
    ipft = value * sched.ipft
    dp = sched.dp_charge if (delivery and sell and dp_applies) else 0.0
    gst = (brokerage + txn + sebi + ipft + dp) * sched.gst
    out = {"brokerage": brokerage, "stt": stt, "exchange_txn": txn, "sebi": sebi,
           "stamp": stamp, "ipft": ipft, "dp": dp, "gst": gst}
    out = {k: round(v, 4) for k, v in out.items()}
    out["total"] = round(sum(out.values()), 4)
    return out


def order_charges(side: str, qty: int, price: float, product: str,
                  sched: ChargeSchedule = ChargeSchedule(), dp_applies: bool = False) -> dict:
    """All charges for one executed order. `product` is INTRADAY or DELIVERY.
    `dp_applies`: first delivery sell of this scrip on this day."""
    if qty <= 0:
        return {k: 0.0 for k in _COMPONENTS} | {"total": 0.0}
    return value_charges(side, qty * price, product, sched, dp_applies)


def fill_charges(side: str, prev_value: float, new_value: float, product: str,
                 sched: ChargeSchedule = ChargeSchedule(), dp_applies: bool = False) -> dict:
    """Charges attributable to the newest fill(s) of one order: the order's
    charges at its new cumulative value minus those at its previous value.
    Brokerage is per executed ORDER (min Rs 20 / 0.1%, floor Rs 5), so an
    order filled in several pieces pays it once, exactly as a single fill
    would; the sum over all fills always equals value_charges(total)."""
    after = value_charges(side, new_value, product, sched, dp_applies)
    before = value_charges(side, prev_value, product, sched, dp_applies and prev_value > 0)
    out = {k: round(after[k] - before[k], 4) for k in _COMPONENTS}
    out["total"] = round(after["total"] - before["total"], 4)
    return out


@dataclass(frozen=True)
class SlippageModel:
    """Fills are moved against us by `bps` on every order. A fill forced at
    the bar open (a gap through a stop, a gap past the entry) takes the open
    price itself — the backtester never assumes a better price than was
    available. (The bar-volume participation cap lives in RiskLimits, so the
    paper engine and the backtester apply the same one.)"""
    bps: float = 5.0

    def buy(self, px: float) -> float:
        return px * (1 + self.bps / 10_000)

    def sell(self, px: float) -> float:
        return px * (1 - self.bps / 10_000)
