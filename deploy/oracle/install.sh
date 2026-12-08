#!/usr/bin/env bash
# 오라클 클라우드 무료 서버(Ubuntu 24.04)에 다크랩을 올린다. 몇 번을 다시 돌려도 된다.
#
#   bash deploy/oracle/install.sh
#
# .env 를 고친 뒤에도 이것을 다시 돌리면 서비스가 새 값으로 뜬다.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_USER="$(id -un)"
VENV="$REPO/.venv"
PY="$VENV/bin/python"
ENV_FILE="$REPO/.env"
PORT=8765

say() { printf '\n[darklab] %s\n' "$*"; }
envval() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "\"'" || true; }

if [ "$(id -u)" -eq 0 ]; then
    echo "root 말고 ubuntu 사용자로 실행하라 — sudo 는 스크립트가 필요할 때 부른다"
    exit 1
fi

say "1/8 패키지 (python venv, caddy)"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip caddy >/dev/null

say "2/8 메모리 — 2GB 미만이면 스왑 2GB"
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 2000 ] && [ -z "$(swapon --show)" ]; then
    sudo fallocate -l 2G /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile >/dev/null
    sudo swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
    echo "    스왑 2GB 추가 (RAM ${mem_mb}MB)"
else
    echo "    RAM ${mem_mb}MB — 그대로"
fi

say "3/8 파이썬 환경 ($VENV)"
[ -x "$PY" ] || python3 -m venv "$VENV"
"$PY" -m pip install -q --upgrade pip
"$PY" -m pip install -q -e "$REPO"
mkdir -p "$REPO/lab" "$REPO/research"
if [ ! -f "$REPO/data/bars_1d.parquet" ]; then
    # 장이 닫힌 동안 대시보드는 이 일봉으로 가격을 보여주고, 백테스트·학습도 이것을 재생한다.
    # 없으면 대시보드 첫 화면이 오류다. 처음 한 번만 받고, 그 뒤로는 주간 학습이 갱신한다.
    echo "    실제 일봉을 처음 받는다 (국장+미장 전종목, 10~20분)"
    (cd "$REPO" && "$PY" -m ai_trader.download --market kr,us --timeframes 1d \
        && "$PY" -m ai_trader.benchmark) \
        || echo "    일봉을 못 받았다 — 나중에: .venv/bin/python -m ai_trader.download --market kr,us --timeframes 1d"
fi

say "4/8 .env"
if [ ! -f "$ENV_FILE" ]; then
    cp "$REPO/.env.example" "$ENV_FILE"
    echo "    .env.example 을 복사했다 — 키를 채워야 한다"
fi
chmod 600 "$ENV_FILE"
if [ -z "$(envval AI_TRADER_DASH_TOKEN)" ]; then
    # 대시보드는 인터넷에 열린다. 이 토큰이 없으면 잔고도 시작/정지 버튼도 못 쓴다.
    sed -i '/^AI_TRADER_DASH_TOKEN=/d' "$ENV_FILE"
    echo "AI_TRADER_DASH_TOKEN=$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')" >> "$ENV_FILE"
    echo "    대시보드 토큰을 만들었다"
fi

say "5/8 Claude CLI (구독제 판단 엔진)"
CLAUDE_BIN="$(envval AI_TRADER_CLAUDE_CLI)"
[ -n "$CLAUDE_BIN" ] || CLAUDE_BIN="$(command -v claude || true)"
[ -n "$CLAUDE_BIN" ] || { [ -x "$HOME/.local/bin/claude" ] && CLAUDE_BIN="$HOME/.local/bin/claude"; } || true
if [ -z "$CLAUDE_BIN" ]; then
    echo "    Claude Code CLI 를 공식 설치 스크립트로 깐다"
    curl -fsSL https://claude.ai/install.sh | bash >/dev/null || true
    [ -x "$HOME/.local/bin/claude" ] && CLAUDE_BIN="$HOME/.local/bin/claude"
fi
if [ -n "$CLAUDE_BIN" ]; then
    # systemd 서비스의 PATH 에는 ~/.local/bin 이 없다. 이름만 두면 서비스가 CLI 를 못 찾고
    # 조용히 퀀트 점수로 매매한다 — 절대 경로를 .env 에 박아 둔다.
    if [ -z "$(envval AI_TRADER_CLAUDE_CLI)" ]; then
        sed -i '/^AI_TRADER_CLAUDE_CLI=/d' "$ENV_FILE"
        echo "AI_TRADER_CLAUDE_CLI=$CLAUDE_BIN" >> "$ENV_FILE"
    fi
    if [ -z "$(envval ANTHROPIC_API_KEY)" ] && [ -z "$(envval CLAUDE_CODE_OAUTH_TOKEN)" ]; then
        echo "    구독 로그인이 아직이다: $CLAUDE_BIN setup-token 을 실행해 나온 토큰을"
        echo "    .env 의 CLAUDE_CODE_OAUTH_TOKEN= 에 넣고 이 스크립트를 다시 돌려라"
    else
        echo "    $CLAUDE_BIN"
    fi
else
    echo "    Claude CLI 를 못 깔았다 — 판단은 퀀트 점수로 돈다."
    echo "    수동: curl -fsSL https://claude.ai/install.sh | bash  후 이 스크립트를 다시 실행"
fi

