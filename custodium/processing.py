"""
Functions and processor classes for executing transactions and tracking Canadian ACB/capital gains.
"""

import datetime as dt
from decimal import Decimal
from typing import ClassVar, Dict, List, Optional, Tuple

import pandas as pd

from custodium.exchange import BankofCanadaRates
from custodium.portfolio import Asset, Holdings, Transaction


class SuperficialLossTracker:
    """
    Tracks 61-day superficial loss windows (ITA s. 54, s. 40(2)(g)(i), s. 53(1)(f))
    across a chronological transaction list without double-counting replacement shares
    or mutating pre-window holdings before a future repurchase occurs.
    """

    def __init__(self, transactions: List[Transaction]) -> None:
        self.transactions = transactions
        self.dates = [dt.date.fromisoformat(t.date[:10]) for t in transactions]
        self.remaining_acq_qty: Dict[int, Decimal] = {
            i: t.quantity for i, t in enumerate(transactions) if t.quantity > 0
        }
        self.deferred_acb: Dict[int, Decimal] = {}

    def apply_deferred_acb(self, idx: int, trx: Transaction, holdings: Holdings) -> None:
        """Apply any denied superficial loss queued for acquisition `idx`."""
        denied = self.deferred_acb.pop(idx, Decimal("0"))
        if denied <= 0:
            return
        holding = holdings.get(trx.base_currency, trx.date)
        if holding is not None and holding.quantity > 0:
            holding.add_cost_base(denied)
            holdings.update(holding)

    def process_daily_losses(
        self,
        last_idx_of_day: int,
        date_str: str,
        asset: str,
        loss_gains: List[dict],
        holdings: Holdings,
    ) -> None:
        """
        Evaluate superficial losses for all same-day loss fills of `asset` together so
        order splitting cannot alter the recognized loss or remaining ACB.
        """
        sale_date = self.dates[last_idx_of_day]
        window_start = sale_date - dt.timedelta(days=30)
        window_end = sale_date + dt.timedelta(days=30)

        current_holding = holdings.get(asset, date_str)
        pre_capacity = current_holding.quantity if current_holding is not None else Decimal("0")

        pre_acqs = [
            i
            for i in range(last_idx_of_day + 1)
            if self.transactions[i].base_currency == asset
            and self.remaining_acq_qty.get(i, Decimal("0")) > 0
            and self.dates[i] >= window_start
        ]
        post_acqs = [
            i
            for i in range(last_idx_of_day + 1, len(self.transactions))
            if self.transactions[i].base_currency == asset
            and self.remaining_acq_qty.get(i, Decimal("0")) > 0
            and self.dates[i] <= window_end
        ]

        usable_pre = min(
            sum((self.remaining_acq_qty[i] for i in pre_acqs), Decimal("0")), pre_capacity
        )
        usable_post = sum((self.remaining_acq_qty[i] for i in post_acqs), Decimal("0"))
        available_acquired = usable_pre + usable_post
        if available_acquired <= 0:
            return

        ending_balance = self._ending_balance(last_idx_of_day, asset, window_end, current_holding)
        if ending_balance <= 0:
            return

        total_qty_sold = sum((g["Quantity"] for g in loss_gains), Decimal("0"))
        total_raw_loss = sum((abs(g["Capital Gain"]) for g in loss_gains), Decimal("0"))
        affected = min(total_qty_sold, available_acquired, ending_balance)
        total_denied = total_raw_loss * affected / total_qty_sold

        for g in loss_gains:
            fill_denied = total_denied * abs(g["Capital Gain"]) / total_raw_loss
            g["Superficial Loss"] = fill_denied
            g["Capital Gain"] += fill_denied

        self._allocate_denied_loss(
            pre_acqs=pre_acqs,
            post_acqs=post_acqs,
            pre_capacity=pre_capacity,
            affected=affected,
            denied_loss=total_denied,
            current_holding=current_holding,
            holdings=holdings,
        )

    def _ending_balance(
        self,
        sale_idx: int,
        asset: str,
        window_end: dt.date,
        current_holding: Optional[Asset],
    ) -> Decimal:
        balance = current_holding.quantity if current_holding is not None else Decimal("0")
        for j in range(sale_idx + 1, len(self.transactions)):
            if self.dates[j] > window_end:
                break
            if self.transactions[j].base_currency == asset:
                balance += self.transactions[j].quantity
        return balance

    def _allocate_denied_loss(
        self,
        *,
        pre_acqs: List[int],
        post_acqs: List[int],
        pre_capacity: Decimal,
        affected: Decimal,
        denied_loss: Decimal,
        current_holding: Optional[Asset],
        holdings: Holdings,
    ) -> None:
        to_allocate = affected
        pre_remaining = pre_capacity
        immediate_acb = Decimal("0")

        for acq_idx in pre_acqs:
            if to_allocate <= 0 or pre_remaining <= 0:
                break
            take = min(self.remaining_acq_qty[acq_idx], to_allocate, pre_remaining)
            self.remaining_acq_qty[acq_idx] -= take
            to_allocate -= take
            pre_remaining -= take
            immediate_acb += denied_loss * take / affected

        if immediate_acb > 0 and current_holding is not None:
            current_holding.add_cost_base(immediate_acb)
            holdings.update(current_holding)

        for acq_idx in post_acqs:
            if to_allocate <= 0:
                break
            take = min(self.remaining_acq_qty[acq_idx], to_allocate)
            self.remaining_acq_qty[acq_idx] -= take
            to_allocate -= take
            share_of_loss = denied_loss * take / affected
            self.deferred_acb[acq_idx] = (
                self.deferred_acb.get(acq_idx, Decimal("0")) + share_of_loss
            )


