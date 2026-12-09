#!/usr/bin/env bash
# 卸载 cdp-fleet-manager
#
#   sudo ./scripts/uninstall.sh            停服务、删 systemd 单元和 CLI（保留程序、配置、profile）
#   sudo ./scripts/uninstall.sh --purge    额外删除程序、配置、日志（profile 目录里的登录态仍保留）

set -Eeuo pipefail

APP=cdp-fleet-manager
PURGE=0
[[ $# -gt 0 && "$1" == "--purge" ]] && PURGE=1

die() { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "请用 sudo 运行：sudo $0 ${1:-}"

CONFIG_FILE=/etc/$APP/config.yaml
PY=/opt/$APP/.venv/bin/python

systemctl disable --now "$APP" 2>/dev/null || true
rm -f "/etc/systemd/system/$APP.service" /usr/local/bin/cdp-fleet
systemctl daemon-reload

if [[ $PURGE -eq 1 ]]; then
  # Stop any Chrome that still uses a fleet profile before the config that names them is gone.
  if [[ -x "$PY" && -f "$CONFIG_FILE" ]]; then
    ROOT="$(CDP_FLEET_CONFIG="$CONFIG_FILE" PYTHONPATH=/opt/$APP "$PY" -c 'from cdp_fleet.config import load_config; print(load_config().paths.profile_root)' 2>/dev/null || true)"
    if [[ -n "$ROOT" ]]; then
      pkill -f -- "--user-data-dir=$ROOT/jd" 2>/dev/null || true
    fi
  fi
  rm -rf "/opt/$APP" "/etc/$APP" "/var/log/$APP" "/var/lib/$APP"
  echo "已删除程序、配置、日志和运行时状态。"
  echo "注意：店铺 profile 目录（cdp-profiles，含登录态）没有删除，确认不要了再手动处理。"
else
  echo "已停止并移除 systemd 单元与 CLI。程序（/opt/$APP）、配置和 profile 均已保留。"
  echo "要彻底删除请执行：sudo $0 --purge"
fi
