"""Predict Account (smart-wallet) signing bridge for predict.fun.

predict.fun custody is a ZeroDev Kernel smart wallet ("Predict Account"): the
USDT collateral lives in the Kernel account, an owner EOA (Privy-exported key)
signs, and orders carry maker = signer = the Kernel address with an ERC-1271
(Kernel) signature. The raw-EOA path in bot.py cannot produce that signature,
so this module wraps the official `predict-sdk` OrderBuilder for the
smart-wallet flow and maps its SignedOrder onto bot.py's existing REST payload
and PredictPrivateClient.

What it provides:
- make_order_builder(): construct + on-chain-verify ownership of the account.
- authenticate(): JWT bound to the Kernel account (ERC-1271 auth signature).
- signed_order_payload(): build/sign a LIMIT order -> POST /v1/orders body.
- account_report(): read-only ownership/balance/approval/auth diagnostics.

Nothing here submits unless explicitly asked (order-test --submit).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import bot
from bot import D, WEI

try:  # keep import errors actionable (the SDK is only needed for this path)
    import predict_sdk as psdk
    from predict_sdk import (
        Book,
        BuildOrderInput,
        ChainId,
        LimitHelperInput,
        MarketHelperInput,
        OrderBuilder,
        OrderBuilderOptions,
        Side,
    )
except ImportError as exc:  # pragma: no cover - environment guard
    raise RuntimeError("predict-sdk is required for Predict Account signing (pip install predict-sdk)") from exc


FIVE_SIG_QUANTITY = 5
THREE_SIG_PRICE = 3
MIN_SHARES = Decimal("0.01")


def price_to_wei(price: Decimal) -> int:
    raw = price * WEI
    if raw != raw.to_integral_value():
        raise ValueError(f"price {price} has sub-wei precision")
    return int(raw)


def shares_to_wei(shares: Decimal) -> int:
    raw = shares * WEI
    if raw != raw.to_integral_value():
        raise ValueError(f"shares {shares} has sub-wei precision")
    return int(raw)


@dataclass(frozen=True)
class AccountConfig:
    chain_id: int
    predict_account: str
    private_key: str


def load_account_config(cfg: bot.MarketConfig, env_file: Path) -> AccountConfig:
    account = cfg.predict_account
    predict_account = getattr(account, "predict_account", "") or ""
    if not predict_account or bot.is_placeholder(predict_account):
        raise ValueError(
            "predictfun_account.predict_account (the Kernel smart-wallet address) is required "
            "for signing_model: predict_account"
        )
    private_key = bot.env_or_file_value("EOA_PRIVATE_KEY", env_file)
    if not private_key:
        raise ValueError(f"missing EOA_PRIVATE_KEY (the Predict Account owner/Privy key) in env or {env_file}")
    return AccountConfig(
        chain_id=cfg.predict_api.chain_id,
        predict_account=predict_account,
        private_key=bot.normalize_private_key(private_key),
    )


def make_order_builder(acct: AccountConfig) -> OrderBuilder:
    """Construct the SDK builder; make() verifies on-chain that our key owns the account."""
    chain = ChainId(acct.chain_id)
    # OrderBuilder.make queries ecdsaValidatorStorage(predict_account) and raises
    # InvalidSignerError unless our key is the registered owner.
    return OrderBuilder.make(
        chain,
        acct.private_key,
        OrderBuilderOptions(predict_account=acct.predict_account),
    )


def authenticate(
    builder: OrderBuilder,
    acct: AccountConfig,
    client: bot.PredictPrivateClient,
) -> str:
    """Authenticate as the Kernel account (ERC-1271) and return a JWT bound to it."""
    message = client.get_auth_message()
    signature = builder.sign_predict_account_message(message)
    token = client.authenticate(signer=acct.predict_account, message=message, signature=signature)
    return token


def _order_to_dict(signed: Any) -> Dict[str, Any]:
    return {
        "salt": str(signed.salt),
        "maker": signed.maker,
        "signer": signed.signer,
        "taker": signed.taker,
        "tokenId": str(signed.token_id),
        "makerAmount": str(signed.maker_amount),
        "takerAmount": str(signed.taker_amount),
        "expiration": int(signed.expiration),
        "nonce": str(signed.nonce),
        "feeRateBps": str(signed.fee_rate_bps),
        "side": int(signed.side),
        "signatureType": int(signed.signature_type),
        "signature": signed.signature,
    }


def signed_market_order_payload(
    builder: OrderBuilder,
    *,
    market: Dict[str, Any],
    token_id: str,
    shares: Decimal,
    ask_levels: list[tuple[Decimal, Decimal]],
    fee_rate_bps: int,
    slippage_bps: int = 200,
    side: str = "buy",
) -> Dict[str, Any]:
    """Build + Kernel-sign a MARKET (taker) order and shape it for POST /v1/orders.

    predict.fun only permits fill-or-kill on MARKET orders, so the stale-quote
    sweep is a MARKET buy with a slippage bound. Amounts come from the SDK's
    book walk; pricePerShare carries the SDK's average execution price (wei).
    """
    sdk_side = Side.BUY if side.lower() == "buy" else Side.SELL
    book = Book(
        market_id=int(market.get("id") or 0),
        update_timestamp_ms=0,
        asks=[(float(price), float(size)) for price, size in ask_levels],
        bids=[],
    )
    amounts = builder.get_market_order_amounts(
        MarketHelperInput(side=sdk_side, quantity_wei=shares_to_wei(shares), slippage_bps=slippage_bps),
        book,
    )
    order = builder.build_order(
        "MARKET",
        BuildOrderInput(
            side=sdk_side,
            token_id=str(token_id),
            maker_amount=str(amounts.maker_amount),
            taker_amount=str(amounts.taker_amount),
            fee_rate_bps=int(fee_rate_bps),
        ),
    )
    typed_data = builder.build_typed_data(
        order,
        is_neg_risk=bool(market.get("isNegRisk")),
        is_yield_bearing=bool(market.get("isYieldBearing")),
    )
    signed = builder.sign_typed_data_order(typed_data)
    return {
        "data": {
            "pricePerShare": str(amounts.price_per_share),
            "strategy": "MARKET",
            "order": _order_to_dict(signed),
            "isFillOrKill": True,
        }
    }


def usdt_balance(builder: OrderBuilder) -> Optional[Decimal]:
    try:
        wei = builder.balance_of("USDT")
        return D(wei) / WEI
    except Exception:
        return None


def approval_report(builder: OrderBuilder) -> Dict[str, Any]:
    try:
        steps = builder.get_all_approval_steps(is_yield_bearing=False)
        checks = builder.check_approvals(steps)
        return {
            "all_satisfied": all(c.satisfied for c in checks),
            "steps": [{"label": c.step.label, "satisfied": bool(c.satisfied)} for c in checks],
        }
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def account_report(cfg: bot.MarketConfig, env_file: Path, *, do_auth: bool = True) -> Dict[str, Any]:
    """Read-only diagnostics: ownership, USDT balance, approvals, and (optional) auth."""
    acct = load_account_config(cfg, env_file)
    result: Dict[str, Any] = {
        "event_type": "predict_account_report",
        "chain_id": acct.chain_id,
        "predict_account": acct.predict_account,
    }
    from eth_account import Account

    result["owner_signer"] = Account.from_key(acct.private_key).address
    try:
        builder = make_order_builder(acct)
        result["ownership_verified"] = True
    except Exception as exc:
        result["ownership_verified"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    result["usdt_balance"] = str(usdt_balance(builder))
    result["approvals"] = approval_report(builder)

    if do_auth:
        api_key = bot.predict_api_key(env_file)
        client = bot.PredictPrivateClient(base_url=cfg.predict_api.base_url, api_key=api_key)
        try:
            token = authenticate(builder, acct, client)
            account_payload = client.get_json("/v1/account")
            positions = client.get_json("/v1/positions")
            result["auth"] = {
                "ok": True,
                "jwt_preview": token[:12] + "…",
                "account_address": (account_payload.get("data") or {}).get("address"),
                "position_count": len(positions.get("data") or []),
            }
        except Exception as exc:
            result["auth"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return result


def order_test(
    cfg: bot.MarketConfig,
    env_file: Path,
    *,
    shares: Optional[Decimal],
    submit: bool,
    slippage_bps: int = 200,
    min_order_value: Decimal = Decimal("1.00"),
    outcome: Optional[str] = None,
) -> Dict[str, Any]:
    """Build/sign one minimum-lot order (optionally submit) against the active market.

    predict.fun enforces a ~0.90 USD minimum order value, so "minimum lot" is
    ~1 USD of notional, not the 0.01-share floor. When shares is None the size
    is derived from min_order_value and the current best ask.
    """
    from decimal import ROUND_CEILING

    acct = load_account_config(cfg, env_file)
    builder = make_order_builder(acct)
    api_key = bot.predict_api_key(env_file)
    public = bot.PredictPublicClient(base_url=cfg.predict_api.base_url, api_key=api_key)
    snapshot = bot.fetch_predict_snapshot(cfg, client=public, env_file=env_file)
    market = snapshot.market
    target_outcome = (outcome or cfg.target_outcome).lower()
    token_id = bot.predict_token_for_outcome(market, target_outcome)
    fee_bps = int(market.get("feeRateBps") or 0)

    target_book = bot.target_book_for_outcome(snapshot.up_book, target_outcome)
    best = bot.best_ask(target_book)
    if best is None:
        raise ValueError("no ask on the active market to fill a test taker order")
    ask_levels = [(level.price, level.size) for level in target_book.asks]

    if shares is None:
        # Smallest 0.01-share lot whose notional clears the venue minimum.
        shares = (min_order_value / best).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        if shares < MIN_SHARES:
            shares = MIN_SHARES

    payload = signed_market_order_payload(
        builder,
        market=market,
        token_id=token_id,
        shares=shares,
        ask_levels=ask_levels,
        fee_rate_bps=fee_bps,
        slippage_bps=slippage_bps,
        side="buy",
    )
    order = payload["data"]["order"]
    sig = order["signature"]
    result: Dict[str, Any] = {
        "event_type": "predict_account_order_test",
        "submitted": False,
        "strategy": "MARKET",
        "market_id": market.get("id"),
        "category_slug": market.get("categorySlug"),
        "outcome": target_outcome,
        "token_id": token_id,
        "shares": str(shares),
        "fee_rate_bps": fee_bps,
        "best_ask": str(best),
        "slippage_bps": slippage_bps,
        "price_per_share_wei": payload["data"]["pricePerShare"],
        "maker_amount_usdt": str(D(order["makerAmount"]) / WEI),
        "maker": order["maker"],
        "signer": order["signer"],
        "signature_prefix": sig[:12],
        "is_erc1271_kernel_sig": sig.startswith("0x01"),
        "create_order_payload": payload,
    }
    if submit:
        client = bot.PredictPrivateClient(base_url=cfg.predict_api.base_url, api_key=api_key)
        authenticate(builder, acct, client)
        response = client.post_json("/v1/orders", payload)
        result["submitted"] = True
        result["response"] = response
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="predict.fun Predict Account (smart-wallet) signing bridge")
    sub = parser.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="Verify ownership + show USDT balance, approvals, and smart-wallet auth")
    v.add_argument("--config", default="config.local.yaml")
    v.add_argument("--env-file", default=".env.local")
    v.add_argument("--no-auth", action="store_true", help="Skip the JWT auth probe")

    o = sub.add_parser("order-test", help="Build/sign one minimum-lot MARKET order; add --submit to send it")
    o.add_argument("--config", default="config.local.yaml")
    o.add_argument("--env-file", default=".env.local")
    o.add_argument("--shares", default="", help="Explicit share quantity; default = auto-size to --min-value")
    o.add_argument("--min-value", default="1.00", help="Target order value in USD (venue minimum is ~0.90)")
    o.add_argument("--slippage-bps", type=int, default=200, help="MARKET order slippage bound (bps)")
    o.add_argument("--outcome", default="", help="up/down; default = config target_outcome")
    o.add_argument("--submit", action="store_true", help="POST the signed order to /v1/orders (real order)")

    args = parser.parse_args()
    cfg = bot.load_config(Path(args.config))
    env_file = Path(args.env_file)

    if args.cmd == "verify":
        result = account_report(cfg, env_file, do_auth=not args.no_auth)
    else:
        result = order_test(
            cfg,
            env_file,
            shares=D(args.shares) if args.shares else None,
            submit=args.submit,
            slippage_bps=args.slippage_bps,
            min_order_value=D(args.min_value),
            outcome=args.outcome or None,
        )
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