class TransactionProcessor:
    """
    Processes investment transactions chronologically, updating holdings and
    calculating Canadian (CRA) adjusted cost base (ACB), capital gains/losses,
    and 30-day superficial losses (ITA s. 261(2), s. 40(1)(a), s. 47(1), s. 54).
    """

    FALLBACK_CURRENCIES: ClassVar[frozenset] = frozenset(
        {"CAD", "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD"}
    )

    def __init__(
        self,
        holdings: Holdings,
        exchange: BankofCanadaRates,
        reporting_currency: str = "CAD",
        apply_superficial_loss: bool = True,
    ) -> None:
        self.holdings = holdings
        self.exchange = exchange
        self.reporting_currency = reporting_currency
        self.apply_superficial_loss = apply_superficial_loss

    def process_one(self, trx: Transaction) -> Tuple[Optional[dict], Transaction]:
        """Process a single transaction and return `(gain_record_or_None, trx)`."""
        rate = self._resolve_rate(trx)

        if trx.is_vest:
            self._process_vest(trx, rate)
            return None, trx

        if trx.quantity > 0:
            gain = self._process_buy(trx, rate)
        else:
            gain = self._process_sell(trx, rate)

        return gain, trx

    def process_all(
        self, transactions: List[Transaction]
    ) -> Tuple[Holdings, List[dict], List[Transaction]]:
        """Process a list of transactions in chronological order."""
        gains: List[dict] = []
        processed: List[Transaction] = []

        if not transactions:
            return self.holdings, gains, processed

        ordered = sorted(transactions, key=lambda x: x.date)
        self._ensure_reporting_currency_holding(ordered[0].date)
        tracker = SuperficialLossTracker(ordered) if self.apply_superficial_loss else None
        daily_losses: Dict[str, List[dict]] = {}

        for idx, trx in enumerate(ordered):
            gain, processed_trx = self.process_one(trx)
            processed.append(processed_trx)

            if tracker is not None:
                if trx.quantity > 0:
                    tracker.apply_deferred_acb(idx, trx, self.holdings)
                if gain is not None and not gain["Is FX"] and gain["Capital Gain"] < 0:
                    daily_losses.setdefault(gain["Asset"], []).append(gain)

                is_end_of_day = (
                    idx == len(ordered) - 1 or ordered[idx + 1].date[:10] != trx.date[:10]
                )
                if is_end_of_day and daily_losses:
                    for asset, loss_gains in daily_losses.items():
                        tracker.process_daily_losses(
                            idx, trx.date, asset, loss_gains, self.holdings
                        )
                    daily_losses.clear()

            if gain is not None:
                gains.append(gain)

        return self.holdings, gains, processed

    def _is_fx(self, symbol: str) -> bool:
        if symbol == self.reporting_currency:
            return False
        if hasattr(self.exchange, "is_currency"):
            return self.exchange.is_currency(symbol)
        currencies = getattr(self.exchange, "currencies", None)
        if currencies is not None:
            return symbol in currencies
        return symbol in self.FALLBACK_CURRENCIES

    def _resolve_rate(self, trx: Transaction) -> Decimal:
        if trx.quote_currency == self.reporting_currency:
            if trx.quote_to_reporting_rate is not None and trx.quote_to_reporting_rate != Decimal(
                "1"
            ):
                raise ValueError(
                    f"quote_to_reporting_rate must be 1 when quote_currency is "
                    f"{self.reporting_currency}, got {trx.quote_to_reporting_rate}"
                )
            trx.quote_to_reporting_rate = Decimal("1")
        elif trx.quote_to_reporting_rate is None:
            try:
                trx.quote_to_reporting_rate = self.exchange.get_rate(
                    trx.quote_currency, self.reporting_currency, trx.date
                )
            except Exception as e:
                raise ValueError(
                    f"Error getting rate for {trx.date} "
                    f"{trx.quote_currency} to {self.reporting_currency}: {e!s}"
                )
        return trx.quote_to_reporting_rate

    def _ensure_reporting_currency_holding(self, min_date: str) -> None:
        if self.holdings.get(self.reporting_currency) is None:
            self.holdings.add(Asset(asset=self.reporting_currency, date=min_date, acb=Decimal("1")))

    def _build_gain(
        self,
        *,
        date: str,
        asset: str,
        quantity: Decimal,
        gross_proceeds: Decimal,
        cost_base: Decimal,
        outlays: Decimal = Decimal("0"),
    ) -> dict:
        return {
            "Date": date,
            "Asset": asset,
            "Quantity": quantity,
            "Gross Proceeds": gross_proceeds,
            "Cost Base": cost_base,
            "Outlays": outlays,
            "Capital Gain": gross_proceeds - cost_base - outlays,
            "Superficial Loss": Decimal("0"),
            "Is FX": self._is_fx(asset),
        }

    def _process_vest(self, trx: Transaction, rate: Decimal) -> None:
        base_holding = self.holdings.get(trx.base_currency, trx.date, auto_create=True)
        fmv_reporting = (trx.quantity * trx.price + trx.fees) * rate
        base_holding.acquire(
            trx.quantity,
            fmv_reporting,
            date=trx.date,
            update_acb=trx.base_currency != self.reporting_currency,
        )
        self.holdings.update(base_holding)

    def _process_buy(self, trx: Transaction, rate: Decimal) -> Optional[dict]:
        base_holding = self.holdings.get(trx.base_currency, trx.date, auto_create=True)
        quote_holding = self.holdings.get(trx.quote_currency, trx.date, auto_create=True)

        qty_bought = trx.quantity
        quote_spent = qty_bought * trx.price + trx.fees
        quote_acb = quote_holding.acb
        quote_holding.dispose(quote_spent, date=trx.date)

        gain = None
        if trx.base_currency == self.reporting_currency:
            gain = self._build_gain(
                date=trx.date,
                asset=trx.quote_currency,
                quantity=quote_spent,
                gross_proceeds=qty_bought,
                cost_base=quote_spent * quote_acb,
            )
            base_holding.acquire(qty_bought, qty_bought, date=trx.date, update_acb=False)
        else:
            cost_reporting = quote_spent * rate
            if trx.quote_currency != self.reporting_currency:
                gain = self._build_gain(
                    date=trx.date,
                    asset=trx.quote_currency,
                    quantity=quote_spent,
                    gross_proceeds=cost_reporting,
                    cost_base=quote_spent * quote_acb,
                )
            base_holding.acquire(qty_bought, cost_reporting, date=trx.date, update_acb=True)

        self.holdings.update(base_holding)
        self.holdings.update(quote_holding)
        return gain

    def _process_sell(self, trx: Transaction, rate: Decimal) -> Optional[dict]:
        base_holding = self.holdings.get(trx.base_currency, trx.date, auto_create=True)
        quote_holding = self.holdings.get(trx.quote_currency, trx.date, auto_create=True)

        qty_sold = -trx.quantity
        gross_quote = qty_sold * trx.price
        net_quote_received = gross_quote - trx.fees
        base_acb = base_holding.acb
        base_holding.dispose(qty_sold, date=trx.date)

        gain = None
        if trx.base_currency == self.reporting_currency:
            # Selling reporting currency directly for foreign currency (e.g. CAD -> USD):
            # the actual CAD consideration spent is qty_sold, not net_quote_received * spot_rate.
            cost_of_acquired = qty_sold
        else:
            gross_proceeds = gross_quote * rate
            outlays = trx.fees * rate
            cost_of_acquired = gross_proceeds - outlays
            gain = self._build_gain(
                date=trx.date,
                asset=trx.base_currency,
                quantity=qty_sold,
                gross_proceeds=gross_proceeds,
                cost_base=qty_sold * base_acb,
                outlays=outlays,
            )

        quote_holding.acquire(
            net_quote_received,
            cost_of_acquired,
            date=trx.date,
            update_acb=trx.quote_currency != self.reporting_currency,
        )

        self.holdings.update(base_holding)
        self.holdings.update(quote_holding)
        return gain


