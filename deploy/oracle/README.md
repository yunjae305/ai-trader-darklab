# 오라클 무료 서버에 올리기

PC 를 켜 두지 않아도 서버가 매매하고, 폰·PC 어디서나 HTTPS 대시보드로 본다.
처음 한 번 30분쯤 걸린다. 그 뒤로는 서버가 알아서 돈다.

```
오라클 VM (Ubuntu 24.04)
 ├─ darklab-autostart   부팅하면 매매 루프를 띄운다 (재부팅·정기점검 뒤에도)
 ├─ darklab-dash        대시보드 127.0.0.1:8765 — 바깥에는 안 열린다
 ├─ caddy               https://<IP>.sslip.io → 대시보드 (인증서 자동)
 ├─ darklab-bot         텔레그램 /status /positions /stop (값이 있을 때만)
 └─ darklab-learn.timer 매주 토 10:00 KST — 일봉 갱신 → autoresearch 가 policy.md 를 고쳐 써 본다
```

## 무엇을 넣으면 무엇이 되나

| 넣은 것 | 되는 것 |
|---|---|
| 토스 키만 | 국내·해외 **실시세 + 자동매매** (판단은 퀀트 점수 규칙). 학습은 **안 된다** |
| 토스 키 + `ANTHROPIC_API_KEY` | LLM 이 판단하고, 매 사이클 배운 것을 남기고, **매주 정책을 고쳐 쓴다** |
| 토스 키 + Claude 구독 (`CLAUDE_CODE_OAUTH_TOKEN`) | 위와 같다. API 요금 대신 구독 한도 안에서 돈다 |

"점점 학습"은 LLM 이 있어야 성립한다. 퀀트 점수는 사람이 정한 임계값이라 이 랩은 그 결과로
정책을 고치지 않는다 (README 의 `quant-fallback` 참고). 키 없이 시작해서 나중에 넣어도 된다.

**실계좌 주문은 `AI_TRADER_LIVE=1` 일 때만 나간다.** 기본값 0 이면 토스 실시세로 자체 장부에서
모의로 돈다 — 먼저 며칠 이렇게 돌려 보고 대시보드로 확인한 뒤 1 로 바꾸는 것을 권한다.
토스에는 모의투자 서버가 없다. 1 이 되는 순간 진짜 돈이다.

## 1. 서버 만들기 (오라클 콘솔)

