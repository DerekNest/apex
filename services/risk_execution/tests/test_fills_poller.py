from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from risk_execution.fills_poller import poll_once
from risk_execution.models import FillRow, OrderRow, PositionRow
from risk_execution.risk_gate import RiskGate


class _FakeAlpaca:
    def __init__(self, responses: dict[str, dict | None]):
        self._responses = responses
        self.calls: list[str] = []

    async def get_order(self, order_id: str) -> dict | None:
        self.calls.append(order_id)
        return self._responses.get(order_id)


async def _insert_position(session_factory, position_id, strategy_id="statarb", legs=None):
    legs = legs or [
        {"instrument": {"symbol": "GS", "asset_class": "equity", "venue": "alpaca"}, "quantity": "100", "entry_price": "0", "current_price": None},
        {"instrument": {"symbol": "C", "asset_class": "equity", "venue": "alpaca"}, "quantity": "-90", "entry_price": "0", "current_price": None},
    ]
    async with session_factory() as session:
        session.add(
            PositionRow(
                position_id=position_id,
                strategy_id=strategy_id,
                linked_signal_ids=[],
                legs=legs,
                status="open",
                opened_at=datetime.now(timezone.utc),
                sizing_method="kelly_fraction_vol_scaled",
                risk_checks_passed=[],
            )
        )
        await session.commit()


async def _insert_order(session_factory, order_id, position_id, symbol, intent):
    async with session_factory() as session:
        session.add(OrderRow(order_id=order_id, position_id=position_id, symbol=symbol, intent=intent))
        await session.commit()


async def test_poll_once_updates_entry_price_on_open_fill(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")

    alpaca = _FakeAlpaca({"order-GS": {"status": "filled", "side": "buy", "filled_qty": "100", "filled_avg_price": "451.23"}})
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)

    async with session_factory() as session:
        position_row = await session.get(PositionRow, position_id)
        gs_leg = next(leg for leg in position_row.legs if leg["instrument"]["symbol"] == "GS")
        assert gs_leg["entry_price"] == "451.23"

        fill = (await session.execute(select(FillRow).where(FillRow.broker_order_id == "order-GS"))).scalar_one()
        assert fill.price == Decimal("451.23")
        assert fill.quantity == Decimal("100")  # buy -> positive

        order_row = await session.get(OrderRow, "order-GS")
        assert order_row.resolved_at is not None


async def test_poll_once_is_idempotent_on_repeated_polls(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")

    alpaca = _FakeAlpaca({"order-GS": {"status": "filled", "side": "buy", "filled_qty": "100", "filled_avg_price": "451.23"}})
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)
    await poll_once(alpaca, session_factory, risk_gate)  # order is now resolved -> not "pending" anymore

    assert alpaca.calls == ["order-GS"]  # second poll never re-requested it
    async with session_factory() as session:
        fills = (await session.execute(select(FillRow).where(FillRow.broker_order_id == "order-GS"))).scalars().all()
        assert len(fills) == 1


async def test_poll_once_marks_dead_status_resolved_without_a_fill(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")

    alpaca = _FakeAlpaca({"order-GS": {"status": "canceled"}})
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)

    async with session_factory() as session:
        order_row = await session.get(OrderRow, "order-GS")
        assert order_row.resolved_at is not None
        fills = (await session.execute(select(FillRow).where(FillRow.broker_order_id == "order-GS"))).scalars().all()
        assert fills == []


async def test_poll_once_leaves_non_terminal_orders_pending(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")

    alpaca = _FakeAlpaca({"order-GS": {"status": "partially_filled", "side": "buy", "filled_qty": "50", "filled_avg_price": "451.23"}})
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)

    async with session_factory() as session:
        order_row = await session.get(OrderRow, "order-GS")
        assert order_row.resolved_at is None


async def test_poll_once_realizes_pnl_and_closes_position_once_all_legs_fill(session_factory):
    position_id = uuid4()
    legs = [
        {"instrument": {"symbol": "GS", "asset_class": "equity", "venue": "alpaca"}, "quantity": "100", "entry_price": "450.00", "current_price": None},
        {"instrument": {"symbol": "C", "asset_class": "equity", "venue": "alpaca"}, "quantity": "-90", "entry_price": "60.00", "current_price": None},
    ]
    await _insert_position(session_factory, position_id, legs=legs)
    await _insert_order(session_factory, "close-GS", position_id, "GS", "close")
    await _insert_order(session_factory, "close-C", position_id, "C", "close")

    # GS was long 100 @ 450, exits (sells) @ 455 -> +500 pnl
    # C was short 90 @ 60, exits (buys) @ 58 -> (-90) * (58 - 60) = +180 pnl
    alpaca = _FakeAlpaca(
        {
            "close-GS": {"status": "filled", "side": "sell", "filled_qty": "100", "filled_avg_price": "455.00"},
            "close-C": {"status": "filled", "side": "buy", "filled_qty": "90", "filled_avg_price": "58.00"},
        }
    )
    risk_gate = RiskGate(equity=100_000.0)
    risk_gate.record_position_opened(["GS", "C"], 45_000.0)  # mirrors what _handle_signal did at open time
    assert risk_gate.current_exposure == 45_000.0

    realized_trades = []

    async def on_realized_trade(strategy_id, pair_name, pnl, notional):
        realized_trades.append((strategy_id, pair_name, pnl, notional))

    await poll_once(alpaca, session_factory, risk_gate, on_realized_trade=on_realized_trade)

    async with session_factory() as session:
        position_row = await session.get(PositionRow, position_id)
        assert position_row.status == "closed"
        assert position_row.closed_at is not None
        assert position_row.realized_pnl == Decimal("680.00")  # 500 + 180

    assert risk_gate.current_exposure == 0.0  # notional released on close
    # closed_notional = |100|*450 (GS) + |-90|*60 (C) = 45000 + 5400
    assert realized_trades == [("statarb", "GS/C", 680.0, 50400.0)]

    await poll_once(alpaca, session_factory, risk_gate, on_realized_trade=on_realized_trade)
    assert risk_gate.equity == 100_680.0  # counted once


