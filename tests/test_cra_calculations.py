from decimal import Decimal

import pandas as pd

from custodium.exchange import BankofCanadaRates
from custodium.portfolio import Asset, Holdings, Transaction
from custodium.processing import process_transaction, process_transactions
from custodium.reporting import calculate_yearly_gains
from custodium.utils import isclose


class MockExchange:
    """Deterministic exchange rate provider for TDD tests."""

    def __init__(self, rates_by_date=None, default_usd_cad=Decimal("1.30")):
        self.rates_by_date = rates_by_date or {}
        self.default_usd_cad = default_usd_cad

    @property
    def currencies(self):
        return {"CAD", "USD", "EUR"}

    def get_rate(self, base_currency, quote_currency, date):
        if base_currency == quote_currency:
            return Decimal("1")
        if quote_currency != "CAD":
            return self.get_rate(base_currency, "CAD", date) / self.get_rate(
                quote_currency, "CAD", date
            )
        if base_currency == "CAD":
            return Decimal("1")
        key = (base_currency, str(date))
        if key in self.rates_by_date:
            return self.rates_by_date[key]
        if base_currency == "USD":
            return self.default_usd_cad
        raise ValueError(f"No mock rate for {base_currency}/{quote_currency} on {date}")


class TestMultiCurrencyACBAndGains:
    def test_buy_and_sell_usd_stock_records_immediate_gain_and_spot_acb(self):
        """
        Example 1 from CRA rules (ITA s. 261(2), s. 40(1)(a), T4037):
        - Start with 1,000 USD at ACB 1.20 CAD/USD.
        - Jan 15 (FX 1.30): Buy 10 AAPL @ 100 USD (1,000 USD).
          * USD disposition: 1,000 * (1.30 - 1.20) = +100 CAD FX gain.
          * AAPL ACB: 1,000 * 1.30 / 10 = 130 CAD/share.
        - Jun 30 (FX 1.40): Sell 10 AAPL @ 150 USD (1,500 USD), keep USD.
          * AAPL disposition: 1,500 * 1.40 - 10 * 130 = 2,100 - 1,300 = +800 CAD gain.
          * New USD ACB: 1.40 CAD/USD.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.20"))
        )
        holdings.add(Asset(date="2023-01-01", asset="CAD", quantity=Decimal("0"), acb=Decimal("1")))

        exchange = MockExchange(
            rates_by_date={
                ("USD", "2023-01-15"): Decimal("1.30"),
                ("USD", "2023-06-30"): Decimal("1.40"),
            }
        )

        transactions = [
            Transaction(
                date="2023-01-15",
                description="Buy AAPL",
                base_currency="AAPL",
                quote_currency="USD",
                quantity=Decimal("10"),
                price=Decimal("100"),
                fees=Decimal("0"),
            ),
            Transaction(
                date="2023-06-30",
                description="Sell AAPL",
                base_currency="AAPL",
                quote_currency="USD",
                quantity=Decimal("-10"),
                price=Decimal("150"),
                fees=Decimal("0"),
            ),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        # Two dispositions: USD spent on Jan 15 (FX), and AAPL sold on Jun 30 (security)
        assert len(gains) == 2

        fx_gain = gains[0]
        assert fx_gain["Date"] == "2023-01-15"
        assert fx_gain["Asset"] == "USD"
        assert fx_gain["Is FX"] is True
        assert isclose(fx_gain["Capital Gain"], Decimal("100"))

        stock_gain = gains[1]
        assert stock_gain["Date"] == "2023-06-30"
        assert stock_gain["Asset"] == "AAPL"
        assert stock_gain["Is FX"] is False
        assert isclose(stock_gain["Gross Proceeds"], Decimal("2100"))
        assert isclose(stock_gain["Cost Base"], Decimal("1300"))
        assert isclose(stock_gain["Outlays"], Decimal("0"))
        assert isclose(stock_gain["Capital Gain"], Decimal("800"))

        # AAPL fully sold with zero dust; USD pool has 1,500 @ 1.40 CAD/USD
        aapl = holdings.get("AAPL")
        assert aapl.quantity == Decimal("0")
        usd = holdings.get("USD")
        assert usd.quantity == Decimal("1500")
        assert isclose(usd.acb, Decimal("1.40"))

    def test_sell_usd_stock_with_fees_tracks_gross_proceeds_and_outlays(self):
        """
        CRA Schedule 3 separates Gross Proceeds and Outlays (selling fees).
        Net proceeds in USD should also credit the USD cash balance accurately.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("50"), acb=Decimal("130"))
        )
        holdings.add(Asset(date="2023-01-01", asset="USD", quantity=Decimal("0"), acb=Decimal("0")))

        exchange = MockExchange(rates_by_date={("USD", "2023-02-01"): Decimal("1.35")})

        trx = Transaction(
            date="2023-02-01",
            description="Sell AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("-50"),
            price=Decimal("100"),
            fees=Decimal("10"),
        )

        gain, _ = process_transaction(
            trx=trx, holdings=holdings, exchange=exchange, reporting_currency="CAD"
        )

        # Gross = 50 * 100 * 1.35 = 6750; Outlays = 10 * 1.35 = 13.50; ACB = 50 * 130 = 6500
        # Gain = 6750 - 6500 - 13.50 = 236.50
        assert gain is not None
        assert isclose(gain["Gross Proceeds"], Decimal("6750"))
        assert isclose(gain["Outlays"], Decimal("13.50"))
        assert isclose(gain["Cost Base"], Decimal("6500"))
        assert isclose(gain["Capital Gain"], Decimal("236.50"))

        # Exact zero shares left (no repeating-decimal dust)
        assert holdings.get("AAPL").quantity == Decimal("0")
        # Net USD received = 5000 - 10 = 4990 USD at ACB 1.35
        usd = holdings.get("USD")
        assert usd.quantity == Decimal("4990")
        assert isclose(usd.acb, Decimal("1.35"))

    def test_buy_cad_with_usd_and_sell_usd_for_cad_both_record_fx_gain(self):
        """
        Direct USD -> CAD conversion can be written either as:
        - base=USD, quote=CAD, qty=-1000, price=1.35 (sell USD for CAD)
        - base=CAD, quote=USD, qty=+1350, price=1/1.35 (buy CAD with USD)
        Both must record the exact same FX capital gain.
        """
        exchange = MockExchange(default_usd_cad=Decimal("1.35"))

        # Form 1: Sell USD for CAD
        h1 = Holdings()
        h1.add(Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.25")))
        h1.add(Asset(date="2023-01-01", asset="CAD", quantity=Decimal("0"), acb=Decimal("1")))
        g1, _ = process_transaction(
            trx=Transaction(
                date="2023-03-01",
                description="Convert USD to CAD",
                base_currency="USD",
                quote_currency="CAD",
                quantity=Decimal("-1000"),
                price=Decimal("1.35"),
                fees=Decimal("0"),
            ),
            holdings=h1,
            exchange=exchange,
            reporting_currency="CAD",
        )
        assert g1["Asset"] == "USD"
        assert g1["Is FX"] is True
        assert isclose(g1["Gross Proceeds"], Decimal("1350"))
        assert isclose(g1["Cost Base"], Decimal("1250"))
        assert isclose(g1["Capital Gain"], Decimal("100"))
        assert h1.get("CAD").quantity == Decimal("1350")
        assert h1.get("USD").quantity == Decimal("0")

        # Form 2: Buy CAD with USD (like README / trx.csv)
        h2 = Holdings()
        h2.add(Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.25")))
        h2.add(Asset(date="2023-01-01", asset="CAD", quantity=Decimal("0"), acb=Decimal("1")))
        g2, _ = process_transaction(
            trx=Transaction(
                date="2023-03-01",
                description="Convert USD to CAD",
                base_currency="CAD",
                quote_currency="USD",
                quantity=Decimal("1000"),
                price=Decimal("0.73"),
                fees=Decimal("5"),
            ),
            holdings=h2,
            exchange=exchange,
            reporting_currency="CAD",
        )
        # Spent 1000 * 0.73 + 5 = 735 USD (ACB = 735 * 1.25 = 918.75), received 1000 CAD
        assert g2["Asset"] == "USD"
        assert g2["Is FX"] is True
        assert isclose(g2["Gross Proceeds"], Decimal("1000"))
        assert isclose(g2["Cost Base"], Decimal("918.75"))
        assert isclose(g2["Capital Gain"], Decimal("81.25"))
        assert h2.get("CAD").quantity == Decimal("1000")
        assert h2.get("USD").quantity == Decimal("265")

    def test_norberts_gambit_dlr_usd_to_cad(self):
        """
        Norbert's Gambit: Buy DLR in USD, sell DLR in CAD on the same day.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="USD", quantity=Decimal("1024"), acb=Decimal("1.30"))
        )
        holdings.add(Asset(date="2023-01-01", asset="CAD", quantity=Decimal("0"), acb=Decimal("1")))
        exchange = MockExchange(rates_by_date={("USD", "2023-10-19"): Decimal("1.37")})

        transactions = [
            Transaction(
                date="2023-10-19",
                description="DRI",
                base_currency="DLR",
                quote_currency="USD",
                quantity=Decimal("100"),
                price=Decimal("10.24"),
                fees=Decimal("0"),
            ),
            Transaction(
                date="2023-10-19",
                description="DRI",
                base_currency="DLR",
                quote_currency="CAD",
                quantity=Decimal("-100"),
                price=Decimal("14.014"),
                fees=Decimal("0"),
            ),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        # 1) Buying DLR with 1024 USD at FX 1.37 triggers FX gain: 1024 * (1.37 - 1.30) = 71.68
        #    DLR ACB = 1024 * 1.37 = 1402.88 (14.0288 per share)
        # 2) Selling 100 DLR at 14.014 CAD = 1401.40 proceeds -> DLR loss = 1401.40 - 1402.88 = -1.48
        assert len(gains) == 2
        assert gains[0]["Asset"] == "USD"
        assert gains[0]["Is FX"] is True
        assert isclose(gains[0]["Capital Gain"], Decimal("71.68"))

        assert gains[1]["Asset"] == "DLR"
        assert gains[1]["Is FX"] is False
        assert isclose(gains[1]["Capital Gain"], Decimal("-1.48"))

        assert holdings.get("DLR").quantity == Decimal("0")
        assert holdings.get("USD").quantity == Decimal("0")
        assert isclose(holdings.get("CAD").quantity, Decimal("1401.40"))


class TestVesting:
    def test_usd_vest_does_not_touch_existing_usd_pool(self):
        """
        Example 2: Vesting 10 AAPL @ 100 USD when FX = 1.40 while holding 10,000 USD @ 1.20.
        - AAPL ACB must be 100 * 1.40 = 140 CAD/share.
        - Existing USD pool must stay untouched at 10,000 @ 1.20 CAD/USD.
        - No capital gain on vesting.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="USD", quantity=Decimal("10000"), acb=Decimal("1.20"))
        )
        exchange = MockExchange(rates_by_date={("USD", "2023-03-01"): Decimal("1.40")})

        trx = Transaction(
            date="2023-03-01",
            description="RSU Vest",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("100"),
            fees=Decimal("0"),
        )

        gain, _ = process_transaction(
            trx=trx, holdings=holdings, exchange=exchange, reporting_currency="CAD"
        )

        assert gain is None
        aapl = holdings.get("AAPL")
        assert aapl.quantity == Decimal("10")
        assert isclose(aapl.acb, Decimal("140"))

        usd = holdings.get("USD")
        assert usd.quantity == Decimal("10000")
        assert isclose(usd.acb, Decimal("1.20"))

    def test_cad_vest_does_not_crash(self):
        """Vesting a CAD-denominated stock should set ACB directly without ValueError."""
        holdings = Holdings()
        exchange = MockExchange()

        trx = Transaction(
            date="2023-03-01",
            description="RSU Vest",
            base_currency="SHOP",
            quote_currency="CAD",
            quantity=Decimal("10"),
            price=Decimal("85"),
            fees=Decimal("0"),
        )

        gain, _ = process_transaction(
            trx=trx, holdings=holdings, exchange=exchange, reporting_currency="CAD"
        )

        assert gain is None
        shop = holdings.get("SHOP")
        assert shop.quantity == Decimal("10")
        assert isclose(shop.acb, Decimal("85"))


