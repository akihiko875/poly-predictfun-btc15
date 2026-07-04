import datetime as dt
from decimal import Decimal

import pytest

import bot


UP_TOKEN = "67040232809439843204679008075169667442705499198665788755328412343164115465398"
DOWN_TOKEN = "71033248164596944374218009647579733180861852131139798760434401320053850090702"


def sample_market(**overrides):
    market = {
        "id": 158383,
        "title": "BTC/USD Up or Down - April 3, 4:15-4:30AM ET",
        "categorySlug": "btc-usd-up-down-2026-04-03-04-15-15-minutes",
        "tradingStatus": "OPEN",
        "status": "REGISTERED",
        "marketVariant": "CRYPTO_UP_DOWN",
        "conditionId": "0xf3e0",
        "isNegRisk": False,
        "isYieldBearing": False,
        "feeRateBps": 200,
        "variantData": {
            "priceFeedProvider": "PYTH",
            "priceFeedSymbol": "BTC_USD",
            "startPrice": 67169.0,
            "endPrice": None,
            "type": "CRYPTO_UP_DOWN",
        },
        "outcomes": [
            {"name": "Up", "indexSet": 1, "onChainId": UP_TOKEN},
            {"name": "Down", "indexSet": 2, "onChainId": DOWN_TOKEN},
        ],
    }
    market.update(overrides)
    return market


def et_slug(start_utc: dt.datetime, minutes: int = 15, asset: str = "btc-usd") -> str:
    # Build a categorySlug whose ET wall-clock time matches the given UTC start.
    offset = bot.eastern_offset_hours(start_utc.replace(tzinfo=None))
    local = start_utc + dt.timedelta(hours=offset)
    return f"{asset}-up-down-{local:%Y-%m-%d}-{local:%H}-{local:%M}-{minutes}-minutes"


# --- orderbook parsing -------------------------------------------------------


def test_parse_predict_orderbook_from_api_payload():
    payload = {
        "success": True,
        "data": {
            "marketId": 158383,
            "updateTimestampMs": 1783143567757,
            "lastOrderSettled": {"id": "317576", "price": "0.04", "side": "Bid", "outcome": "No"},
            "asks": [[0.67, 769757.4], [0.04, 391793.6], [0.48, 183595.9]],
            "bids": [[0.03, 445470]],
        },
    }
    book = bot.parse_predict_orderbook(payload)
    assert book.market_id == "158383"
    assert book.update_timestamp_ms == 1783143567757
    assert [str(level.price) for level in book.asks] == ["0.04", "0.48", "0.67"]
    assert str(book.bids[0].price) == "0.03"
    assert str(book.last_price) == "0.04"


def test_derive_down_orderbook_inverts_prices():
    payload = {"data": {"marketId": 1, "asks": [[0.60, 10]], "bids": [[0.55, 5]]}}
    up_book = bot.parse_predict_orderbook(payload)
    down_book = bot.derive_down_orderbook(up_book)
    assert down_book.bids[0].price == Decimal("0.40")  # from up ask 0.60
    assert down_book.asks[0].price == Decimal("0.45")  # from up bid 0.55
    assert bot.best_ask(bot.target_book_for_outcome(up_book, "down")) == Decimal("0.45")
    assert bot.best_ask(bot.target_book_for_outcome(up_book, "up")) == Decimal("0.60")


# --- market window / selection ------------------------------------------------


def test_parse_predict_market_window_dated_slug():
    market = sample_market()
    start_ms, end_ms, source = bot.parse_predict_market_window(market)
    # April is EDT (UTC-4): 4:15 ET == 08:15 UTC.
    expected_start = int(dt.datetime(2026, 4, 3, 8, 15, tzinfo=dt.timezone.utc).timestamp() * 1000)
    assert source == "category_slug_et"
    assert start_ms == expected_start
    assert end_ms == expected_start + 15 * 60 * 1000


def test_parse_predict_market_window_epoch_slug():
    market = sample_market(categorySlug="btc-updown-15m-1782534600")
    start_ms, end_ms, source = bot.parse_predict_market_window(market)
    assert source == "category_slug_epoch"
    assert start_ms == 1782534600 * 1000
    assert end_ms == start_ms + 15 * 60 * 1000


