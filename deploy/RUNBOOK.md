# 東京EC2 デプロイ手順書 (RUNBOOK)

BOTを **AWS東京 (ap-northeast-1)** のEC2で24時間動かすための手順。
両会場(Binance / predict.fun)は東京AWSにホストされているため、東京EC2からの
RTTは実測 ~1–3ms(福岡自宅からは ~23ms)。

**設計方針**

- 秘密鍵・APIキーは **SSM Parameter Store (SecureString)** に置き、サービス起動時に
  tmpfs (`/run`) へ取得。**ディスクに秘密を残さない**。サーバーに `.env.local` は不要。
- systemd が落ちたら自動再起動 (`Restart=always`)。停止シグナルはSIGINT
  (= Ctrl+C 相当)なので、手動実行と同じくクリーンにログを残して止まる。
- デフォルトは **ドライラン**。実弾化は `/etc/predictfun-bot/args` に
  `EXTRA_ARGS=--submit` を書く(config側の `dry_run: false` と合わせて二重オプトイン)。

> 以下、ローカル(Windows PowerShell)のコマンドは **このリポジトリのルート** で実行。
> `<IP>` はインスタンスのパブリックIP、`ubuntu@<IP>` への鍵は手順4で作るもの。

---

## 1. IAM権限(初回のみ)

操作用IAMユーザー(例: `akihiko`)には現状EC2権限がない(`UnauthorizedOperation`)。
**rootユーザーまたは管理者権限で**、[iam-operator-policy.json](iam-operator-policy.json) を
インラインポリシーとして付与する:

```powershell
aws iam put-user-policy --user-name akihiko --policy-name predictfun-bot-operator --policy-document file://deploy/iam-operator-policy.json
```

(AWSコンソール → IAM → Users → akihiko → Add inline policy → JSON貼り付けでも可)

## 2. 秘密をSSMへ登録(初回のみ)

ローカルの `.env.local` にある2つの値を登録する:

```powershell
aws ssm put-parameter --region ap-northeast-1 --name /predictfun-bot/PREDICT_API_KEY --type SecureString --value "<PREDICT_API_KEYの値>"
aws ssm put-parameter --region ap-northeast-1 --name /predictfun-bot/EOA_PRIVATE_KEY --type SecureString --value "<0x…の秘密鍵>"
```

> 注意: PowerShellの履歴に値が残る。気になる場合は実行後に
> `Clear-History` し、`(Get-PSReadlineOption).HistorySavePath` のファイルからも該当行を消す。

ローテーションは同コマンドに `--overwrite` を付けて再登録 → サービス再起動で反映。

## 3. インスタンスロール(初回のみ)

EC2がSSMから秘密を読むためのロール:

```powershell
aws iam create-role --role-name predictfun-bot-role --assume-role-policy-document file://deploy/iam-ec2-trust.json
aws iam put-role-policy --role-name predictfun-bot-role --policy-name bot-secrets --policy-document file://deploy/iam-instance-policy.json
aws iam create-instance-profile --instance-profile-name predictfun-bot-profile
aws iam add-role-to-instance-profile --instance-profile-name predictfun-bot-profile --role-name predictfun-bot-role
```

## 4. キーペアとセキュリティグループ(初回のみ)

```powershell
# SSH鍵 (PowerShellの > はUTF-16で壊すので必ず Out-File -Encoding ascii)
aws ec2 create-key-pair --region ap-northeast-1 --key-name predictfun-bot-key --query KeyMaterial --output text | Out-File -Encoding ascii predictfun-bot-key.pem

# SSHのみ許可(<自宅IP>は https://checkip.amazonaws.com で確認)
aws ec2 create-security-group --region ap-northeast-1 --group-name predictfun-bot-sg --description "predictfun bot - ssh only"
aws ec2 authorize-security-group-ingress --region ap-northeast-1 --group-name predictfun-bot-sg --protocol tcp --port 22 --cidr <自宅IP>/32
```

`.pem` はリポジトリ外の安全な場所に移す(gitignore対象外のため)。

## 5. EC2起動

Ubuntu 24.04 / t3.micro(~US$10/月。節約したければ t4g.micro ~US$5/月でも
動く見込みだがARMのため未検証):