def process_transaction(
    trx: Transaction,
    holdings: Holdings,
    exchange: BankofCanadaRates,
    reporting_currency: str = "CAD",
) -> Tuple[Optional[dict], Transaction]:
    """Process a single transaction, updating holdings in place and returning `(gain, trx)`."""
    processor = TransactionProcessor(
        holdings=holdings,
        exchange=exchange,
        reporting_currency=reporting_currency,
    )
    return processor.process_one(trx)


def process_transactions(
    transactions: List[Transaction],
    holdings: Holdings = None,
    exchange: BankofCanadaRates = None,
    reporting_currency: str = "CAD",
    apply_superficial_loss: bool = True,
) -> Tuple[Holdings, List[dict], List[Transaction]]:
    """Process a list of transactions chronologically and return `(holdings, gains, processed)`."""
    if holdings is None:
        holdings = Holdings()

    if not transactions:
        return holdings, [], []

    ordered = sorted(transactions, key=lambda x: x.date)
    if exchange is None:
        start_date = (dt.datetime.fromisoformat(ordered[0].date) - dt.timedelta(days=30)).strftime(
            "%Y-%m-%d"
        )
        exchange = BankofCanadaRates(start_date=start_date)

    processor = TransactionProcessor(
        holdings=holdings,
        exchange=exchange,
        reporting_currency=reporting_currency,
        apply_superficial_loss=apply_superficial_loss,
    )
    return processor.process_all(ordered)


