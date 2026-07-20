# 実弾運用の結果記録 — predict.fun BTC 15分 モデルテイカーBot

最終更新: 2026-07-20 / ステータス: **停止中**(戦略のエッジ未証明のため運用休止)

このファイルは 2026-07-17〜07-20 の実弾運用と検証の一次記録。数字は「信頼できる
出所」を明記し、Bot帳簿が汚染されていた期間はその旨を注記する。

---

## 1. 結論(先に)

- **総収支: 約 −6.5 USDT**(入金後 104.77 → 現在 98.25 USDT、3日間・全設定合計)。
- **戦略のエッジは証明できなかった。** 唯一信頼できる「実約定のみ」の標本(8件)は
  3勝5敗・−1.84。Bot側のログで見えていた勝ちの多くは**幻の約定**だった。
- **技術的には完動**した: Binance/predict.fun WS 直結、確率モデル、スマートウォレット
  署名、MARKET+FOK 発注、東京EC2 24時間自動運転、決済・自動償還まで一気通貫。
- 運用を止めた理由は故障ではなく、**期待値がプラスである根拠が得られなかった**こと。
  最低ロット運用なので出血は緩やか(-$1〜2/日)だが、負けEVを回す理由はない。

---

## 2. 戦略(何をやっていたか)

predict.fun の BTC 15分 Up/Down 市場に対する **モデルテイカー**:

1. Binance BTC/USDT の板mid(= この市場の決済ソース Chainlink と同一)を WS 直結で監視。
2. ゼロドリフト・ブラウン運動で終値確率を自前計算:
   `p_up = Φ( ln(S_now/S_start) / (σ·√残り秒) )`(σ = 1秒対数リターンの EWMA 実現ボラ)。
3. predict.fun の板 で `p_model − ask − fee ≥ min_edge` の置き去りaskを MARKET+FOK で狙撃。
4. 出口なし、満期まで保有 → 勝ち側 $1/株 で自動償還。

発想元は「94%勝っていた実在ウォレット」の taker leg の逆算(PROGRESS.md 参照)。

---

## 3. 資金の推移(オンチェーン残高 = 唯一の真実)

| 時点 | 残高 USDT | 備考 |
|---|---|---|
| 07-17 入金後 | 104.774 | フェーズ開始 |
| 07-20 停止時 | **98.249** | 建玉ゼロ |
| **正味** | **−6.53** | 3日間・全設定合計 |

注: Bot が報告していた `live_pnl`(例 +7.27)は**幻約定を含むため無効**。信頼できるのは
オンチェーン残高と会場の取引履歴 `/v1/account/activity` のみ。

---

## 4. 発見したバグ(実弾で2つ、どちらも修正済み)

### バグ①: 最小注文額のサイジング誤り(commit `e8abe05`)
- 会場は注文価値を **株数 × 価格**(手数料除く)で判定するのに、Bot は**株数 × 全込みコスト**
  (価格+手数料)で株数を計算 → 数セント不足で `create_order_min_order_value_not_met` 拒否。
- 最初の ~28h で **2,684回**の注文が門前払い。しかも**安いask(=大エッジ)ほど確実に拒否**され、
  高いaskだけ偶然通る歪んだサンプルになっていた。
- 皮肉: このバグは結果的に「毒トレード(後述の五分五分ゾーン)」を偶然ブロックする防護壁だった。

### バグ②: 幻の約定(commit `2034f00`)★最重要
- predict.fun は `POST /v1/orders` に **success を返した後、非同期でマッチング**する。
  FOK が不成立(レース負け)でも、Bot は POST 応答だけ見て「約定した」と記録していた。
- 実態: killされたFOKは後から `/v1/account/activity` に **`NO_MARKET_MATCH`** として現れる。
- 影響: **07-19 だけで「約定」20件中 11件が未約定の幻**(その日最大の「+3.58勝ち」も幻)。
  → PnL・露出上限・1窓1発ロックのすべてが虚構の上で動いていた。
- 修正: POST 成功後に活動履歴をポーリングし `MATCH_SUCCESS` を確認してから記帳。
  `NO_MARKET_MATCH` なら弾・枠を返却。手数料が株建てなので純株数=`amountFilled − fee_shares`、
  現金stake=`amountFilled × price` で正確に記帳。

---

## 5. なぜエッジが出なかったか(構造的な理由)

### 5.1 五分五分ゾーン(p 0.4〜0.6)の逆選択
- 幻約定混入前の 63件分析でも、**買う側 p_model 0.4〜0.6 の帯が集中的に負けていた**
  (34%勝率、モデル想定55%、ROI −29%)。対策として `conviction_floor: 0.6`
  (p≤0.4 or p≥0.6 のみ発火、commit `73c389b`)を導入。
- 原因の当初仮説「モデルが窓境界で記憶喪失(ドリフト欠落)」は**バックテストで棄却**(§6)。
- 洗練後の理解: モデルは無条件には p≈0.5 で較正が取れている。負けるのは
  **「安いaskが存在する」条件下だけ** = 板/フロー情報を持つメイカーへの**逆選択**。
  価格から作るどんな項でも捕まえられない。

### 5.2 レース負け 58%(勝者の呪い)
- 実約定できたのは狙撃の約4割。残り約6割は着弾前に消えた(`NO_MARKET_MATCH`)。
- 約定できた注文は「①メイカーがその値で売った ②速い競合が食わなかった」を両方通過した
  残り物 → **質が悪い方に二重に偏る**。