say "6/8 공인 IP 와 방화벽 (80, 443)"
IP="$(curl -4 -fsS -m 10 https://ifconfig.me || true)"
DOMAIN="$(envval DARKLAB_DOMAIN)"
if [ -z "$DOMAIN" ]; then
    if [ -z "$IP" ]; then
        echo "    공인 IP 를 못 알아냈다. .env 에 DARKLAB_DOMAIN=<도메인> 을 넣고 다시 실행하라"
        exit 1
    fi
    # sslip.io 는 1-2-3-4.sslip.io 를 1.2.3.4 로 돌려준다. 도메인 없이 HTTPS 인증서를 받는 길이다.
    DOMAIN="${IP//./-}.sslip.io"
fi
# 오라클 우분투 이미지는 iptables 가 22 번 말고 전부 막는다. VCN 보안 목록과 별개다.
for port in 80 443; do
    sudo iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null \
        || sudo iptables -I INPUT 1 -p tcp --dport "$port" -j ACCEPT
done
if command -v netfilter-persistent >/dev/null; then
    sudo netfilter-persistent save >/dev/null 2>&1 || true
fi

say "7/8 HTTPS ($DOMAIN → 127.0.0.1:$PORT)"
# 대시보드는 127.0.0.1 에만 뜬다. 바깥에서는 caddy 의 HTTPS 로만 닿는다 —
# 주소에 토큰이 실리므로 평문 HTTP 로 열면 지나가는 누구나 토큰을 본다.
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$DOMAIN {
	encode gzip
	reverse_proxy 127.0.0.1:$PORT
}
EOF
sudo systemctl enable -q caddy
sudo systemctl restart caddy

say "8/8 서비스"
unit() { sudo tee "/etc/systemd/system/$1" >/dev/null; }

unit darklab-dash.service <<EOF
[Unit]
Description=Dark Lab dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY -m ai_trader.dashboard --port $PORT
Restart=always
RestartSec=10
# 화면의 시작 버튼이 띄운 매매 루프는 대시보드를 재시작해도 살아 있어야 한다.
KillMode=process
StandardOutput=append:$REPO/lab/dashboard.log
StandardError=append:$REPO/lab/dashboard.log

[Install]
WantedBy=multi-user.target
EOF

unit darklab-bot.service <<EOF
[Unit]
Description=Dark Lab telegram commands
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY -m ai_trader.telegramctl
Restart=always
RestartSec=10
StandardOutput=append:$REPO/lab/telegramctl.log
StandardError=append:$REPO/lab/telegramctl.log

[Install]
WantedBy=multi-user.target
EOF

# 서버는 사람 없이 재부팅된다(오라클 정기 점검 포함). 부팅하면 매매 루프를 다시 띄운다.
# 실계좌 주문은 여전히 .env 의 AI_TRADER_LIVE=1 이 있어야만 나간다.
unit darklab-autostart.service <<EOF
[Unit]
Description=Dark Lab trading loop — start at boot
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
KillMode=process
User=$RUN_USER
WorkingDirectory=$REPO
ExecStart=$PY -m ai_trader.engine start

[Install]
WantedBy=multi-user.target
EOF

unit darklab-learn.service <<EOF
[Unit]
Description=Dark Lab weekly learning (data refresh + autoresearch)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
Nice=10
ExecStart=$REPO/deploy/oracle/learn.sh
StandardOutput=append:$REPO/lab/learn.log
StandardError=append:$REPO/lab/learn.log
EOF

unit darklab-learn.timer <<EOF
[Unit]
Description=Dark Lab weekly learning — Saturday 10:00 KST

[Timer]
OnCalendar=Sat *-*-* 10:00:00 Asia/Seoul
Persistent=true

[Install]
WantedBy=timers.target
EOF

chmod +x "$REPO/deploy/oracle/learn.sh"
sudo systemctl daemon-reload
sudo systemctl enable -q darklab-dash darklab-autostart darklab-learn.timer
sudo systemctl restart darklab-dash
sudo systemctl start darklab-learn.timer
if [ -n "$(envval TELEGRAM_BOT_TOKEN)" ] && [ -n "$(envval TELEGRAM_CHAT_ID)" ]; then
    sudo systemctl enable -q darklab-bot
    sudo systemctl restart darklab-bot
else
    sudo systemctl disable -q --now darklab-bot 2>/dev/null || true
    echo "    텔레그램 값이 없어 봇은 끈다 (넣고 이 스크립트를 다시 돌리면 켜진다)"
fi

# 매매 루프: 안 돌고 있으면 지금 띄운다. 돌고 있으면 새 .env 로 다시 띄운다.
"$PY" -m ai_trader.engine stop >/dev/null 2>&1 || true
sudo systemctl restart darklab-autostart || {
    echo "    매매 루프가 안 떴다 — tail -50 $REPO/lab/engine.log"
}

say "점검 (조회만 — 주문은 안 낸다)"
"$PY" -m ai_trader.check || true

TOKEN="$(envval AI_TRADER_DASH_TOKEN)"
cat <<EOF

==================================================================
 대시보드 (폰·PC 어디서나):
   https://$DOMAIN/?t=$TOKEN

 토스증권 WTS > 설정 > Open API > 허용 IP 관리 에 이 IP 를 등록:
   ${IP:-<공인 IP 를 못 알아냈다>}

 실계좌 주문: .env 에서 AI_TRADER_LIVE=1 로 바꾸고 이 스크립트를 다시 실행.
 지금 모드: $("$PY" -c 'from ai_trader import engine; print(engine.status()["would_start_as"])')
==================================================================
EOF
