#!/usr/bin/env bash
# cdp-fleet-manager 一键安装 / 升级（Linux 或 WSL Ubuntu + systemd）
#
#   sudo ./scripts/install.sh              安装并启动
#   sudo ./scripts/install.sh --no-start   只安装文件，不启动服务
#
# 升级：重新执行一次即可；/etc/cdp-fleet-manager/config.yaml 不会被覆盖。

set -Eeuo pipefail

APP=cdp-fleet-manager
INSTALL_DIR=/opt/$APP
CONFIG_DIR=/etc/$APP
CONFIG_FILE=$CONFIG_DIR/config.yaml
SERVICE_FILE=/etc/systemd/system/$APP.service
LOG_DIR=/var/log/$APP
STATE_DIR=/var/lib/$APP
CLI=/usr/local/bin/cdp-fleet
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple

SERVICE_USER="" START=1 PIP_INDEX="" UI_PORT="" SKIP_DEPS=0
DISPLAY_ENV="" WAYLAND_ENV="" XDG_RUNTIME=""

log()  { printf '\033[1;32m[+]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<EOF
用法: sudo $0 [选项]
  --user NAME        运行服务的系统用户（默认: 执行 sudo 的用户）
  --no-start         只安装，不启动服务
  --pip-index URL    pip 镜像（默认官方源，失败后自动改用清华镜像重试）
  --port N           面板/API 端口（仅首次生成配置时生效，默认 8787）
  --display :N       覆盖 DISPLAY（WSLg 默认 :0）
  --skip-deps        跳过 Python 依赖安装
  -h, --help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)       SERVICE_USER="$2"; shift 2 ;;
    --pip-index)  PIP_INDEX="$2"; shift 2 ;;
    --port)       UI_PORT="$2"; shift 2 ;;
    --display)    DISPLAY_ENV="$2"; shift 2 ;;
    --no-start)   START=0; shift ;;
    --skip-deps)  SKIP_DEPS=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    *)            usage; die "未知参数: $1" ;;
  esac
done

# ---------------------------------------------------------------- preflight

[[ $EUID -eq 0 ]] || die "请用 sudo 运行：sudo $0"
[[ -f "$SRC_DIR/cdp_fleet/__init__.py" ]] || die "未找到源码目录：$SRC_DIR"
[[ "$(uname -s)" == "Linux" && -d /proc ]] || die "只支持 Linux / WSL"

PID1="$(ps -p 1 -o comm= 2>/dev/null || true)"
if [[ "$PID1" != "systemd" ]]; then
  die "PID 1 是「${PID1:-?}」而不是 systemd。WSL 里请先在 /etc/wsl.conf 写入:
  [boot]
  systemd=true
然后在 Windows 执行 wsl --shutdown，重新进入 WSL 后再运行本脚本。"
fi
command -v systemctl >/dev/null 2>&1 || die "缺少 systemctl"
command -v python3 >/dev/null 2>&1 || die "缺少 python3：sudo apt install -y python3"

# The Chrome windows must belong to an ordinary user (Chrome refuses to run as root
# without --no-sandbox, and the profiles must stay owned by that user).
if [[ -z "$SERVICE_USER" ]]; then
  SERVICE_USER="${SUDO_USER:-}"
fi
[[ -n "$SERVICE_USER" ]] || die "无法确定运行用户，请用 --user 指定（例如 --user \$USER）"
id "$SERVICE_USER" >/dev/null 2>&1 || die "用户 $SERVICE_USER 不存在"
SERVICE_UID="$(id -u "$SERVICE_USER")"
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
[[ "$SERVICE_UID" -ne 0 ]] || die "不要用 root 运行 Chrome，请用 --user 指定普通用户"
[[ -n "$SERVICE_HOME" ]] || die "无法获取用户 $SERVICE_USER 的主目录"

python3 - <<'PY' || die "需要 Python >= 3.10（当前 $(python3 -V 2>&1)）"
import sys
sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY

# sudo strips DISPLAY & friends: read them back from the shell that invoked sudo.
login_env() {
  local pid="${SUDO_PID:-}"
  [[ -n "$pid" && -r "/proc/$pid/environ" ]] || return 0
  python3 - "$pid" "$1" <<'PY' || return 0
import sys

pid, key = sys.argv[1], sys.argv[2].encode() + b"="
try:
    for item in open(f"/proc/{pid}/environ", "rb").read().split(b"\0"):
        if item.startswith(key):
            print(item[len(key):].decode("utf-8", "replace"))
            break
except OSError:
    pass
PY
}
DISPLAY_ENV="${DISPLAY_ENV:-$(login_env DISPLAY)}"
DISPLAY_ENV="${DISPLAY_ENV:-:0}"
WAYLAND_ENV="${WAYLAND_ENV:-$(login_env WAYLAND_DISPLAY)}"
WAYLAND_ENV="${WAYLAND_ENV:-wayland-0}"
XDG_RUNTIME="${XDG_RUNTIME:-$(login_env XDG_RUNTIME_DIR)}"
XDG_RUNTIME="${XDG_RUNTIME:-/run/user/$SERVICE_UID}"

if grep -qi microsoft /proc/version 2>/dev/null; then
  [[ -S /tmp/.X11-unix/X0 || -n "${WSL_DISTRO_NAME:-}" ]] || warn "WSLg 似乎不可用：有界面的 Chrome 窗口可能无法显示（可在配置里给实例设 headless: true）"
fi

log "安装目标：用户 $SERVICE_USER  目录 $INSTALL_DIR  配置 $CONFIG_FILE"

# ---------------------------------------------------------------- program files