```powershell
aws ec2 run-instances --region ap-northeast-1 --image-id resolve:ssm:/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id --instance-type t3.micro --key-name predictfun-bot-key --security-groups predictfun-bot-sg --iam-instance-profile Name=predictfun-bot-profile --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=predictfun-bot}]"

# 起動後、IPを取得
aws ec2 describe-instances --region ap-northeast-1 --filters "Name=tag:Name,Values=predictfun-bot" "Name=instance-state-name,Values=running" --query "Reservations[].Instances[].PublicIpAddress" --output text
```

## 6. コードのアップロードとセットアップ

git管理下のファイルだけをtarで送る(`.env.local` や `config.local.yaml` は
untrackedなので混入しない):

```powershell
git archive -o deploy.tar HEAD
scp -i predictfun-bot-key.pem deploy.tar ubuntu@<IP>:/tmp/
ssh -i predictfun-bot-key.pem ubuntu@<IP> "sudo mkdir -p /opt/predictfun-bot/app && sudo tar -xf /tmp/deploy.tar -C /opt/predictfun-bot/app && sudo bash /opt/predictfun-bot/app/deploy/setup.sh"
```

次に実運用config(秘密ではないがuntracked)を配置:

```powershell
scp -i predictfun-bot-key.pem config.local.yaml ubuntu@<IP>:/tmp/
ssh -i predictfun-bot-key.pem ubuntu@<IP> "sudo mv /tmp/config.local.yaml /opt/predictfun-bot/app/ && sudo chown predictbot:predictbot /opt/predictfun-bot/app/config.local.yaml"
```

## 7. ドライランで確認

```bash
ssh -i predictfun-bot-key.pem ubuntu@<IP>
sudo systemctl start predictfun-bot
journalctl -u predictfun-bot -f
```

確認ポイント(status行):
- `book_source: "ws"` / `book_ws_connected: true` — 板WSが張れている
- `feed_age_sec` が 1 未満 — Binance WSが生きている
- `tick_ms` の p50 が数ms以下 — ループが健全
- `block_reason` が `vol_warmup` → 約60秒後に `null` へ

レイテンシの実測(任意): 別リポジトリ `latency-probe/probe.py` をscpして
`python3 probe.py -n 30`。東京なら `tcp median` が両会場とも **1–3ms** のはず。

## 8. 実弾化(手動オプトイン)

残高・上限(`live:` の `max_notional_*`)を確認してから:

```bash
sudo sh -c "echo 'EXTRA_ARGS=--submit' > /etc/predictfun-bot/args"
sudo systemctl restart predictfun-bot
journalctl -u predictfun-bot -f   # engine_start の mode が "live" になる
```

ドライランに戻す: `EXTRA_ARGS=` に書き換えて restart。

## 9. 日常運用

| 操作 | コマンド |
|---|---|
| 状態確認 | `systemctl status predictfun-bot` |
| ログ追尾 | `journalctl -u predictfun-bot -f` |
| 取引ログ(JSONL) | `/opt/predictfun-bot/app/logs/live_YYYYMMDD.jsonl` |
| 停止 / 開始 | `sudo systemctl stop|start predictfun-bot` |
| コード更新 | ローカルで `git archive` → scp → tar展開(手順6) → `sudo bash …/deploy/setup.sh` → `sudo systemctl restart predictfun-bot` |
| 秘密ローテ | 手順2を `--overwrite` で → restart |

- 再起動・停止は資金的に安全: ポジションはFOK買い切り+自動償還なので、
  プロセスが落ちても資金操作は発生しない(未決済の settlement ログ集計が
  途切れるだけ。残高はオンチェーンが正)。
- JSONLログは無限に増える。月1程度で古いファイルを削除するか、必要なら
  logrotate を追加する。

## 10. 撤収

```powershell
aws ec2 terminate-instances --region ap-northeast-1 --instance-ids <instance-id>
aws ssm delete-parameter --region ap-northeast-1 --name /predictfun-bot/PREDICT_API_KEY
aws ssm delete-parameter --region ap-northeast-1 --name /predictfun-bot/EOA_PRIVATE_KEY
```

## 料金目安(東京・2026年時点の概算)

| 項目 | 月額 |
|---|---|
| t3.micro (オンデマンド) | ~US$10 |
| EBS gp3 8GB | ~US$0.8 |
| 転送(WS受信は無料、送信は微小) | ~US$0–1 |
| **合計** | **~US$11/月** |
