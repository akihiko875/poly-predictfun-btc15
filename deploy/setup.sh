#!/usr/bin/env bash
# One-shot bootstrap for a fresh Ubuntu 24.04 EC2 instance (ap-northeast-1).
# Run as root:  sudo bash setup.sh
#
# Idempotent: safe to re-run after a code update (re-installs deps + unit).
#
# Code delivery: if /opt/predictfun-bot/app already contains live.py (uploaded
# via `git archive` + scp, see deploy/RUNBOOK.md) it is used as-is; otherwise
# the repo is cloned from $REPO_URL (must be reachable, i.e. public or with
# credentials configured).
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/akihiko875/poly-predictfun-btc15.git}"
BASE=/opt/predictfun-bot
APP="$BASE/app"
VENV="$BASE/venv"

if [[ $(id -u) -ne 0 ]]; then
    echo "run as root: sudo bash $0" >&2
    exit 1
fi

echo "== packages =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq python3-venv git unzip

# Ubuntu 24.04 dropped the awscli apt package; use the official v2 installer.
# fetch-secrets.sh needs `aws` on the systemd default PATH (/usr/local/bin).
if ! command -v aws &>/dev/null; then
    ARCH=$(uname -m)  # x86_64 (t3) or aarch64 (t4g)
    curl -sS "https://awscli.amazonaws.com/awscli-exe-linux-${ARCH}.zip" -o /tmp/awscliv2.zip
    unzip -q -o /tmp/awscliv2.zip -d /tmp/awscli
    /tmp/awscli/aws/install
    rm -rf /tmp/awscliv2.zip /tmp/awscli
fi

echo "== service user =="
id -u predictbot &>/dev/null || useradd --system --home "$BASE" --shell /usr/sbin/nologin predictbot

echo "== code =="
mkdir -p "$BASE"
if [[ -f "$APP/live.py" ]]; then
    echo "using existing tree at $APP (uploaded)"
elif [[ -d "$APP/.git" ]]; then
    git -C "$APP" pull --ff-only
else
    git clone "$REPO_URL" "$APP"
fi

echo "== venv =="
[[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -U pip
"$VENV/bin/pip" install -q -r "$APP/requirements.txt"

echo "== layout & permissions =="
mkdir -p "$APP/logs"
chown -R predictbot:predictbot "$BASE"

echo "== systemd unit =="
install -m 644 "$APP/deploy/predictfun-bot.service" /etc/systemd/system/predictfun-bot.service
chmod +x "$APP/deploy/fetch-secrets.sh"
mkdir -p /etc/predictfun-bot
# Dry-run by default; set EXTRA_ARGS=--submit here to go live (double opt-in
# together with dry_run: false in config.local.yaml).
[[ -f /etc/predictfun-bot/args ]] || echo 'EXTRA_ARGS=' > /etc/predictfun-bot/args
systemctl daemon-reload
systemctl enable predictfun-bot

echo
echo "Bootstrap done. Remaining manual steps:"
echo "  1. put config.local.yaml at $APP/config.local.yaml (scp from your PC)"
echo "     then: chown predictbot:predictbot $APP/config.local.yaml"
echo "  2. make sure the two SSM parameters exist (see deploy/RUNBOOK.md)"
echo "  3. dry-run first:  systemctl start predictfun-bot"
echo "     watch:          journalctl -u predictfun-bot -f"
echo "  4. go live:        edit /etc/predictfun-bot/args -> EXTRA_ARGS=--submit"
echo "                     systemctl restart predictfun-bot"