log "复制程序文件"
mkdir -p "$INSTALL_DIR/scripts"
rm -rf "$INSTALL_DIR/cdp_fleet"
cp -r "$SRC_DIR/cdp_fleet" "$INSTALL_DIR/cdp_fleet"
find "$INSTALL_DIR/cdp_fleet" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true
cp "$SRC_DIR/requirements.txt" "$SRC_DIR/config.example.yaml" "$INSTALL_DIR/"
[[ -f "$SRC_DIR/README.md" ]] && cp "$SRC_DIR/README.md" "$INSTALL_DIR/"
cp "$SRC_DIR"/scripts/*.sh "$INSTALL_DIR/scripts/"
chown -R root:root "$INSTALL_DIR"

# ---------------------------------------------------------------- python environment

if [[ ! -x "$INSTALL_DIR/.venv/bin/python" ]]; then
  log "创建虚拟环境 $INSTALL_DIR/.venv"
  if ! python3 -m venv "$INSTALL_DIR/.venv" 2>/dev/null; then
    warn "python3 -m venv 失败，尝试安装 python3-venv"
    if command -v apt-get >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv >/dev/null 2>&1 || true
    fi
    python3 -m venv "$INSTALL_DIR/.venv" || die "创建虚拟环境失败：请先执行 apt install -y python3-venv"
  fi
fi
PY="$INSTALL_DIR/.venv/bin/python"

if [[ $SKIP_DEPS -eq 0 ]]; then
  log "安装 Python 依赖"
  "$PY" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || warn "pip 自身升级失败（忽略）"
  if ! "$PY" -m pip install --quiet -r "$INSTALL_DIR/requirements.txt" ${PIP_INDEX:+-i "$PIP_INDEX"}; then
    warn "官方源安装失败，改用清华镜像重试"
    "$PY" -m pip install --quiet -r "$INSTALL_DIR/requirements.txt" -i "$MIRROR" || die "依赖安装失败，请检查网络后重试"
  fi
fi
"$PY" -c "import fastapi, uvicorn, httpx, websockets, yaml, pydantic" >/dev/null 2>&1 || die "Python 依赖不完整"
"$PY" -m compileall -q "$INSTALL_DIR/cdp_fleet" || die "源码语法检查失败"

# ---------------------------------------------------------------- config and directories

mkdir -p "$CONFIG_DIR"
if [[ ! -f "$CONFIG_FILE" ]]; then
  log "生成配置 $CONFIG_FILE"
  sed "s#/home/pc#$SERVICE_HOME#g" "$SRC_DIR/config.example.yaml" > "$CONFIG_FILE"
  if [[ -n "$UI_PORT" ]]; then
    sed -i -E "s/^(  port: )8787[[:space:]]*$/\1$UI_PORT/" "$CONFIG_FILE"
  fi
else
  log "保留已有配置 $CONFIG_FILE"
fi
chown "$SERVICE_USER:$SERVICE_GROUP" "$CONFIG_FILE"
chmod 600 "$CONFIG_FILE"

mkdir -p "$LOG_DIR" "$STATE_DIR"
chown "$SERVICE_USER:$SERVICE_GROUP" "$LOG_DIR" "$STATE_DIR"

# ---------------------------------------------------------------- systemd unit and CLI

log "安装 systemd 单元 $SERVICE_FILE"
sed \
  -e "s#__SERVICE_USER__#$SERVICE_USER#g" \
  -e "s#__SERVICE_GROUP__#$SERVICE_GROUP#g" \
  -e "s#__INSTALL_DIR__#$INSTALL_DIR#g" \
  -e "s#__CONFIG_FILE__#$CONFIG_FILE#g" \
  -e "s#__DISPLAY__#$DISPLAY_ENV#g" \
  -e "s#__WAYLAND_DISPLAY__#$WAYLAND_ENV#g" \
  -e "s#__XDG_RUNTIME_DIR__#$XDG_RUNTIME#g" \
  "$SRC_DIR/systemd/cdp-fleet-manager.service" > "$SERVICE_FILE"
chmod 644 "$SERVICE_FILE"

cat > "$CLI" <<EOF
#!/usr/bin/env bash
# cdp-fleet CLI（由 $APP 的 install.sh 生成）
exec env PYTHONPATH="$INSTALL_DIR" "$INSTALL_DIR/.venv/bin/python" -m cdp_fleet "\$@"
EOF
chmod 755 "$CLI"

systemctl daemon-reload
systemctl enable "$APP" >/dev/null 2>&1 || warn "开机自启设置失败（WSL 重启后需手动 systemctl start $APP）"

UI_PORT_EFFECTIVE="$(CDP_FLEET_CONFIG="$CONFIG_FILE" PYTHONPATH="$INSTALL_DIR" "$PY" -c 'from cdp_fleet.config import load_config; print(load_config().server.port)')" \
  || die "读取配置 $CONFIG_FILE 失败，请检查 YAML 格式"

# ---------------------------------------------------------------- start and verify

health_ok() {
  CDP_FLEET_CONFIG="$CONFIG_FILE" PYTHONPATH="$INSTALL_DIR" "$PY" -c '
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
opener.open("http://127.0.0.1:%s/healthz" % sys.argv[1], timeout=2).read()
' "$1" >/dev/null 2>&1
}

if [[ $START -eq 1 ]]; then
  log "启动服务（会拉起配置里的常驻实例）"
  systemctl restart "$APP"
  healthy=0
  for _ in $(seq 1 40); do
    if health_ok "$UI_PORT_EFFECTIVE"; then healthy=1; break; fi
    sleep 1
  done
  if [[ $healthy -ne 1 ]]; then
    warn "服务在 40 秒内没有就绪，最近的日志："
    journalctl -u "$APP" -n 40 --no-pager >&2 || true
    exit 1
  fi
fi

echo
log "安装完成"
echo "  面板 / API ： http://127.0.0.1:$UI_PORT_EFFECTIVE   （在 Windows 浏览器里直接打开）"
echo "  查看状态   ： cdp-fleet list          实时日志： journalctl -u $APP -f"
echo "  配置文件   ： $CONFIG_FILE"
echo "  下一步     ： 1) 在各店铺弹出的 Chrome 窗口里登录京东商智（每店一次，登录态保存在各自的 profile）"
echo "                2) 在飞书群里添加自定义机器人，把 webhook 填到配置的 alerts.feishu.webhook_url 后重启服务"
echo "                3) 验收：bash $INSTALL_DIR/scripts/acceptance.sh"
if [[ $START -eq 1 ]]; then
  echo
  "$CLI" list || true
fi