def load_transactions(file_path) -> Tuple[List[Transaction], pd.DataFrame]:
    """Load transactions from a CSV file into a list of `Transaction` objects and a DataFrame."""
    trxs_log = pd.read_csv(file_path, dtype=str, keep_default_na=False)
    trxs_log.columns = [col.lower().replace(" ", "_") for col in trxs_log.columns]
    non_empty = trxs_log.apply(lambda col: col.str.strip().ne("")).any(axis=1)
    trxs_log = trxs_log[non_empty].copy()
    trxs_log.index.name = "id"
    trxs_log = trxs_log.sort_values(["date", "id"])

    def parse_decimal(value: str) -> Decimal:
        return Decimal(value.replace(",", "").strip())

    for col in ("quantity", "price"):
        if trxs_log[col].str.strip().eq("").any():
            raise ValueError(f"Missing required '{col}' value in transactions CSV")
        trxs_log[col] = trxs_log[col].map(parse_decimal)

    if "fees" in trxs_log.columns:
        trxs_log["fees"] = trxs_log["fees"].map(
            lambda x: parse_decimal(x) if x.strip() else Decimal("0")
        )

    if "quote_to_reporting_rate" in trxs_log.columns:
        trxs_log["quote_to_reporting_rate"] = trxs_log["quote_to_reporting_rate"].map(
            lambda x: parse_decimal(x) if x.strip() else None
        )

    if "transaction_type" in trxs_log.columns:
        trxs_log["transaction_type"] = trxs_log["transaction_type"].map(lambda x: x.strip() or None)

    trxs = trxs_log.apply(lambda r: Transaction(**r), axis=1).tolist()
    return trxs, trxs_log
