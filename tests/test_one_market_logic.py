from decimal import Decimal

import bot


def test_predictfun_fee_formula():
    fee = bot.predictfun_taker_fee(Decimal("0.20"), Decimal("100"), {"base_fee_pct": "0.02", "discount_multiplier": "1"})
    assert fee == Decimal("0.4000")


def test_reference_uses_conservative_min():
    ref = bot.conservative_poly_reference_bid(Decimal("0.56"), Decimal("0.43"))
    assert ref == Decimal("0.56")


def test_fee_adjusted_limit_blocks_expensive_ask(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
dry_run: true
venue: predictfun
market:
  name: test
  target_url: ""
  target_market_id: "target"
  target_outcome: up
  polymarket_url: ""
  polymarket_slug: ""
  polymarket_yes_token_id: "yes"
  polymarket_no_token_id: "no"
risk:
  shares: "1"
  min_expected_edge: "0.005"
  edge_cents: "0.01"
  tick_size: "0.01"
  max_notional_per_order: "5.00"
  quote_ttl_ms: 1000
fee:
  base_fee_pct: "0.02"
  discount_multiplier: "1"
sample_quotes:
  poly_direct_target_bid: "0.56"
  poly_opposite_outcome_ask: "0.43"
  target_ask: "0.56"
""",
        encoding="utf-8",
    )
    result = bot.evaluate_once(bot.load_config(cfg_file))
    assert result["event_type"] == "signal_check"
    assert result["blocked_reason"] == "target_ask_above_fee_adjusted_limit"


def test_fee_adjusted_limit_allows_cheap_ask(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
dry_run: true
venue: predictfun
market:
  name: test
  target_url: ""
  target_market_id: "target"
  target_outcome: up
  polymarket_url: ""
  polymarket_slug: ""
  polymarket_yes_token_id: "yes"
  polymarket_no_token_id: "no"
risk:
  shares: "1"
  min_expected_edge: "0.005"
  edge_cents: "0.01"
  tick_size: "0.01"
  max_notional_per_order: "5.00"
  quote_ttl_ms: 1000
fee:
  base_fee_pct: "0.02"
  discount_multiplier: "1"
sample_quotes:
  poly_direct_target_bid: "0.56"
  poly_opposite_outcome_ask: "0.43"
  target_ask: "0.53"
""",
        encoding="utf-8",
    )
    result = bot.evaluate_once(bot.load_config(cfg_file))
    assert result["event_type"] == "intended_order"
    assert Decimal(result["price"]) >= Decimal("0.53")
