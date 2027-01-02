"""AlpacaBroker against alpaca-py's real classes, with the network replaced."""
from __future__ import annotations

import socket
from datetime import date, datetime, timezone
from functools import partial
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("alpaca")
from alpaca.common.exceptions import APIError  # noqa: E402
from alpaca.data.historical.stock import StockHistoricalDataClient  # noqa: E402
from alpaca.trading.enums import OrderSide, OrderStatus, PositionIntent  # noqa: E402

from trader_core.broker.alpaca_client import AlpacaBroker  # noqa: E402
from trader_core.broker.base import OptionContract  # noqa: E402

OCC = OptionContract("AAPL270226C00200000", "AAPL", "call", 200.0, date(2027, 2, 26))


@pytest.fixture
def broker():
    b = AlpacaBroker("k", "s", paper=True)
    assert "paper-api" in b._trading._base_url.value
    b.sent = []
    order = NS(id="1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="5.0")
    b._trading = NS(submit_order=lambda r: b.sent.append(r) or order, get_order_by_id=lambda i: order,
                    get_clock=lambda: NS(is_open=True))
    return b


def test_a_filled_order_is_seen_as_filled(broker):
    # Regression: str(OrderStatus.FILLED).lower() is "orderstatus.filled", so no fill was ever recorded.
    o = broker.get_order("1")
    assert (o.status, o.filled_qty, o.avg_fill_price) == ("filled", 1, 5.0)


def test_orders_say_open_and_close_and_carry_our_id(broker):
    broker.place_order(OCC, "buy", 1, "limit", 5.0, client_order_id="a")
    broker.place_order(OCC, "sell", 1, "market", client_order_id="b")
    buy, sell = broker.sent
    assert (buy.side, buy.position_intent, buy.client_order_id, buy.limit_price) == (OrderSide.BUY, PositionIntent.BUY_TO_OPEN, "a", 5.0)
    assert (sell.side, sell.position_intent, sell.client_order_id) == (OrderSide.SELL, PositionIntent.SELL_TO_CLOSE, "b")


def test_quotes_keep_both_sides_and_open_interest(broker):
    broker._option_data = NS(get_option_latest_quote=lambda r: {OCC.occ_symbol: NS(bid_price=4.0, ask_price=5.0)})
    broker._trading.get_option_contracts = lambda r: NS(option_contracts=[NS(symbol=OCC.occ_symbol, strike_price=200.0, open_interest="37")])
    c = broker.find_option_contract("AAPL", OCC.expiry, 200.0, "call")
    assert (c.bid, c.ask, c.open_interest) == (4.0, 5.0, 37) and round(c.spread_pct) == 22


def test_only_not_found_means_the_order_was_never_sent(broker):
    def fail(code):
        def f(_): raise APIError('{"code": 1, "message": "x"}', NS(response=NS(status_code=code), request=None))
        return f
    broker._trading.get_order_by_client_id = fail(404)
    assert broker.find_order_by_client_id("a") is None
    broker._trading.get_order_by_client_id = fail(500)
    with pytest.raises(APIError):
        broker.find_order_by_client_id("a")


def test_contracts_changed_by_a_split_are_ignored(broker):
    def c(root, size): return NS(symbol=f"{root}270226C00200000", root_symbol=root, size=size, strike_price=200.0,
                                 open_interest="500", expiration_date=OCC.expiry)
    broker._option_data = NS(get_option_latest_quote=lambda r: {})
    broker._trading.get_option_contracts = lambda r: NS(option_contracts=[c("AAPL1", "40"), c("AAPL", "100")])
    assert broker.find_option_contract("AAPL", OCC.expiry, 200.0, "call").occ_symbol == OCC.occ_symbol
    found = broker.list_option_contracts("AAPL", expiration_gte=OCC.expiry, expiration_lte=OCC.expiry, option_type="call")
    assert [x.occ_symbol for x in found] == [OCC.occ_symbol]


def test_outages_are_raised_not_read_as_nothing_to_buy(broker):
    def down(r): raise ConnectionError("api down")
    broker._trading.get_option_contracts, broker._option_data = down, NS(get_option_latest_quote=down)
    for ask in (lambda: broker.find_option_contract("AAPL", OCC.expiry, 200.0, "call"), lambda: broker.get_option_quote("X"),
                lambda: broker.list_option_contracts("AAPL", expiration_gte=OCC.expiry, expiration_lte=OCC.expiry, option_type="call")):
        with pytest.raises(ConnectionError):
            ask()


def test_recent_orders_finds_ours_by_name(broker):
    def o(cid): return NS(id="1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="5", symbol=OCC.occ_symbol, client_order_id=cid)
    asked = []
    broker._trading.get_orders = lambda r: asked.append(r) or [o("atb-buy-AAPL-2027-01-25"), o("someone-else"), o(None)]
    found = broker.recent_orders("atb-buy-", datetime(2027, 1, 20, tzinfo=timezone.utc))
    assert [(x.client_order_id, x.symbol) for x in found] == [("atb-buy-AAPL-2027-01-25", OCC.occ_symbol)]
    assert (asked[0].status.value, asked[0].limit, asked[0].after) == ("all", 500, datetime(2027, 1, 20, tzinfo=timezone.utc))
    assert asked[0].symbols is None
    assert len(broker.recent_orders("", datetime(2027, 1, 20, tzinfo=timezone.utc), "SPY")) == 3 and asked[1].symbols == ["SPY"]


def test_an_edited_order_points_to_its_replacement(broker):
    broker._trading.get_order_by_id = lambda i: NS(id=i, status=OrderStatus.REPLACED, filled_qty="0", filled_avg_price=None, replaced_by="2")
    assert broker.get_order("1").replaced_by == "2"


def test_account_clock_and_prices_are_read_from_the_right_fields(broker):
    account = NS(options_buying_power="900", buying_power="5000", options_trading_level=1, options_approved_level=3)
    broker._trading.get_account, broker._trading.get_clock = lambda: account, lambda: NS(is_open=False)
    assert (broker.buying_power_usd(), broker.options_level(), broker.market_is_open()) == (900.0, 1, False)
    account.options_buying_power = None
    assert broker.buying_power_usd() == 5000.0
    broker._stock_data = NS(get_stock_latest_trade=lambda r: {"SPY": NS(price=723.5, size=3)})
    assert broker.underlying_price("SPY") == 723.5
    broker._trading.get_all_positions = lambda: [NS(symbol="COP", qty="0.5", avg_entry_price="120", current_price=None)]
    assert [(p.occ_symbol, p.quantity) for p in broker.list_positions()] == [("COP", 0)]        # half a share must not crash it


def test_a_zero_price_means_nobody_is_quoting_and_unknown_interest_stays_unknown(broker):
    broker._option_data = NS(get_option_latest_quote=lambda r: {OCC.occ_symbol: NS(bid_price=0.0, ask_price=0.0)})
    broker._trading.get_option_contracts = lambda r: NS(option_contracts=[NS(symbol=OCC.occ_symbol, strike_price=200.0, open_interest=None)])
    c = broker.find_option_contract("AAPL", OCC.expiry, 200.0, "call")
    assert (c.bid, c.ask, c.open_interest) == (None, None, None)


def test_the_option_list_is_asked_for_near_the_price_and_in_full(broker):
    asked = []
    broker._trading.get_option_contracts = lambda r: asked.append(r) or NS(option_contracts=[])
    broker.list_option_contracts("AAPL", expiration_gte=OCC.expiry, expiration_lte=OCC.expiry, option_type="put", strike_gte=184.0, strike_lte=216.0, limit=1000)
    r = asked[0]
    assert (r.type.value, r.strike_price_gte, r.strike_price_lte, r.limit) == ("put", "184.0", "216.0", 1000)


def test_orders_last_one_day_and_keep_the_cents(broker):
    broker.place_order(OCC, "buy", 1, "limit", 5.07)
    broker.place_order(OCC, "sell", 1, "market")
    assert [o.time_in_force.value for o in broker.sent] == ["day", "day"] and broker.sent[0].limit_price == 5.07


def test_what_counts_as_a_standard_contract():
    from trader_core.broker.alpaca_client import _standard
    ok = lambda root, size, stock: _standard(NS(root_symbol=root, size=size), stock)  # noqa: E731
    assert ok("AAPL", "100", "AAPL") and ok("BRKB", "100", "BRK.B")
    assert not ok("AAPL1", "100", "AAPL") and not ok("AAPL", "40", "AAPL")


def test_a_server_that_never_answers_is_given_up_on(monkeypatch):
    """alpaca-py itself would wait forever. All three clients must stop, and an order must not look rejected."""
    import requests
    from trader_core.broker import alpaca_client
    assert 5 <= alpaca_client.TIMEOUT_S <= 60                                   # one pass has 15 minutes in all
    monkeypatch.setattr("trader_core.broker.alpaca_client.TIMEOUT_S", 0.1)
    with socket.create_server(("127.0.0.1", 0)) as server:                      # accepts calls, never replies
        url = f"http://127.0.0.1:{server.getsockname()[1]}"
        b = AlpacaBroker("k", "s", paper=True)
        b._trading._base_url = b._option_data._base_url = url
        for ask in (lambda: b.place_order(OCC, "buy", 1, "limit", 5.0), b.list_positions, lambda: b.get_option_quote("X")):
            with pytest.raises(requests.exceptions.ReadTimeout):
                ask()
        monkeypatch.setattr("alpaca.data.historical.stock.StockHistoricalDataClient",
                            partial(StockHistoricalDataClient, url_override=url))
        assert b.underlying_price("SPY") is None
        with pytest.raises(requests.exceptions.ReadTimeout):                    # no prices is an error here, not "no news"
            b.daily_bars("SPY", datetime(2026, 1, 1, tzinfo=timezone.utc))


# ---- shares, for the two tests on funds ----

def test_share_orders_are_plain_day_market_orders(broker):
    """position_intent is for options. On shares it must be left out."""
    o = broker.place_share_order("SPY", "buy", 14, "a")
    broker.place_share_order("SPY", "sell", 14, "b")
    buy, sell = broker.sent
    assert (buy.symbol, buy.qty, buy.side, buy.client_order_id) == ("SPY", 14, OrderSide.BUY, "a")
    assert (sell.symbol, sell.qty, sell.side, sell.client_order_id) == ("SPY", 14, OrderSide.SELL, "b")
    for r in broker.sent:
        assert (r.type.value, r.time_in_force.value) == ("market", "day") and "position_intent" not in r.to_request_fields()
    assert o.status == "filled" and o.filled_at is None


def test_an_order_for_the_closing_auction(broker):
    broker.place_share_order("TLT", "sell", 113, "c", at_close=True)
    asked = broker.sent[0].to_request_fields()
    assert {k: getattr(v, "value", v) for k, v in asked.items()} == {
        "symbol": "TLT", "qty": 113, "side": "sell", "type": "market", "time_in_force": "cls", "client_order_id": "c"}


def test_the_side_and_the_times_of_an_order_are_kept(broker):
    sent, filled = (datetime(2027, 1, 25, 16, 0, s, tzinfo=timezone.utc) for s in (1, 3))
    broker._trading.get_order_by_id = lambda i: NS(id=i, status=OrderStatus.FILLED, filled_qty="14", filled_avg_price="700.5",
                                                   side=OrderSide.SELL, submitted_at=sent, filled_at=filled)
    o = broker.get_order("1")
    assert (o.side, o.submitted_at, o.filled_at) == ("sell", sent, filled)


def test_daily_bars_are_official_split_adjusted_and_dated_in_new_york(broker):
    asked = []

    def bar(t, o, c): return {"t": t, "o": o, "h": 1, "l": 1, "c": c, "v": 1, "n": 1, "vw": 1}

    def answer(method, url, params, **k):                                       # the last step before the network
        asked.append((url, params))
        bars = {"SPY": [bar("2027-01-21T05:00:00Z", 690.0, 695.5), bar("2027-07-21T04:00:00Z", 700.0, 701.5)]}      # midnight in New York
        return NS(raise_for_status=lambda: None, text="x", json=lambda: {"bars": bars if len(asked) == 1 else {}, "next_page_token": None})
    broker._stock_data = StockHistoricalDataClient("k", "s")
    broker._stock_data._session.request = answer
    start = datetime(2025, 2, 24, tzinfo=timezone.utc)
    assert broker.daily_bars("SPY", start) == [(date(2027, 1, 21), 690.0, 695.5), (date(2027, 7, 21), 700.0, 701.5)]
    url, p = asked[0]
    assert url.endswith("/stocks/bars") and [str(p[k]) for k in ("symbols", "timeframe")] == ["SPY", "1Day"]
    assert (p["adjustment"], p["feed"], p["start"][:10]) == ("split", "sip", "2025-02-24")
    # A free account is refused anything from the last 15 minutes.
    age = datetime.now(timezone.utc) - datetime.fromisoformat(p["end"])
    assert 15 * 60 < age.total_seconds() < 20 * 60
    assert broker.daily_bars("SPY", start) == []