class TestSuperficialLoss:
    def test_full_superficial_loss_denied_and_added_to_new_acb(self):
        """
        Example 3: Sell 10 AAPL @ 100 CAD (ACB 150 -> -500 loss) on Dec 10,
        repurchase 10 AAPL @ 105 CAD on Dec 20 (within 30 days) and hold past Jan 9.
        - Denied loss = 500 CAD (reported Capital Gain = 0).
        - New AAPL ACB = (1050 + 500) / 10 = 155 CAD/share.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("10000"), acb=Decimal("1"))
        )
        holdings.add(
            Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("10"), acb=Decimal("150"))
        )
        exchange = MockExchange()

        transactions = [
            Transaction(
                date="2023-12-10",
                description="Sell AAPL at loss",
                base_currency="AAPL",
                quote_currency="CAD",
                quantity=Decimal("-10"),
                price=Decimal("100"),
                fees=Decimal("0"),
            ),
            Transaction(
                date="2023-12-20",
                description="Rebuy AAPL",
                base_currency="AAPL",
                quote_currency="CAD",
                quantity=Decimal("10"),
                price=Decimal("105"),
                fees=Decimal("0"),
            ),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        assert len(gains) == 1
        assert isclose(gains[0]["Superficial Loss"], Decimal("500"))
        assert isclose(gains[0]["Capital Gain"], Decimal("0"))

        aapl = holdings.get("AAPL")
        assert aapl.quantity == Decimal("10")
        assert isclose(aapl.acb, Decimal("155"))

    def test_partial_superficial_loss_from_vest_within_30_days(self):
        """
        Mirrors real-world ESPP/RSU pattern:
        - Aug 31: Vest 50 EXPE @ 100 CAD (ACB 100).
        - Nov 18: Sell 50 EXPE @ 90 CAD -> raw loss = -500 CAD.
        - Nov 30 (12 days later): Vest 40 EXPE @ 105 CAD (4,200 CAD), held past Dec 18.
        - Partial superficial loss = 500 * min(50, 40, 40) / 50 = 400 CAD denied.
        - Allowable capital loss on Nov 18 = -100 CAD.
        - ACB of the 40 shares = (4,200 + 400) / 40 = 115 CAD/share.
        """
        holdings = Holdings()
        exchange = MockExchange()

        transactions = [
            Transaction(
                date="2022-08-31",
                description="ESPP Vest",
                base_currency="EXPE",
                quote_currency="CAD",
                quantity=Decimal("50"),
                price=Decimal("100"),
                fees=Decimal("0"),
            ),
            Transaction(
                date="2022-11-18",
                description="Sell EXPE",
                base_currency="EXPE",
                quote_currency="CAD",
                quantity=Decimal("-50"),
                price=Decimal("90"),
                fees=Decimal("0"),
            ),
            Transaction(
                date="2022-11-30",
                description="ESPP Vest",
                base_currency="EXPE",
                quote_currency="CAD",
                quantity=Decimal("40"),
                price=Decimal("105"),
                fees=Decimal("0"),
            ),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        assert len(gains) == 1
        assert isclose(gains[0]["Superficial Loss"], Decimal("400"))
        assert isclose(gains[0]["Capital Gain"], Decimal("-100"))

        expe = holdings.get("EXPE")
        assert expe.quantity == Decimal("40")
        assert isclose(expe.acb, Decimal("115"))


class TestReportingAndExchangeEdgeCases:
    def test_yearly_gains_applies_200_fx_exemption(self):
        """ITA s. 39(1.1): Individual net FX gain/loss <= $200 is exempt; only excess is reportable."""
        gains = [
            {
                "Date": "2023-01-15",
                "Asset": "USD",
                "Is FX": True,
                "Gross Proceeds": Decimal("1300"),
                "Cost Base": Decimal("1200"),
                "Outlays": Decimal("0"),
                "Capital Gain": Decimal("100"),
            },
            {
                "Date": "2023-06-30",
                "Asset": "AAPL",
                "Is FX": False,
                "Gross Proceeds": Decimal("2100"),
                "Cost Base": Decimal("1300"),
                "Outlays": Decimal("0"),
                "Capital Gain": Decimal("800"),
            },
            {
                "Date": "2024-03-01",
                "Asset": "USD",
                "Is FX": True,
                "Gross Proceeds": Decimal("2500"),
                "Cost Base": Decimal("2000"),
                "Outlays": Decimal("0"),
                "Capital Gain": Decimal("500"),
            },
        ]

        yearly = calculate_yearly_gains(gains)
        assert len(yearly) == 2

        # 2023: FX gain = 100 (<= 200 -> 0 reportable), Security gain = 800 -> Total = 800
        y2023 = yearly[yearly["Year"] == 2023].iloc[0]
        assert isclose(y2023["Security Capital Gain"], Decimal("800"))
        assert isclose(y2023["FX Capital Gain"], Decimal("100"))
        assert isclose(y2023["Reportable FX Gain"], Decimal("0"))
        assert isclose(y2023["Capital Gain"], Decimal("800"))

        # 2024: FX gain = 500 (> 200 -> 300 reportable), Security gain = 0 -> Total = 300
        y2024 = yearly[yearly["Year"] == 2024].iloc[0]
        assert isclose(y2024["Security Capital Gain"], Decimal("0"))
        assert isclose(y2024["FX Capital Gain"], Decimal("500"))
        assert isclose(y2024["Reportable FX Gain"], Decimal("300"))
        assert isclose(y2024["Capital Gain"], Decimal("300"))

    def test_empty_transactions_returns_3_tuple(self):
        holdings, gains, processed = process_transactions([], holdings=Holdings())
        assert holdings.df.empty
        assert gains == []
        assert processed == []

    def test_exchange_falls_back_to_preceding_day_after_max_date(self):
        """ITA s. 261(1): Weekend/holiday after latest BoC rate uses closest preceding business day."""
        boc = object.__new__(BankofCanadaRates)
        boc.rates = pd.DataFrame(
            {"FXUSDCAD": [Decimal("1.35"), Decimal("1.36")]},
            index=pd.to_datetime(["2023-06-08", "2023-06-09"]),
        )
        # 2023-06-10 is a Saturday (after index max 2023-06-09)
        assert boc.get_rate("USD", "CAD", "2023-06-10") == Decimal("1.36")
        assert boc.is_currency("USD") is True
        assert boc.is_currency("AAPL") is False

    def test_apply_fx_exemption_public_helper(self):
        from custodium.reporting import apply_fx_exemption

        assert apply_fx_exemption(Decimal("150")) == Decimal("0")
        assert apply_fx_exemption(Decimal("-200")) == Decimal("0")
        assert apply_fx_exemption(Decimal("350")) == Decimal("150")
        assert apply_fx_exemption(Decimal("-350")) == Decimal("-150")
