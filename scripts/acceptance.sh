#!/usr/bin/env bash
# cdp-fleet-manager 验收脚本：对照任务里的 5 条验收标准逐项检查
#
#   bash scripts/acceptance.sh                  # ① 一条命令拉起 5 店  ② 面板可见  ③ API 返回端口与登录态
#                                               # ④ kill 后 10 秒内自动拉起  ⑤ 模拟登录过期发飞书告警
#   bash scripts/acceptance.sh --with-guard     # 额外验证内存守护（⑥，会短暂停掉不活跃实例）
#   bash scripts/acceptance.sh --store 31       # ④ 指定要 kill 的店铺（默认取第一个运行中的常驻实例）
#
# 用运行服务的同一个用户执行（④ 需要结束自己名下的 Chrome 进程）。只需要 python3，不依赖 curl/jq。

set -Eeuo pipefail

BASE="${CDP_FLEET_URL:-}" TOKEN="${CDP_FLEET_TOKEN:-}" STORE_KILL="" WITH_GUARD=0

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)     BASE="$2"; shift 2 ;;
    --token)   TOKEN="$2"; shift 2 ;;
    --store)   STORE_KILL="$2"; shift 2 ;;
    --with-guard) WITH_GUARD=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# ---------------------------------------------------------------- helpers

api() {
  # api METHOD PATH [BODY]  -> 响应体；HTTP 错误时退出码 22，连不上退出码 7
  python3 - "$BASE$2" "$1" "${3:-}" "$TOKEN" <<'PY'
import sys, urllib.error, urllib.request

url, method, body, token = sys.argv[1:5]
data = body.encode() if body else None
headers = {"Accept": "application/json", "User-Agent": "cdp-fleet-acceptance"}
if body:
    headers["Content-Type"] = "application/json"
if token:
    headers["X-Api-Token"] = token
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=240) as resp:
        sys.stdout.write(resp.read().decode("utf-8", "replace"))
except urllib.error.HTTPError as exc:
    sys.stderr.write(f"HTTP {exc.code} {method} {url}: {exc.read().decode('utf-8', 'replace')[:300]}\n")
    sys.exit(22)
except Exception as exc:
    sys.stderr.write(f"无法连接 {url}: {exc}\n")
    sys.exit(7)
PY
}

jget() {
  # jget JSON PYTHON_EXPR  -> 用 d 表示解析后的 JSON，求值表达式
  python3 -c 'import json, sys; d = json.loads(sys.argv[1]); print(eval(sys.argv[2]))' "$1" "$2"
}

jrun() {
  # jrun JSON PYTHON_PROGRAM -> 用 d 表示解析后的 JSON，执行多行语句，取它 print 的结果
  python3 -c 'import json, sys; d = json.loads(sys.argv[1]); exec(sys.argv[2])' "$1" "$2"
}

FAILED=0 WARNS=0
pass() { echo "  [PASS] $*"; }
warn() { echo "  [WARN] $*"; WARNS=$((WARNS + 1)); }
fail() { echo "  [FAIL] $*"; FAILED=$((FAILED + 1)); }

# ---------------------------------------------------------------- connect

if [[ -z "$BASE" ]]; then
  if command -v cdp-fleet >/dev/null 2>&1 && BASE="$(cdp-fleet base-url 2>/dev/null)"; then
    :
  else
    BASE="http://127.0.0.1:8787"
  fi
fi
BASE="${BASE%/}"

echo "cdp-fleet-manager 验收  管理服务: $BASE"
echo

if ! api GET /healthz >/dev/null; then
  echo "管理服务不可用。请先完成安装并确认服务已启动：sudo systemctl status cdp-fleet-manager" >&2
  exit 7
fi

# ---------------------------------------------------------------- ① 一条命令拉起 5 店实例

echo "① 一条命令拉起 5 店实例（POST /api/instances/start-all）"
resp="$(api POST "/api/instances/start-all?scope=persistent" '{}')" || resp=""
if [[ -z "$resp" ]]; then
  fail "start-all 请求失败"
else
  running="$(jget "$resp" "sum(1 for i in d['instances'] if i['state'] == 'running')")"
  total="$(jget "$resp" "len(d['instances'])")"
  jget "$resp" "'\n'.join('         店铺 %s  %s  端口 %s  pid %s%s' % (i['store'], i['state'], i['port'], i.get('pid') or '-', ('  错误: ' + str(i['last_error'])) if i.get('last_error') else '') for i in d['instances'])" | sed 's/^/ /'
  if [[ "$total" -ge 1 && "$running" -eq "$total" ]]; then
    pass "一条命令拉起 $running 个常驻实例，全部运行中"
  else
    fail "$running/$total 个实例运行中（start-all 会等待每个实例就绪或失败）"
  fi
fi
echo

# ---------------------------------------------------------------- ② 面板可见全部实例状态

