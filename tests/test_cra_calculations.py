from decimal import Decimal

import pandas as pd
import pytest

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

    def test_superficial_loss_not_assigned_to_old_shares_sold_before_rebuy(self):
        """
        Audit Bug 1: Hold 200 @ $100 (acquired >30d ago).
        - Dec 10: Sell 100 @ $90 (loss $1,000, superficial due to Jan 3 rebuy).
        - Dec 17: Sell remaining 100 old shares @ $110 -> must realize +$1,000 gain.
        - Jan 3: Repurchase 100 @ $90 -> denied $1,000 added here -> ACB = $100.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("20000"), acb=Decimal("1"))
        )
        holdings.add(
            Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("200"), acb=Decimal("100"))
        )
        exchange = MockExchange()

        transactions = [
            Transaction("2023-12-10", "Sell 100", "AAPL", "CAD", Decimal("-100"), Decimal("90")),
            Transaction("2023-12-17", "Sell 100", "AAPL", "CAD", Decimal("-100"), Decimal("110")),
            Transaction("2024-01-03", "Rebuy 100", "AAPL", "CAD", Decimal("100"), Decimal("90")),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        assert len(gains) == 2
        assert isclose(gains[0]["Superficial Loss"], Decimal("1000"))
        assert isclose(gains[0]["Capital Gain"], Decimal("0"))
        # Second sale of old shares must keep original $100 ACB and realize +$1,000 gain
        assert isclose(gains[1]["Capital Gain"], Decimal("1000"))
        # Replacement shares on Jan 3 receive the $1,000 denied loss -> $100/share ACB
        aapl = holdings.get("AAPL")
        assert aapl.quantity == Decimal("100")
        assert isclose(aapl.acb, Decimal("100"))

    def test_multi_fill_loss_sale_matches_single_sell_superficial_loss(self):
        """
        Audit Bug 2: Splitting a 100-share loss sale into two 50-share fills must produce
        the same total denied loss ($500), recognized loss (-$500), and replacement ACB ($100)
        as a single 100-share sale when 50 shares are repurchased within 30 days.
        """
        exchange = MockExchange()

        def run(sell_trxs):
            h = Holdings()
            h.add(
                Asset(date="2023-01-01", asset="CAD", quantity=Decimal("10000"), acb=Decimal("1"))
            )
            h.add(
                Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("100"), acb=Decimal("100"))
            )
            trxs = sell_trxs + [
                Transaction("2023-12-20", "Rebuy 50", "AAPL", "CAD", Decimal("50"), Decimal("90"))
            ]
            return process_transactions(
                trxs, holdings=h, exchange=exchange, reporting_currency="CAD"
            )

        h_single, g_single, _ = run(
            [Transaction("2023-12-10", "Sell 100", "AAPL", "CAD", Decimal("-100"), Decimal("90"))]
        )
        h_split, g_split, _ = run(
            [
                Transaction("2023-12-10", "Fill 1", "AAPL", "CAD", Decimal("-50"), Decimal("90")),
                Transaction("2023-12-10", "Fill 2", "AAPL", "CAD", Decimal("-50"), Decimal("90")),
            ]
        )

        assert isclose(sum(g["Superficial Loss"] for g in g_split), Decimal("500"))
        assert isclose(sum(g["Capital Gain"] for g in g_split), Decimal("-500"))
        assert isclose(h_split.get("AAPL").acb, Decimal("100"))
        assert isclose(
            sum(g["Capital Gain"] for g in g_split), sum(g["Capital Gain"] for g in g_single)
        )
        assert isclose(h_split.get("AAPL").acb, h_single.get("AAPL").acb)

    def test_buy_sell_all_at_loss_then_rebuy_applies_denied_loss_to_post_sale_rebuy(self):
        """
        Buy 50 @ $100 on Dec 1, sell all 50 @ $90 on Dec 10 (quantity becomes 0),
        rebuy 50 @ $90 on Dec 20. Denied $500 loss must attach to Dec 20 rebuy (ACB = $100),
        not be dropped onto the already-past Dec 1 acquisition.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("20000"), acb=Decimal("1"))
        )
        exchange = MockExchange()

        transactions = [
            Transaction("2023-12-01", "Buy 50", "AAPL", "CAD", Decimal("50"), Decimal("100")),
            Transaction("2023-12-10", "Sell all 50", "AAPL", "CAD", Decimal("-50"), Decimal("90")),
            Transaction("2023-12-20", "Rebuy 50", "AAPL", "CAD", Decimal("50"), Decimal("90")),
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
        assert isclose(holdings.get("AAPL").acb, Decimal("100"))

    @pytest.mark.parametrize(
        "fills",
        [
            [Decimal("-100")],
            [Decimal("-50"), Decimal("-50")],
            [Decimal("-25"), Decimal("-75")],
            [Decimal("-75"), Decimal("-25")],
        ],
    )
    def test_pre_sale_acquisition_superficial_loss_invariant_to_fill_splitting(self, fills):
        """
        Audit v1.1.0 Bug 1:
        - Hold 100 @ $100 (prior year).
        - Dec 10: Buy 50 @ $100 (now 150 @ $100).
        - Dec 17: Sell 100 @ $90 split into arbitrary fills (100, 50+50, 25+75, 75+25).
        All splits must recognize -$500 loss, deny $500 superficial loss, and leave 50 @ $110 ACB.
        """
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("20000"), acb=Decimal("1"))
        )
        holdings.add(
            Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("100"), acb=Decimal("100"))
        )
        exchange = MockExchange()

        transactions = [
            Transaction("2023-12-10", "Buy 50", "AAPL", "CAD", Decimal("50"), Decimal("100")),
            *[
                Transaction("2023-12-17", f"Fill {i}", "AAPL", "CAD", qty, Decimal("90"))
                for i, qty in enumerate(fills, start=1)
            ],
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        assert isclose(sum(g["Superficial Loss"] for g in gains), Decimal("500"))
        assert isclose(sum(g["Capital Gain"] for g in gains), Decimal("-500"))
        aapl = holdings.get("AAPL")
        assert aapl.quantity == Decimal("50")
        assert isclose(aapl.acb, Decimal("110"))


class TestAuditRegressions:
    def test_sell_cad_for_usd_uses_actual_cad_spent(self):
        """
        Audit Bug 3: Converting 14,000 CAD -> 10,000 USD (actual rate 1.40, BoC spot 1.35)
        must give USD a cost base of 14,000 CAD (1.40/USD) regardless of transaction direction.
        """
        exchange = MockExchange(default_usd_cad=Decimal("1.35"))
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("14000"), acb=Decimal("1"))
        )

        trx = Transaction(
            date="2023-02-01",
            description="Sell CAD for USD",
            base_currency="CAD",
            quote_currency="USD",
            quantity=Decimal("-14000"),
            price=Decimal("10000") / Decimal("14000"),
            fees=Decimal("0"),
        )
        gain, _ = process_transaction(
            trx, holdings=holdings, exchange=exchange, reporting_currency="CAD"
        )
        assert gain is None
        usd = holdings.get("USD")
        assert isclose(usd.quantity, Decimal("10000"))
        assert isclose(usd.acb, Decimal("1.40"))

    def test_case_insensitive_vest_description(self):
        """Audit Section 4: 'RSU vest' and 'RSU VEST' must behave identically to 'RSU Vest'."""
        exchange = MockExchange(default_usd_cad=Decimal("1.40"))
        for desc in ("RSU Vest", "RSU VEST", "RSU vest"):
            h = Holdings()
            h.add(
                Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.20"))
            )
            gain, _ = process_transaction(
                Transaction("2023-03-01", desc, "AAPL", "USD", Decimal("10"), Decimal("100")),
                holdings=h,
                exchange=exchange,
                reporting_currency="CAD",
            )
            assert gain is None
            assert h.get("USD").quantity == Decimal("1000")
            assert isclose(h.get("AAPL").acb, Decimal("140"))

    def test_dispose_snaps_tiny_nonzero_residual_to_zero(self):
        """Audit Section 5: isclose(x, 0) with abs_tol=0 failed to clear nonzero dust."""
        asset = Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("10"), acb=Decimal("100"))
        asset.dispose(Decimal("10") - Decimal("1e-18"), date="2023-02-01")
        assert asset.quantity == Decimal("0")

    def test_exchange_does_not_backfill_future_rates(self):
        """Audit Section 5: Querying a date before a currency's first observation must raise."""
        boc = object.__new__(BankofCanadaRates)
        boc.rates = pd.DataFrame(
            {
                "FXUSDCAD": [Decimal("1.35"), Decimal("1.36")],
                "FXPLNCAD": [float("nan"), Decimal("0.35")],
            },
            index=pd.to_datetime(["2023-01-03", "2026-05-01"]),
        )
        with pytest.raises(ValueError, match="No exchange rate"):
            boc.get_rate("PLN", "CAD", "2023-01-03")
        assert boc.get_rate("PLN", "CAD", "2026-05-01") == Decimal("0.35")

    def test_yearly_gains_includes_dec_31_timestamps(self):
        """Audit Section 5: Dec 31 transactions with non-midnight timestamps must not be dropped."""
        gains = [
            {
                "Date": "2023-12-31 15:30:00",
                "Asset": "AAPL",
                "Is FX": False,
                "Gross Proceeds": Decimal("1000"),
                "Cost Base": Decimal("800"),
                "Outlays": Decimal("0"),
                "Capital Gain": Decimal("200"),
            }
        ]
        yearly = calculate_yearly_gains(gains)
        assert len(yearly) == 1
        assert yearly.iloc[0]["Year"] == 2023
        assert isclose(yearly.iloc[0]["Capital Gain"], Decimal("200"))

    def test_load_transactions_handles_na_ticker_blank_rows_and_rate_column(self, tmp_path):
        """Audit Section 5: Ticker 'NA', trailing blank rows, and quote_to_reporting_rate column."""
        from custodium.processing import load_transactions

        csv_file = tmp_path / "trxs.csv"
        csv_file.write_text(
            "Date,Description,Base Currency,Quote Currency,Quantity,Price,Fees,Quote To Reporting Rate,Note\n"
            "2023-01-15,Buy National Bank,NA,CAD,10,100.50,0,1,\n"
            ",,,,,,,,\n"
            ",,,,,,,,\n"
        )
        trxs, _ = load_transactions(csv_file)
        assert len(trxs) == 1
        assert trxs[0].base_currency == "NA"
        assert trxs[0].quote_to_reporting_rate == Decimal("1")

    def test_invalid_reporting_currency_rate_raises(self):
        """Audit Section 5: A user-supplied rate != 1 when quote_currency == reporting_currency must raise."""
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("5000"), acb=Decimal("1"))
        )
        exchange = MockExchange()
        trx = Transaction(
            date="2023-01-15",
            description="Buy SHOP",
            base_currency="SHOP",
            quote_currency="CAD",
            quantity=Decimal("10"),
            price=Decimal("100"),
            quote_to_reporting_rate=Decimal("1.5"),
        )
        with pytest.raises(ValueError, match="must be 1"):
            process_transaction(trx, holdings=holdings, exchange=exchange, reporting_currency="CAD")

    @pytest.mark.parametrize("desc", ["Investment purchase", "Buy Harvest ETF"])
    def test_vest_detection_does_not_match_investment_or_harvest(self, desc):
        """Audit v1.1.0 Bug 2: Substring 'vest' in 'Investment' or 'Harvest' must NOT trigger vesting."""
        exchange = MockExchange(default_usd_cad=Decimal("1.40"))
        h = Holdings()
        h.add(Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.15")))

        gain, _ = process_transaction(
            Transaction("2023-03-01", desc, "AAPL", "USD", Decimal("10"), Decimal("100")),
            holdings=h,
            exchange=exchange,
            reporting_currency="CAD",
        )
        # Must deduct 1,000 USD and record $250 FX gain (1000 * (1.40 - 1.15))
        assert h.get("USD").quantity == Decimal("0")
        assert gain is not None
        assert isclose(gain["Capital Gain"], Decimal("250"))

    def test_explicit_transaction_type_vest_overrides_description(self):
        """Explicit transaction_type='VEST' works even without 'Vest' in description."""
        exchange = MockExchange(default_usd_cad=Decimal("1.40"))
        h = Holdings()
        h.add(Asset(date="2023-01-01", asset="USD", quantity=Decimal("1000"), acb=Decimal("1.15")))

        gain, _ = process_transaction(
            Transaction(
                "2023-03-01",
                "Q1 equity grant",
                "AAPL",
                "USD",
                Decimal("10"),
                Decimal("100"),
                transaction_type="VEST",
            ),
            holdings=h,
            exchange=exchange,
            reporting_currency="CAD",
        )
        assert gain is None
        assert h.get("USD").quantity == Decimal("1000")
        assert isclose(h.get("AAPL").acb, Decimal("140"))

    def test_load_transactions_raises_on_missing_price_or_quantity(self, tmp_path):
        """Audit v1.1.0 Bug 3: Empty price or quantity in CSV must raise ValueError, not default to 0."""
        from custodium.processing import load_transactions

        missing_price = tmp_path / "missing_price.csv"
        missing_price.write_text(
            "Date,Description,Base Currency,Quote Currency,Quantity,Price,Fees,Note\n"
            "2023-01-15,Sell AAPL,AAPL,CAD,-100,,0,\n"
        )
        with pytest.raises(ValueError, match="price"):
            load_transactions(missing_price)

        missing_qty = tmp_path / "missing_qty.csv"
        missing_qty.write_text(
            "Date,Description,Base Currency,Quote Currency,Quantity,Price,Fees,Note\n"
            "2023-01-15,Sell AAPL,AAPL,CAD,,100,0,\n"
        )
        with pytest.raises(ValueError, match="quantity"):
            load_transactions(missing_qty)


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