1. [cloud.oracle.com](https://cloud.oracle.com) 가입 (Always Free). 홈 리전은 **서울** 또는 춘천.
2. **Compute → Instances → Create instance**
   - Image: **Canonical Ubuntu 24.04**
   - Shape: **VM.Standard.A1.Flex** (Ampere ARM) — 1 OCPU / 6GB 면 충분하다. 무료 한도는 4 OCPU / 24GB.
     A1 이 "용량 부족"으로 안 만들어지면 **VM.Standard.E2.1.Micro** (1GB) 도 된다 — 설치가 스왑 2GB 를 붙인다.
   - SSH 키: "Generate a key pair" 로 받아 두거나 내 공개키를 붙여 넣는다.
3. **공인 IP 를 고정**한다. 토스 허용 IP 에 등록할 값이라 바뀌면 전부 403 이 된다.
   Instance → Attached VNICs → IPv4 Addresses → Edit → **Reserved public IP** (무료 1개).
4. **80, 443 포트 열기**: Instance 의 Subnet → Security List → **Add Ingress Rules**
   - Source CIDR `0.0.0.0/0`, TCP, Destination Port `80` / 한 번 더 `443`
   - (서버 안의 iptables 는 설치 스크립트가 연다. 둘 다 열려야 한다.)

## 2. 설치 (SSH 로 접속해서)

```bash
ssh -i <받은키> ubuntu@<공인IP>

git clone https://github.com/<계정>/ai-trader-darklab.git
cd ai-trader-darklab
bash deploy/oracle/install.sh
```

끝나면 대시보드 주소와 토스에 등록할 IP 가 나온다. 이 시점에는 키가 없어 합성 시장으로 돈다.

## 3. 키 넣기

```bash
nano .env
```

| 변수 | 어디서 |
|---|---|
| `TOSS_CLIENT_ID` / `TOSS_CLIENT_SECRET` | 토스증권 PC 웹(WTS) → 설정 → Open API → 발급 |
| `ANTHROPIC_API_KEY` | console.anthropic.com → API Keys (종량제) |
| `CLAUDE_CODE_OAUTH_TOKEN` (구독제) | 서버에서 `~/.local/bin/claude setup-token` → 브라우저로 구독 계정 로그인 → 나온 토큰. API 키와 둘 중 하나만 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` (선택) | 체결·손절·킬스위치 알림. `python -m ai_trader.telegram --chat-id` |

그리고 **토스 WTS → 설정 → Open API → 허용 IP 관리** 에 서버 공인 IP 를 등록한다.
안 하면 모든 호출이 403 이다.

저장했으면 다시:

```bash
bash deploy/oracle/install.sh
```

`.env` 를 바꿀 때마다 이것을 다시 돌린다. 서비스와 매매 루프가 새 값으로 다시 뜬다.
마지막에 나오는 `점검` 표에서 `KR 주문` / `US 주문` 이 ✓ 이면 된다.

## 4. 폰·PC 에서 보기

설치가 출력한 `https://<IP>.sslip.io/?t=<토큰>` 을 연다. 폰에서는 브라우저 메뉴의
**홈 화면에 추가**를 하면 앱처럼 열린다. 토큰을 잊었으면:

```bash
grep AI_TRADER_DASH_TOKEN .env
```

토큰이 곧 열쇠다 — 이 주소를 아는 사람은 잔고를 보고 매매 루프를 세우고 켤 수 있다.
(실계좌 전환은 `.env` 에서만 된다. 화면 버튼으로는 못 켠다.) 새어 나갔으면 `.env` 에서
`AI_TRADER_DASH_TOKEN` 줄을 지우고 설치를 다시 돌리면 새 토큰이 나온다.

## 국장·미장 같이 돌리기

`.env.example` 의 `AI_TRADER_UNIVERSE` 에 국내 10종목과 미국 10종목이 같이 들어 있다.
설치가 이것을 복사하므로 처음부터 두 시장을 다 본다. 6자리 숫자는 국장, 영문 티커는 미장이다.

**24시간 돈다.** 토스가 주문을 받는 세션이면 정규장이 아니어도 매매한다. 세션 시각은 토스 장 운영
달력에서 읽으므로 서머타임·휴장일이 자동으로 맞는다.

| 시각 (KST, 평일) | 국장 | 미장 |
|---|---|---|
| 07:00 ~ 08:00 | — | — (유일하게 둘 다 쉰다) |
| 08:00 ~ 09:00 | 프리마켓 (NXT) | — |
| 09:00 ~ 15:30 | 정규장 | 데이마켓 (~16:50) |
| 15:30 ~ 20:00 | 애프터마켓 (NXT) | 프리마켓 (17:00~) |
| 20:00 ~ 07:00 | — | 프리 → 정규장(23:30, 서머타임 22:30) → 애프터 |

| | 국장 | 미장 |
|---|---|---|
| 주문 | 토스 지정가, 정수 주식 | 토스 지정가(정수) / 시장가 금액주문(소수점) |
| 자본 상한 | 전체의 50% | 전체의 50% |

- 루프는 그 순간 **열린 시장의 종목만** 판단하고 주문한다. 닫힌 시장 종목은 어제 종가라 건드리지 않는다.
- 감시는 주기가 없다 — 토스 웹소켓 체결이 올 때마다 손절 -15%·익절·급변을 잰다 (LLM 호출 없음).
  사건이 나면 15분을 기다리지 않고 바로 AI 판단을 깨운다. 열린 시장의 보유만 본다.
- 판단은 15분마다라 하루 약 90번 LLM 을 부른다 (국장·미장 정규장만 돌 때 약 50번의 2배쯤). 비용이 부담되면
  `.env` 의 `AI_TRADER_CYCLE_SECONDS` 를 늘린다 (예: 1800 = 30분).
- **시간외 세션은 거래가 얇다.** 호가 차이가 크고 지정가가 안 닿을 수 있다. 안 닿은 주문은
  보유로 적히지 않고, 매일 08:00 장이 다시 열릴 때 원장과 맞춘다.
- 국장 프리·애프터(NXT)는 넥스트레이드 상장 종목만 체결된다. 아닌 종목 주문은 거절되어 기록만 남는다.
- 미장 소수점(금액) 주문은 정규장에만, 마감 1시간 전까지만 받는다. 시간외의 소수점 주문은 거절된다.

**원화·달러 확인이 한 번 필요하다.** 토스 API 에는 환전 주문이 없고, 통화별로 따로 쓰는
매수가능금액만 준다. 키를 넣고 나오는 점검 표의 `KR 잔고 주문가능` 과 `US 잔고 주문가능` 을 보라.

- `US 주문가능` 이 0 이면 → 원화로는 미장을 못 산다. 토스 앱에서 달러로 환전해 두면 산다.
- `US 주문가능 × 환율` 이 `KR 주문가능` 과 거의 같으면 → 토스가 원화를 달러로 바꿔 보여주는 것이다.
  이 경우 장부가 현금을 두 번 셀 수 있으니 **실계좌로 넘어가기 전에 알려 달라.**

## 5. 실계좌로 넘어가기

```bash
sed -i 's/^AI_TRADER_LIVE=.*/AI_TRADER_LIVE=1/' .env
bash deploy/oracle/install.sh
```

출력 마지막 줄 `지금 모드` 가 `실계좌 — 토스 (국내·해외)` 이면 실계좌다.
사람이 정한 경계(종목당 손절 -15%, 당일 -7% 킬스위치, 슬리브 20% 상한)는 그대로 걸린다.
처음에는 `AI_TRADER_START_CASH` 와 상관없이 **계좌에 넣어 둔 돈이 곧 운용 자본**이다 —
작은 금액으로 시작하라.

## 학습은 어떻게 쌓이나

| 언제 | 무엇이 | 어디에 남나 |
|---|---|---|
| 매 사이클 (15분) | LLM 이 판단하고, 과거 자기 판단의 결과를 되돌려 받는다. 배운 것을 한 줄 남긴다 | `research/decisions.jsonl`, `cycles.jsonl` |
| 매주 토 10:00 | 실제 일봉을 새로 받고, 연구원 LLM 이 운용 기록만 근거로 `policy.md` 를 고쳐 쓴다. 30일 백테스트로 재서 좋아지면 남기고 아니면 되돌린다 | `lab/policy.md`, `research/experiments.jsonl`, `lab/learn.log` |

주간 학습은 백테스트 1회에 LLM 을 약 30번 부른다. 기준선 1회 + 제안 3회라 **주당 약 120번**이다.
API 키면 비용은 console.anthropic.com 의 Usage 에서 확인하라. 구독제면 매매 판단(하루 약 90번)과
학습이 같은 구독 한도를 쓴다. 한도에 걸리면 그 사이클은 매매를 쉬고(손절·익절 감시는 계속 돈다),
한도가 풀리면 다시 판단한다. 모자라면 `AI_TRADER_CYCLE_SECONDS` 를 늘리거나 `AI_TRADER_MODEL` 을 가벼운 모델로 바꾼다. 첫 학습을 지금 바로 돌려 보려면:

```bash
sudo systemctl start darklab-learn     # 끝날 때까지 수십 분
tail -f lab/learn.log
```

## 운영

```bash
systemctl status darklab-dash darklab-autostart caddy --no-pager   # 다 active 면 정상
.venv/bin/python -m ai_trader.engine status                       # 매매 루프
.venv/bin/python -m ai_trader.engine stop                         # 매매 정지 (화면 버튼과 같다)
sudo systemctl disable darklab-autostart                          # 부팅 시 자동 시작 끄기
systemctl list-timers darklab-learn.timer                         # 다음 학습 시각

tail -f lab/engine.log        # 매매 루프
tail -f lab/dashboard.log     # 대시보드
tail -f lab/learn.log         # 주간 학습
```

코드를 받아 올 때:

```bash
git pull && bash deploy/oracle/install.sh
```

## 막혔을 때

| 증상 | 원인 / 할 일 |
|---|---|
| 대시보드 주소가 안 열린다 | VCN 보안 목록에 80·443 이 없다 (1-4). `sudo journalctl -u caddy -n 50` 에 인증서 오류가 보이면 거의 이것이다 |
| 토스 호출이 전부 403 | 허용 IP 미등록, 또는 공인 IP 가 바뀌었다 (1-3 의 Reserved IP) |
| 국내 주문 `investor-exchange-not-integrated` | 토스 앱에서 투자자 지시 거래소 설정을 **통합(SOR)** 으로 바꾼다 |
| `prerequisite-required` | 토스 앱에서 해당 상품의 약관 동의·교육 이수를 마친다 (해외주식 등) |
| A1 인스턴스가 "Out of capacity" | 다른 가용 도메인(AD)으로 다시 시도하거나 E2.1.Micro 로 시작한다 |
| 재부팅 뒤 매매가 안 돈다 | `systemctl status darklab-autostart` 와 `tail lab/engine.log`. 장이 닫혀 있으면 루프는 떠 있되 사이클을 건너뛴다 — 정상이다 |

다른 방법: 대시보드를 인터넷에 열고 싶지 않으면 Tailscale 을 서버와 폰에 깔고
`http://<tailscale-IP>:8765/?t=<토큰>` 으로 붙는다. 이때는 `darklab-dash` 를 `--lan` 으로 띄워야 한다.