echo "② 面板可见全部实例状态（GET / 与 GET /api/instances）"
page="$(api GET /)" || page=""
all="$(api GET /api/instances)" || all=""
count="$(jget "$all" "len(d['instances'])")"
complete="$(jget "$all" "all('port' in i and 'state' in i and i.get('login_state', {}).get('status') for i in d['instances'])")"
system="$(jget "$all" "'内存 %s/%s MB（%s%%）' % (d['system']['mem_used_mb'], d['system']['mem_total_mb'], d['system']['mem_usage_pct'])")"
jget "$all" "'\n'.join('         店铺 %-4s %-8s %-7s 端口 %-5s 登录态 %-12s 店铺名 %s  页签 %-4s 内存 %s MB  最后探活 %s' % (i['store'], i['mode'], i['state'], i['port'], i['login_state']['status'], i['login_state'].get('shop_name') or '-', i.get('tabs') if i.get('tabs') is not None else '-', i.get('memory_mb') if i.get('memory_mb') is not None else '-', i.get('last_seen_at') or '-') for i in d['instances'])" | sed 's/^/ /'
echo "         $system"
if [[ "$count" -ge 1 && "$complete" == "True" ]] && grep -qi "CDP Fleet Manager" <<<"$page"; then
  pass "面板页面可访问（浏览器打开 $BASE/），$count 个实例的端口/状态/登录态齐全"
else
  fail "面板页面或实例数据不完整（页面 ${#page} 字节，实例 $count 个，字段齐全: $complete）"
fi
echo

# ---------------------------------------------------------------- ③ API 返回各店端口与登录态

echo "③ API 返回各店端口与登录态（GET /api/instances/{store}/login_state）"
ok_ports=1
for store in $(jget "$all" "' '.join(i['store'] for i in d['instances'])"); do
  ls_json="$(api GET "/api/instances/$store/login_state")" || ls_json=""
  one="$(api GET "/api/instances/$store")" || one=""
  status="$(jget "$ls_json" "d.get('status', '')")"
  port="$(jget "$one" "d['instance'].get('port')")"
  cdp="$(jget "$one" "d['instance'].get('cdp_url')")"
  name="$(jget "$ls_json" "d.get('shop_name') or '-'")"
  printf '         店铺 %-4s 端口 %-5s CDP %-26s 登录态 %-12s 店铺名 %s\n' "$store" "$port" "$cdp" "$status" "$name"
  if [[ -z "$status" || -z "$port" || "$port" == "None" ]]; then ok_ports=0; fi
done
if [[ $ok_ports -eq 1 ]]; then
  pass "每个店铺都能查到端口与登录态（采集脚本可用 cdp-fleet port <店号> / GET /api/instances/<店号> 取端口）"
else
  fail "有店铺查不到端口或登录态"
fi
echo

# ---------------------------------------------------------------- ④ kill 一个实例后 10 秒内自动拉起

echo "④ kill 一个实例后 10 秒内自动拉起"
if [[ -z "$STORE_KILL" ]]; then
  STORE_KILL="$(jget "$all" "next((i['store'] for i in d['instances'] if i['state'] == 'running'), '')")"
fi
if [[ -z "$STORE_KILL" ]]; then
  fail "没有运行中的实例可用于 kill 测试"
else
  kill_result="$(python3 - "$BASE" "$TOKEN" "$STORE_KILL" <<'PY'
import json, os, sys, time, urllib.request

base, token, store = sys.argv[1:4]
headers = {"X-Api-Token": token} if token else {}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def instance():
    req = urllib.request.Request(f"{base}/api/instances/{store}", headers=headers)
    with opener.open(req, timeout=10) as resp:
        return json.loads(resp.read())["instance"]

before = instance()
if before["state"] != "running" or not before.get("pid"):
    print(f"NORUN|{before['state']}")
    sys.exit(0)
old_pid = before["pid"]
os.kill(old_pid, 9)                      # 模拟实例被强杀
started = time.monotonic()
while time.monotonic() - started < 30:
    time.sleep(0.4)
    now = instance()
    if now["state"] == "running" and now.get("pid") and now["pid"] != old_pid:
        print(f"OK|{time.monotonic() - started:.1f}|{old_pid}|{now['pid']}|{now.get('restarts')}")
        sys.exit(0)
print(f"TIMEOUT|{time.monotonic() - started:.1f}")
PY
)" || kill_result=""
case "$kill_result" in
  OK\|*)
    IFS='|' read -r _ elapsed old_pid new_pid restarts <<<"$kill_result"
    echo "         kill -9 $old_pid → 新进程 $new_pid（累计自动重启 $restarts 次），耗时 ${elapsed}s"
    if awk -v e="$elapsed" 'BEGIN { exit !(e < 10) }'; then
      pass "店铺 $STORE_KILL 被强杀后 ${elapsed}s 内自动拉起（要求 < 10s）"
    else
      fail "店铺 $STORE_KILL 自动拉起耗时 ${elapsed}s，超过 10s"
    fi
    ;;
  *)
    fail "店铺 $STORE_KILL 的自动拉起验证未通过：$kill_result"
    ;;
esac
fi
echo

