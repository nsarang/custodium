"""
Functions and processor classes for executing transactions and tracking Canadian ACB/capital gains.
"""

import datetime as dt
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

import pandas as pd

from custodium.exchange import BankofCanadaRates
from custodium.portfolio import Asset, Holdings, Transaction

FALLBACK_CURRENCIES = frozenset({"CAD", "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD"})


class TransactionProcessor:
    """
    Processes investment transactions chronologically, updating holdings and
    calculating Canadian (CRA) adjusted cost base (ACB), capital gains/losses,
    and 30-day superficial losses (ITA s. 261(2), s. 40(1)(a), s. 47(1), s. 54).
    """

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

        if "Vest" in trx.description and trx.quantity > 0:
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

        pending_superficial_loss: Dict[str, Decimal] = {}

        for idx, trx in enumerate(ordered):
            gain, processed_trx = self.process_one(trx)
            processed.append(processed_trx)

            if trx.quantity > 0:
                self._apply_pending_superficial_loss(trx, pending_superficial_loss)

            if (
                self.apply_superficial_loss
                and gain is not None
                and not gain["Is FX"]
                and gain["Capital Gain"] < 0
            ):
                self._apply_superficial_loss(idx, trx, gain, ordered, pending_superficial_loss)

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
        return symbol in FALLBACK_CURRENCIES

    def _resolve_rate(self, trx: Transaction) -> Decimal:
        if trx.quote_to_reporting_rate is None:
            if trx.quote_currency == self.reporting_currency:
                trx.quote_to_reporting_rate = Decimal("1")
            else:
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

        gross_proceeds = gross_quote * rate
        outlays = trx.fees * rate
        net_proceeds = gross_proceeds - outlays

        gain = None
        if trx.base_currency != self.reporting_currency:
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
            net_proceeds,
            date=trx.date,
            update_acb=trx.quote_currency != self.reporting_currency,
        )

        self.holdings.update(base_holding)
        self.holdings.update(quote_holding)
        return gain

    def _apply_pending_superficial_loss(
        self, trx: Transaction, pending: Dict[str, Decimal]
    ) -> None:
        if trx.base_currency not in pending:
            return
        deferred_loss = pending.pop(trx.base_currency)
        holding = self.holdings.get(trx.base_currency, trx.date)
        if holding is not None and holding.quantity > 0:
            holding.add_cost_base(deferred_loss)
            self.holdings.update(holding)

    def _apply_superficial_loss(
        self,
        idx: int,
        trx: Transaction,
        gain: dict,
        transactions: List[Transaction],
        pending: Dict[str, Decimal],
    ) -> None:
        asset = gain["Asset"]
        sale_date = dt.date.fromisoformat(trx.date)
        window_start = sale_date - dt.timedelta(days=30)
        window_end = sale_date + dt.timedelta(days=30)

        acquired_in_window = sum(
            (
                t.quantity
                for t in transactions
                if t.base_currency == asset
                and t.quantity > 0
                and window_start <= dt.date.fromisoformat(t.date) <= window_end
            ),
            Decimal("0"),
        )

        current_holding = self.holdings.get(asset, trx.date)
        ending_balance = current_holding.quantity if current_holding is not None else Decimal("0")
        for later_trx in transactions[idx + 1 :]:
            if dt.date.fromisoformat(later_trx.date) > window_end:
                break
            if later_trx.base_currency == asset:
                ending_balance += later_trx.quantity

        if acquired_in_window <= 0 or ending_balance <= 0:
            return

        qty_sold = gain["Quantity"]
        affected = min(qty_sold, acquired_in_window, ending_balance)
        denied_loss = abs(gain["Capital Gain"]) * affected / qty_sold
        gain["Superficial Loss"] = denied_loss
        gain["Capital Gain"] += denied_loss

        if current_holding is not None and current_holding.quantity > 0:
            current_holding.add_cost_base(denied_loss)
            self.holdings.update(current_holding)
        else:
            pending[asset] = pending.get(asset, Decimal("0")) + denied_loss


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
    decimal_columns = ["quantity", "price", "fees"]
    trxs_log = pd.read_csv(file_path, dtype=str)
    trxs_log.columns = [col.lower().replace(" ", "_") for col in trxs_log.columns]
    trxs_log.index.name = "id"
    trxs_log = trxs_log.sort_values(["date", "id"]).fillna(
        {"description": "", "fees": 0, "note": ""}
    )
    for col in decimal_columns:
        trxs_log[col] = trxs_log[col].apply(
            lambda x: Decimal(x.replace(",", "")) if x else Decimal(0)
        )

    assert trxs_log.isnull().sum().sum() == 0, "Missing values found."
    trxs = trxs_log.apply(lambda r: Transaction(**r), axis=1).tolist()
    return trxs, trxs_log
