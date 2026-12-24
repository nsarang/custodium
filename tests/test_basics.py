from decimal import Decimal

import pytest

from custodium.portfolio import Asset, Holdings, Transaction
from custodium.processing import process_transaction, process_transactions
from custodium.reporting import calculate_yearly_gains


class TestTransaction:
    def test_transaction_creation(self):
        """Test basic Transaction creation and properties."""
        trx = Transaction(
            date="2023-01-15",
            description="Buy AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("150.25"),
            fees=Decimal("9.95"),
        )

        assert trx.action == "BUY"
        assert trx.cost == Decimal("10") * Decimal("150.25") + Decimal("9.95")

    def test_transaction_flip(self):
        """Test the transaction flip method preserves economic amounts with fees."""
        sell_trx = Transaction(
            date="2023-01-15",
            description="Sell AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("-5"),
            price=Decimal("150.25"),
            fees=Decimal("9.95"),
            quote_to_reporting_rate=Decimal("1.25"),
        )

        flipped = sell_trx.flip()
        assert flipped.base_currency == "USD"
        assert flipped.quote_currency == "AAPL"
        # Net USD received after $9.95 fee: -(-5 * 150.25 + 9.95) = 741.30
        assert flipped.quantity == -sell_trx.cost
        assert flipped.price == Decimal("1") / Decimal("150.25")
        assert abs(flipped.cost - Decimal("5")) < Decimal("1e-20")

        buy_trx = Transaction(
            date="2023-01-15",
            description="Buy AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("150"),
            fees=Decimal("10"),
            quote_to_reporting_rate=Decimal("1.25"),
        )
        flipped_buy = buy_trx.flip()
        assert flipped_buy.quantity == Decimal("-1510")
        assert abs(flipped_buy.cost - Decimal("-10")) < Decimal("1e-20")

    def test_transaction_zero_guards(self):
        """Test zero quantity/price raises ValueError instead of ZeroDivisionError."""
        zero_qty = Transaction(
            date="2023-01-15",
            description="Zero qty",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("0"),
            price=Decimal("150"),
        )
        with pytest.raises(ValueError, match="quantity"):
            zero_qty.with_effective_price()

        zero_price = Transaction(
            date="2023-01-15",
            description="Zero price",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("0"),
            quote_to_reporting_rate=Decimal("1.25"),
        )
        with pytest.raises(ValueError, match="price"):
            zero_price.flip()

    def test_with_effective_price(self):
        """Test converting fees into effective price."""
        trx = Transaction(
            date="2023-01-15",
            description="Buy AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("150.25"),
            fees=Decimal("9.95"),
        )

        effective = trx.with_effective_price()
        assert effective.fees == Decimal("0")
        assert effective.price > Decimal("150.25")  # Price should increase to include fees
        assert effective.cost == trx.cost  # Total cost should remain the same


class TestAsset:
    def test_asset_creation(self):
        """Test basic Asset creation."""
        asset = Asset(
            date="2023-01-15", asset="AAPL", quantity=Decimal("10"), acb=Decimal("155.25")
        )

        assert asset.asset == "AAPL"
        assert asset.quantity == Decimal("10")
        assert asset.acb == Decimal("155.25")

    def test_asset_acquire_dispose_and_cost_base(self):
        """Test Asset domain methods for ACB updates, disposal validation, and cost base adjustments."""
        asset = Asset(date="2023-01-01", asset="AAPL")
        asset.acquire(Decimal("10"), Decimal("1000"), date="2023-01-15")
        assert asset.quantity == Decimal("10")
        assert asset.acb == Decimal("100")

        asset.acquire(Decimal("10"), Decimal("1400"), date="2023-02-01")
        assert asset.quantity == Decimal("20")
        assert asset.acb == Decimal("120")

        asset.add_cost_base(Decimal("200"))
        assert asset.acb == Decimal("130")

        asset.dispose(Decimal("20"), date="2023-03-01")
        assert asset.quantity == Decimal("0")

        with pytest.raises(ValueError, match="Insufficient"):
            asset.dispose(Decimal("1"), date="2023-03-02")

    def test_holdings_rejects_negative_quantity(self):
        """Holdings.add validates assets and rejects negative quantities."""
        holdings = Holdings()
        with pytest.raises(ValueError, match="negative"):
            holdings.add(Asset(date="2023-01-01", asset="AAPL", quantity=Decimal("-1")))


class TestHoldings:
    def test_holdings_add_get(self):
        """Test adding assets to holdings and retrieving them."""
        holdings = Holdings()

        asset1 = Asset(date="2023-01-15", asset="AAPL", quantity=Decimal("10"), acb=Decimal("150"))
        asset2 = Asset(date="2023-02-15", asset="MSFT", quantity=Decimal("5"), acb=Decimal("200"))

        holdings.add(asset1)
        holdings.add(asset2)

        # Test retrieval
        retrieved = holdings.get("AAPL")
        assert retrieved.asset == "AAPL"
        assert retrieved.quantity == Decimal("10")

        # Test historical retrieval
        holdings.add(
            Asset(date="2023-03-01", asset="AAPL", quantity=Decimal("15"), acb=Decimal("155"))
        )
        historical = holdings.get("AAPL", date="2023-02-01")
        assert historical.date == "2023-01-15"
        assert historical.quantity == Decimal("10")

    def test_holdings_current(self):
        """Test the current property returns the latest holdings."""
        holdings = Holdings()

        holdings.add(
            Asset(date="2023-01-15", asset="AAPL", quantity=Decimal("10"), acb=Decimal("150"))
        )
        holdings.add(
            Asset(date="2023-02-15", asset="AAPL", quantity=Decimal("15"), acb=Decimal("155"))
        )

        current = holdings.current
        assert len(current) == 1
        assert current.iloc[0]["asset"] == "AAPL"
        assert current.iloc[0]["quantity"] == Decimal("15")