async def test_poll_once_does_not_close_position_until_every_leg_has_filled(session_factory):
    position_id = uuid4()
    legs = [
        {"instrument": {"symbol": "GS", "asset_class": "equity", "venue": "alpaca"}, "quantity": "100", "entry_price": "450.00", "current_price": None},
        {"instrument": {"symbol": "C", "asset_class": "equity", "venue": "alpaca"}, "quantity": "-90", "entry_price": "60.00", "current_price": None},
    ]
    await _insert_position(session_factory, position_id, legs=legs)
    await _insert_order(session_factory, "close-GS", position_id, "GS", "close")
    await _insert_order(session_factory, "close-C", position_id, "C", "close")

    # only GS's close order has filled so far; C's is still working
    alpaca = _FakeAlpaca(
        {
            "close-GS": {"status": "filled", "side": "sell", "filled_qty": "100", "filled_avg_price": "455.00"},
            "close-C": {"status": "accepted"},
        }
    )
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)

    async with session_factory() as session:
        position_row = await session.get(PositionRow, position_id)
        assert position_row.status == "open"  # still open — waiting on C's leg
        fill = (await session.execute(select(FillRow).where(FillRow.broker_order_id == "close-GS"))).scalar_one()
        assert fill.price == Decimal("455.00")  # GS's own fill was still recorded


async def test_poll_once_continues_past_one_orders_failure(session_factory):
    position_id_a = uuid4()
    position_id_b = uuid4()
    await _insert_position(session_factory, position_id_a)
    await _insert_position(session_factory, position_id_b)
    await _insert_order(session_factory, "order-bad", position_id_a, "GS", "open")
    await _insert_order(session_factory, "order-good", position_id_b, "GS", "open")

    # malformed response for the first order (missing filled_avg_price) -> should not stop the second
    alpaca = _FakeAlpaca(
        {
            "order-bad": {"status": "filled", "side": "buy", "filled_qty": "10"},
            "order-good": {"status": "filled", "side": "buy", "filled_qty": "10", "filled_avg_price": "10.00"},
        }
    )
    risk_gate = RiskGate(equity=100_000.0)

    await poll_once(alpaca, session_factory, risk_gate)

    async with session_factory() as session:
        bad_order = await session.get(OrderRow, "order-bad")
        assert bad_order.resolved_at is None  # left pending for retry

        good_order = await session.get(OrderRow, "order-good")
        assert good_order.resolved_at is not None


async def test_entry_that_never_fills_is_voided(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")
    await _insert_order(session_factory, "order-C", position_id, "C", "open")
    risk_gate = RiskGate(equity=100_000.0)
    risk_gate.record_position_opened(["GS", "C"], 1_900.0, position_id=str(position_id))

    voided, realized = [], []

    async def on_voided(*args):
        voided.append(args)

    async def on_realized(*args):
        realized.append(args)

    alpaca = _FakeAlpaca({"order-GS": {"status": "rejected"}, "order-C": {"status": "accepted"}})
    await poll_once(alpaca, session_factory, risk_gate, on_realized, on_voided)
    assert voided == []  # C might still fill

    alpaca = _FakeAlpaca({"order-C": {"status": "expired", "filled_qty": "0"}})
    await poll_once(alpaca, session_factory, risk_gate, on_realized, on_voided)

    assert voided == [("statarb", "GS/C")]
    assert realized == []  # not a trade, so not part of the pair's history
    assert risk_gate.current_exposure == 0.0
    async with session_factory() as session:
        assert (await session.get(PositionRow, position_id)).status == "closed"


async def test_partially_filled_then_canceled_entry_is_not_voided(session_factory):
    position_id = uuid4()
    await _insert_position(session_factory, position_id)
    await _insert_order(session_factory, "order-GS", position_id, "GS", "open")
    alpaca = _FakeAlpaca({"order-GS": {"status": "canceled", "side": "buy", "filled_qty": "40", "filled_avg_price": "450.00"}})

    await poll_once(alpaca, session_factory, RiskGate(equity=100_000.0))

    async with session_factory() as session:
        assert (await session.get(PositionRow, position_id)).status == "open"
        fill = (await session.execute(select(FillRow).where(FillRow.broker_order_id == "order-GS"))).scalar_one()
        assert fill.quantity == Decimal("40")