- 東京EC2からの実測レイテンシは優秀(Binance WS tcp 0.44ms、判定 tick p50 0.1ms、
  発注の署名 8ms・会場応答 70〜110ms)だったが、**それでも半分以上を取り逃す** =
  会場側の処理時間(~100ms)が支配的で、内部高速化では埋まらない。

### 5.3 「跡地」仮説
逆算元のウォレットが稼いだのは数ヶ月前。その後に競合ボットが参入しエッジが食い尽くされた
市場に、我々は後から到着した可能性が高い。58%レース負けはこれと整合する(未確定・推測)。

---

## 6. 検証で棄却した仮説

### ドリフト項(commit `47c49df`、[drift-term-rejected] メモリ)
- 仮説: `p = Φ((ln(S/S₀)+μ̂·h)/(σ√τ))` で直前トレンドを織り込めば五分五分ゾーンが改善する。
- 検証: Binance 1秒足 7日 / 671窓 / 4,026サンプルの同一標本A/B。半減期 120/300/600s +
  持続上限付きの4種すべて **Brier 悪化**(全体 0.147→0.16-0.19、中間帯 0.25→0.27-0.34)、
  中間帯の方向抽出力ゼロ(lean-up 実現47%、lean-down 48%)。
- 副産物の訂正: 実弾で見えた「直前トレンドが59%持続」は n=41 のノイズ(671窓では ~48-50%)。

---

## 7. 較正の事実(モデルは"正直"ではあった)

Binance 1秒足 7日 / 671窓 / 4,026サンプルの純粋なモデル較正:

| 指標 | 値 | コイン投げ |
|---|---|---|
| Brier score | 0.147 | 0.25 |
| Log loss | 0.446 | 0.693 |
| p≥0.8 と言ったとき実際にUp | 91.5% | — |
| p≤0.2 と言ったとき実際にDown | 93.1% | — |

→ モデルの確率自体は実データで概ね正しい。**問題はモデルではなく、
その確率で「取引できる場所(板)」に構造的な逆選択とレースがあること。**

---

## 8. インフラ(残っている資産)

- **東京EC2**: `i-0c548ae06cf59e0e8` / ap-northeast-1a / t3.micro。**現在 stopped(課金停止)**。
  再開は `aws ec2 start-instances` で数分。完全撤収は `deploy/RUNBOOK.md` の手順10。
- **秘密**: SSM Parameter Store `/predictfun-bot/*`(SecureString)。
- **SSH鍵**: `predictfun-bot-key.pem`(リポジトリ直下、gitignore)。SG は自宅IPのみ許可。
- **デプロイ一式**: `deploy/`(systemd, setup.sh, fetch-secrets.sh, IAM JSON, RUNBOOK.md)。
- **バックテスト**: `scripts/run_model_backtest.py`(Binance公開データのみ、ドリフトA/B内蔵)。
- **モデル仕様書**: `MODEL_SPEC.md`(他ボットへ移植可能な自己完結仕様)。

---

## 9. コミット履歴(この運用期間)

```
2034f00 2026-07-20 Confirm async FOK match before booking fills (phantom-fill fix)
47c49df 2026-07-19 Add drift-model A/B to the backtest; result: drift term rejected
73c389b 2026-07-19 Add conviction_floor: skip the coin-flip zone (p in 0.4-0.6)
e8abe05 2026-07-19 Fix venue minimum-order-value sizing: shares x price, not shares x cost
a49c84e 2026-07-18 Add portable model spec (MODEL_SPEC.md) for reuse in other bots
9c83630 2026-07-17 Add one_shot_per_window mode: single min-lot position per window
26a00e5 2026-07-17 Carry entry context into settlement logs
41590e5 2026-07-17 Install AWS CLI v2 via official installer (Ubuntu 24.04)
e57cddf 2026-07-17 Add Tokyo EC2 deploy kit (systemd + SSM secrets + runbook)
eeb13eb 2026-07-17 Add hot-path latency instrumentation (tick p50/p95/max, sign/POST ms)
b3988ed 2026-07-09 Block buying both sides of the same window (guaranteed-loss hedge)
d8b8583 2026-07-07 Replace Predexon cross-venue backtest with Binance-only model backtest
6264aba 2026-07-07 Wake the decision loop on feed pushes instead of fixed 100ms polling
48de0b8 2026-07-06 Add WebSocket orderbook feed (predict_ws.py) to cut book latency
```

---

## 10. もし将来また触るなら(引き継ぎメモ)

1. **成績評価は必ず `/v1/account/activity`(MATCH_SUCCESS/NO_MARKET_MATCH/REDEEM)か
   オンチェーンで。** Bot帳簿の settlement 行は fill確認修正(2034f00)以前は信用不可。
2. **エッジの本丸は速度ではない。** 内部は既に速い。会場応答~100msが支配的で、
   Rust化しても埋まらない。改善するなら「何を撃つか(選別)」であって「速さ」ではない。
3. 五分五分ゾーンを攻めたいなら必要なのはモメンタムではなく**気配・フロー系シグナル**
   (askの動きそのものを情報として使う等)。価格由来の項では無理(§6で実証)。
4. 逆選択とレースがある以上、**「置き去りaskを速く食う」だけでは負けEVの可能性が高い**。
   マーケットメイク側(手数料/流動性報酬)など、別の収益源の検討が要る。
5. 再開の最小コスト: EC2 を start → `deploy/RUNBOOK.md` の手順7-8。日次上限は
   `config.local.yaml` の `max_daily_notional`。
