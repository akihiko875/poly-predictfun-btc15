from decimal import Decimal

from predict_ws import PredictOrderbookFeed

D = Decimal


def _feed():
    return PredictOrderbookFeed(api_key="x")


# A verbatim predictTrades/{id} data frame captured live from wss://ws.predict.fun
# (prices/fills are 1e18 wei). Kept exact so the parser stays pinned to reality.
REAL_TRADE = {
    "makers": [
        {"fill": "10000000000000000000", "matchType": "SPLIT", "outcomeIndex": 2,
         "price": "890000000000000000", "side": "Bid"},
    ],
    "marketId": 826019,
    "taker": {"fill": "10000000000000000000", "outcomeIndex": 1,
              "price": "110000000000000000", "side": "Bid"},
    "tsMs": 1784522500440,
}


def test_on_trade_parses_real_payload():
    feed = _feed()
    feed._on_trade(REAL_TRADE)
    trades, cursor = feed.trades_since(826019, 0)
    assert cursor == 1
    assert len(trades) == 1
    t = trades[0]
    assert t.market_id == 826019
    assert t.outcome_index == 1          # taker bought Up
    assert t.side == "Bid"
    assert t.price == D("0.11")          # 110000.../1e18
    assert t.fill == D("10")             # 10e18/1e18
    assert t.ts_ms == 1784522500440
    assert t.recv_ts > 0


def test_trades_since_cursor_and_market_filter():
    feed = _feed()
    feed._on_trade(REAL_TRADE)                              # market 826019
    other = {**REAL_TRADE, "marketId": 999}
    feed._on_trade(other)                                   # market 999
    feed._on_trade(REAL_TRADE)                              # market 826019 again

    # Filtered by market; cursor advances past ALL buffered trades (any market).
    trades, cursor = feed.trades_since(826019, 0)
    assert [t.seq for t in trades] == [1, 3]
    assert cursor == 3
    # Nothing new beyond the cursor.
    trades2, cursor2 = feed.trades_since(826019, cursor)
    assert trades2 == []
    assert cursor2 == 3


def test_on_trade_ignores_malformed():
    feed = _feed()
    feed._on_trade({"marketId": 1})           # no taker
    feed._on_trade({"taker": {}, "marketId": 1})  # taker missing fields
    trades, cursor = feed.trades_since(1, 0)
    assert trades == []
    assert cursor == 0