def test_select_active_predict_market_prefers_live_window():
    now = dt.datetime(2026, 7, 4, 12, 7, tzinfo=dt.timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    live = sample_market(id=1, categorySlug=et_slug(now - dt.timedelta(minutes=7)))
    upcoming = sample_market(id=2, categorySlug=et_slug(now + dt.timedelta(minutes=8)))
    ended = sample_market(
        id=3,
        categorySlug=et_slug(now - dt.timedelta(minutes=30)),
        variantData={**sample_market()["variantData"], "endPrice": 67055.0},
    )
    closed = sample_market(id=4, categorySlug=et_slug(now - dt.timedelta(minutes=2)), tradingStatus="CLOSED")
    hourly = sample_market(id=5, categorySlug=et_slug(now - dt.timedelta(minutes=2), minutes=60))
    eth = sample_market(
        id=6,
        categorySlug=et_slug(now - dt.timedelta(minutes=2), asset="eth-usd"),
        variantData={**sample_market()["variantData"], "priceFeedSymbol": "ETH_USD"},
        title="ETH/USD Up or Down - July 4, 8:00-8:15AM ET",
    )

    selected = bot.select_active_predict_market(
        [ended, closed, hourly, eth, upcoming, live], asset="btc", minutes=15, now_ms=now_ms
    )
    assert selected["id"] == 1

    selected_future = bot.select_active_predict_market(
        [upcoming, ended], asset="btc", minutes=15, now_ms=now_ms
    )
    assert selected_future["id"] == 2


def test_predict_market_matches_asset_via_feed_symbol():
    assert bot.predict_market_matches_asset(sample_market(), "btc")
    binance = sample_market(variantData={"priceFeedSymbol": "BTCUSDT"}, categorySlug="", title="")
    assert bot.predict_market_matches_asset(binance, "btc")
    assert not bot.predict_market_matches_asset(sample_market(), "eth")


def test_predict_token_for_outcome():
    market = sample_market()
    assert bot.predict_token_for_outcome(market, "up") == UP_TOKEN
    assert bot.predict_token_for_outcome(market, "down") == DOWN_TOKEN
    assert bot.predict_token_for_outcome(market, "yes") == UP_TOKEN


# --- order amounts / payload ---------------------------------------------------


def test_predict_limit_order_amounts_buy_matches_sdk():
    maker, taker = bot.predict_limit_order_amounts("buy", Decimal("0.53"), Decimal("2"))
    assert maker == 1_060_000_000_000_000_000  # 0.53 * 2 shares in wei
    assert taker == 2_000_000_000_000_000_000


def test_predict_limit_order_amounts_sell_matches_sdk():
    maker, taker = bot.predict_limit_order_amounts("sell", Decimal("0.4"), Decimal("10"))
    assert maker == 10_000_000_000_000_000_000
    assert taker == 4_000_000_000_000_000_000


def test_predict_price_grid_rejects_more_than_3_significant_digits():
    with pytest.raises(ValueError):
        bot.predict_price_wei(Decimal("0.5325"))
    assert bot.predict_price_wei(Decimal("0.532")) == 532_000_000_000_000_000


def test_predict_quantity_limits():
    with pytest.raises(ValueError):
        bot.predict_quantity_wei(Decimal("0.005"))  # below 0.01 minimum
    with pytest.raises(ValueError):
        bot.predict_quantity_wei(Decimal("1.23456"))  # 6 significant digits
    assert bot.predict_quantity_wei(Decimal("1.2345")) == 1_234_500_000_000_000_000


def test_build_predict_order_field_types_and_salt_range():
    order = bot.build_predict_order(
        maker="0xMAKER",
        token_id=UP_TOKEN,
        price=Decimal("0.53"),
        shares=Decimal("1"),
        fee_rate_bps=200,
        salt=123,
        expiration=1_900_000_000,
    )
    assert order["salt"] == "123"
    assert order["maker"] == order["signer"] == "0xMAKER"
    assert order["taker"] == bot.ZERO_ADDRESS
    assert order["tokenId"] == UP_TOKEN
    assert order["makerAmount"] == "530000000000000000"
    assert order["takerAmount"] == "1000000000000000000"
    assert order["expiration"] == 1_900_000_000
    assert order["nonce"] == "0"
    assert order["feeRateBps"] == "200"
    assert order["side"] == 0
    assert order["signatureType"] == 0

    with pytest.raises(ValueError):
        bot.build_predict_order(
            maker="0xMAKER",
            token_id=UP_TOKEN,
            price=Decimal("0.53"),
            shares=Decimal("1"),
            salt=bot.PREDICT_MAX_SALT + 1,
        )


def test_new_predict_salt_within_sdk_range():
    for _ in range(100):
        salt = bot.new_predict_salt()
        assert 0 < salt < bot.PREDICT_MAX_SALT


def test_predict_eip712_domain_and_message():
    order = bot.build_predict_order(
        maker="0x1111111111111111111111111111111111111111",
        token_id=UP_TOKEN,
        price=Decimal("0.53"),
        shares=Decimal("1"),
        fee_rate_bps=200,
        salt=42,
        expiration=1_900_000_000,
    )
    typed = bot.predict_eip712_typed_data(
        order,
        chain_id=56,
        verifying_contract=bot.predict_exchange_address(56, is_neg_risk=False, is_yield_bearing=False),
    )
    assert typed["domain"] == {
        "name": "predict.fun CTF Exchange",
        "version": "1",
        "chainId": 56,
        "verifyingContract": "0x8BC070BEdAB741406F4B1Eb65A72bee27894B689",
    }
    message = typed["message"]
    assert message["salt"] == 42
    assert message["makerAmount"] == 530_000_000_000_000_000
    assert message["tokenId"] == int(UP_TOKEN)
    assert message["side"] == 0
    assert "signature" not in message
    assert [field["name"] for field in typed["types"]["Order"]] == [
        "salt",
        "maker",
        "signer",
        "taker",
        "tokenId",
        "makerAmount",
        "takerAmount",
        "expiration",
        "nonce",
        "feeRateBps",
        "side",
        "signatureType",
    ]


def test_predict_exchange_address_variants():
    assert bot.predict_exchange_address(56, is_neg_risk=True, is_yield_bearing=False) == "0x365fb81bd4A24D6303cd2F19c349dE6894D8d58A"
    assert bot.predict_exchange_address(56, is_neg_risk=False, is_yield_bearing=True) == "0x6bEb5a40C032AFc305961162d8204CDA16DECFa5"
    with pytest.raises(ValueError):
        bot.predict_exchange_address(1, is_neg_risk=False, is_yield_bearing=False)


def test_build_predict_create_order_payload_shape():
    order = bot.build_predict_order(
        maker="0xMAKER",
        token_id=UP_TOKEN,
        price=Decimal("0.53"),
        shares=Decimal("1"),
        salt=7,
        expiration=1_900_000_000,
    )
    payload = bot.build_predict_create_order_payload(order=order, price=Decimal("0.53"))
    assert payload["data"]["strategy"] == "LIMIT"
    assert payload["data"]["isFillOrKill"] is True
    assert payload["data"]["pricePerShare"] == "530000000000000000"
    assert payload["data"]["order"] is order

    no_fok = bot.build_predict_create_order_payload(order=order, price=Decimal("0.53"), is_fill_or_kill=False)
    assert "isFillOrKill" not in no_fok["data"]

    with pytest.raises(ValueError):
        bot.build_predict_create_order_payload(order=order, price=Decimal("0.53"), strategy="STOP")
    with pytest.raises(ValueError):
        bot.build_predict_create_order_payload(order=order, price=Decimal("0.53"), is_fill_or_kill=True, is_post_only=True)


def test_build_predict_cancel_payload():
    assert bot.build_predict_cancel_payload(["1", "2"]) == {"data": {"ids": ["1", "2"]}}
    with pytest.raises(ValueError):
        bot.build_predict_cancel_payload([])
    with pytest.raises(ValueError):
        bot.build_predict_cancel_payload([str(i) for i in range(101)])


# --- config / fee wiring --------------------------------------------------------


def test_load_config_predict_sections(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
dry_run: true
venue: predictfun
predict_api:
  base_url: "https://api-testnet.predict.fun"
  chain_id: 97
predictfun_account:
  signing_model: eoa
  signature_type: 0
  maker_address: "0xabc"
  fee_rate_bps: "AUTO_DISCOVER_FROM_PREDICTFUN"
market:
  name: test
  target_market_id: "AUTO_DISCOVER_FROM_PREDICTFUN"
  target_asset: btc
  target_minutes: 15
  target_outcome: down
risk:
  shares: "1"
fee:
  base_fee_pct: "0.02"
sample_quotes: {}
""",
        encoding="utf-8",
    )
    cfg = bot.load_config(cfg_file)
    assert cfg.predict_api.base_url == "https://api-testnet.predict.fun"
    assert cfg.predict_api.chain_id == 97
    assert cfg.predict_account.maker_address == "0xabc"
    assert cfg.predict_account.fee_rate_bps is None
    assert cfg.target_outcome == "down"
    assert cfg.target_minutes == 15