class TestProcessing:
    @pytest.fixture
    def sample_holdings(self):
        """Create a sample holdings with initial USD and CAD."""
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="USD", quantity=Decimal("10000"), acb=Decimal("1"))
        )
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("10000"), acb=Decimal("1"))
        )
        return holdings

    @pytest.fixture
    def exchange(self):
        """Create a mock exchange rates provider."""

        class MockExchange:
            def get_rate(self, base, quote, date):
                if base == "USD" and quote == "CAD":
                    return Decimal("1.25")
                return Decimal("1")

        return MockExchange()

    def test_process_transaction(self, sample_holdings, exchange):
        """Test processing a single transaction."""
        trx = Transaction(
            date="2023-01-15",
            description="Buy AAPL",
            base_currency="AAPL",
            quote_currency="USD",
            quantity=Decimal("10"),
            price=Decimal("150"),
            fees=Decimal("0"),
        )

        gain, _ = process_transaction(
            trx=trx, holdings=sample_holdings, exchange=exchange, reporting_currency="CAD"
        )

        # Check holdings were updated
        apple_holding = sample_holdings.get("AAPL")
        assert apple_holding.quantity == Decimal("10")
        assert apple_holding.acb == Decimal("150") * Decimal("1.25")

        # Check USD was deducted
        usd_holding = sample_holdings.get("USD")
        assert usd_holding.quantity == Decimal("10000") - (Decimal("10") * Decimal("150"))

        # Spending USD with ACB 1.00 at FX 1.25 triggers an FX gain of 1500 * 0.25 = 375 CAD
        assert gain is not None
        assert gain["Asset"] == "USD"
        assert gain["Is FX"] is True
        assert gain["Capital Gain"] == Decimal("375")

    def test_process_transactions(self, exchange):
        """Test processing multiple transactions."""
        # Create holdings with initial balances
        holdings = Holdings()
        holdings.add(
            Asset(date="2023-01-01", asset="CAD", quantity=Decimal("10000"), acb=Decimal("1"))
        )

        transactions = [
            # Funding transaction to USD
            Transaction(
                date="2023-01-10",
                description="Deposit USD",
                base_currency="USD",
                quote_currency="CAD",
                quantity=Decimal("10000"),
                price=Decimal("0.8"),
                fees=Decimal("0"),
                quote_to_reporting_rate=Decimal("1"),
            ),
            # Buy AAPL with USD
            Transaction(
                date="2023-01-15",
                description="Buy AAPL",
                base_currency="AAPL",
                quote_currency="USD",
                quantity=Decimal("10"),
                price=Decimal("150"),
                fees=Decimal("0"),
            ),
            # Sell AAPL for USD
            Transaction(
                date="2023-02-15",
                description="Sell AAPL",
                base_currency="AAPL",
                quote_currency="USD",
                quantity=Decimal("-5"),
                price=Decimal("160"),
                fees=Decimal("0"),
            ),
            # Sell USD directly to CAD
            Transaction(
                date="2023-03-15",
                description="Sell USD to CAD",
                base_currency="CAD",
                quote_currency="USD",
                quantity=Decimal("1000"),
                price=Decimal("0.75"),
                fees=Decimal("0"),
            ),
        ]

        holdings, gains, _ = process_transactions(
            transactions=transactions,
            holdings=holdings,
            exchange=exchange,
            reporting_currency="CAD",
        )

        # Check final holdings
        aapl_holding = holdings.get("AAPL")
        assert aapl_holding.quantity == Decimal("5")

        # Three dispositions: USD spent on 2023-01-15, AAPL sold on 2023-02-15, USD sold on 2023-03-15
        assert len(gains) == 3

        aapl_gain = [g for g in gains if g["Date"] == "2023-02-15"]
        assert len(aapl_gain) == 1
        assert aapl_gain[0]["Asset"] == "AAPL"
        assert aapl_gain[0]["Capital Gain"] == Decimal("5") * Decimal("10") * Decimal("1.25")

        cad_gain = [g for g in gains if g["Date"] == "2023-03-15"]
        assert len(cad_gain) == 1
        assert cad_gain[0]["Asset"] == "USD"
        assert cad_gain[0]["Capital Gain"] > 0


class TestReporting:
    def test_calculate_yearly_gains(self):
        """Test calculating yearly gains summary."""
        gains = [
            {
                "Date": "2023-01-15",
                "Capital Gain": Decimal("100"),
                "Cost Base": Decimal("900"),
                "Gross Proceeds": Decimal("1000"),
            },
            {
                "Date": "2023-06-30",
                "Capital Gain": Decimal("200"),
                "Cost Base": Decimal("800"),
                "Gross Proceeds": Decimal("1000"),
            },
            {
                "Date": "2024-03-15",
                "Capital Gain": Decimal("150"),
                "Cost Base": Decimal("850"),
                "Gross Proceeds": Decimal("1000"),
            },
        ]

        yearly = calculate_yearly_gains(gains)

        assert len(yearly) == 2  # Two years: 2023 and 2024
        assert yearly.iloc[0]["Year"] == 2023
        assert yearly.iloc[0]["Capital Gain"] == Decimal("300")  # Sum of 2023 gains
        assert yearly.iloc[1]["Year"] == 2024
        assert yearly.iloc[1]["Capital Gain"] == Decimal("150")  # 2024 gain