# ---------------------------------------------------------------- ⑤ 模拟登录过期能发飞书告警

echo "⑤ 模拟登录过期能发飞书告警（POST .../login_state/simulate）"
STORE_ALERT="${STORE_KILL:-41}"
api POST "/api/instances/$STORE_ALERT/login_state/simulate" '{"status": "expired"}' >/dev/null || true
alerts="$(api GET "/api/alerts?limit=30")" || alerts="{}"
verdict="$(jrun "$alerts" """
hit = next((a for a in d.get('alerts', []) if a['kind'] == 'login_expired' and a.get('store') == '$STORE_ALERT' and a.get('simulated')), None)
print('NONE') if hit is None else print('|'.join([
    'FEISHU' if any(c.get('channel') == 'feishu' and c.get('ok') for c in hit['deliveries']) else
    ('FEISHU_FAIL' if any(c.get('channel') == 'feishu' for c in hit['deliveries']) else 'LOCAL'),
    hit['text'],
    '; '.join('%s:%s' % (c.get('channel'), c.get('detail', '')) for c in hit['deliveries']),
]))
""")"
IFS='|' read -r verdict_kind alert_text delivery <<<"$verdict"
echo "         告警文本: $alert_text"
case "$verdict_kind" in
  FEISHU)       pass "飞书 webhook 已接收告警，请到群里核对" ;;
  FEISHU_FAIL)  fail "webhook 已调用但飞书拒绝：$delivery" ;;
  LOCAL)        warn "告警已生成并记录，但未外发：没有配置飞书 webhook。请在配置里填 alerts.feishu.webhook_url（或环境变量 CDP_FLEET_FEISHU_WEBHOOK_URL）后重启服务再跑本项" ;;
  *)            fail "没有找到店铺 $STORE_ALERT 的模拟过期告警" ;;
esac
state_now="$(jget "$(api GET "/api/instances/$STORE_ALERT/login_state")" "d.get('status')")"
api DELETE "/api/instances/$STORE_ALERT/login_state/simulate" >/dev/null || true
state_after="$(jget "$(api GET "/api/instances/$STORE_ALERT/login_state")" "d.get('status')")"
echo "         登录态：模拟期间 $state_now → 清除模拟后 $state_after"
echo

# ---------------------------------------------------------------- ⑥ 内存守护（可选）

if [[ $WITH_GUARD -eq 1 ]]; then
  echo "⑥ 内存守护：模拟 WSL 内存 85%（POST /api/system/memory-simulate）"
  api POST /api/system/memory-simulate '{"usage_pct": 85}' >/dev/null
  guard_result="NONE"
  for _ in $(seq 1 20); do
    sleep 1
    guard_result="$(jrun "$(api GET /api/instances)" """
stopped = [i for i in d['instances'] if i.get('stopped_by') == 'guard']
running = [i for i in d['instances'] if i['state'] == 'running']
inactive = sum(1 for i in running if not i.get('active'))
if stopped:
    print('|'.join('%s(%s)' % (i['store'], i['mode']) for i in stopped))
elif not running:
    print('NONE_RUNNING')
elif inactive:
    print('INACTIVE:%d' % inactive)
else:
    print('ALL_ACTIVE')
""")"
    if [[ "$guard_result" != INACTIVE:* ]]; then break; fi
  done
  if [[ "$guard_result" == NONE_RUNNING ]]; then
    warn "没有运行中的实例，无法验证内存守护（先确认 ① 通过）"
  elif [[ "$guard_result" == ALL_ACTIVE ]]; then
    warn "全部实例都在活跃窗口内（刚被 API 触碰），守护不会停它们；等 ondemand.active_window 秒后重跑本项"
  elif [[ "$guard_result" == NONE ]]; then
    fail "模拟内存 85% 后 20 秒内没有实例被守护停止"
  else
    pass "内存超阈值后停掉了不活跃实例：$guard_result"
  fi
  api DELETE /api/system/memory-simulate >/dev/null
  if [[ "$guard_result" != NONE_RUNNING ]]; then
    restored="WAIT"
    for _ in $(seq 1 60); do
      restored="$(jget "$(api GET /api/instances)" "'OK' if all(i['state'] == 'running' for i in d['instances'] if i['mode'] == 'persistent' and i.get('desired_up')) and any(i['mode'] == 'persistent' for i in d['instances']) else 'WAIT'")"
      if [[ "$restored" == OK ]]; then break; fi
      sleep 1
    done
    if [[ "$restored" == OK ]]; then
      pass "内存回落后常驻实例已全部恢复运行（按需实例保持停止，等下次调用再启动）"
    else
      fail "内存回落后 60 秒内常驻实例没有全部恢复"
    fi
  fi
  echo
fi

# ---------------------------------------------------------------- summary

echo "================ 验收结果 ================"
if [[ $FAILED -eq 0 ]]; then
  echo "全部通过（$WARNS 项提醒）"
  exit 0
fi
echo "有 $FAILED 项未通过（$WARNS 项提醒）"
exit 1
