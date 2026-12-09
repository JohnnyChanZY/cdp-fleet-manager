# CDP Fleet Manager

一店一常驻 Chrome 实例的管理服务。为每个店铺维护一个独立的 Chrome（各自 `--user-data-dir` + CDP 端口，cookie 隔离且持久），负责启动 / 停止 / 重启、崩溃自动拉起、WSL 内存守护、登录态巡检与飞书告警，并提供状态面板和 REST API。

取代「单浏览器切换登录采集多店」：不再切店，也就没有切店滑块；各店可以并行采集。

```
                 ┌──────────────────────────────────────────────┐
  浏览器  ──────▶│  Web 面板  http://127.0.0.1:8787             │
  采集脚本 ─────▶│  REST API  /api/instances/{店号} → 端口/登录态 │
                 │                                              │
  飞书群  ◀──────│  守护循环：崩溃重拉 · 内存守护 · 登录态巡检    │
                 └───┬──────────┬──────────┬──────────┬─────────┘
                     │ CDP 9241 │ CDP 9231 │ CDP 9216 │   ...
                 ┌───▼──────┐ ┌─▼────────┐ ┌▼─────────┐
                 │ Chrome   │ │ Chrome   │ │ Chrome   │   每店一个常驻进程
                 │ jd41     │ │ jd31     │ │ jd16     │   profile 在 /home/pc/cdp-profiles/
                 └──────────┘ └──────────┘ └──────────┘
```

技术栈：Python 3.10+ / FastAPI / 原生 HTML+JS 单页 / systemd，运行于 WSL Ubuntu。

## 功能对照

| 需求 | 实现 |
| --- | --- |
| 实例管理 | `POST /api/instances/{店号}/start\|stop\|restart`，或 `cdp-fleet start/stop/restart <店号>`。启动参数固定含 `--remote-debugging-port --user-data-dir --no-first-run --no-proxy-server --disable-gpu`。支持 `persistent`（常驻）与 `ondemand`（按需）两种模式 |
| 状态面板 | 单页 Web，每实例显示 端口 / 运行状态 / 登录店铺名 / 页签数 / 内存 MB / 最后探活时间，另有 WSL 内存占用条与告警列表 |
| 登录态巡检 | 每 5 分钟经 CDP 读取实例内 `jdsz.jd.com` 页头的店铺名；登录过期、账号不符、识别不出都会告警到飞书群 |
| 守护 | 实例崩溃后下一轮巡视（1 秒内）即重拉，实测几秒内恢复；WSL 内存占用 ≥ 80% 时停掉不活跃实例（profile 不删），回落到 ≤ 70% 后恢复 |
| REST API | `GET /api/instances`、`POST /api/instances/{店号}/start\|stop`、`GET /api/instances/{店号}/login_state`，采集脚本从这里查端口 |
| 端口规划 | 41→9241、31→9231、16→9216、05→9205、06→9206、104→9204；profile `/home/pc/cdp-profiles/jd{店号}`；锁文件 `/home/pc/.openclaw/workspace/tmp/cdp-jd{店号}.lock` |

## 快速开始

前置条件：WSL2 Ubuntu、已启用 systemd、Chrome for Testing 已放在 `/home/pc/tools/chrome-cft/chrome-linux64/chrome`。

```bash
git clone https://github.com/JohnnyChanZY/cdp-fleet-manager.git
cd cdp-fleet-manager
sudo ./scripts/install.sh
```

这一条命令会：复制程序到 `/opt/cdp-fleet-manager` → 建虚拟环境并装依赖 → 生成 `/etc/cdp-fleet-manager/config.yaml`（已存在则保留）→ 安装并启动 systemd 服务 → 服务自动拉起 5 个常驻实例 → 打印面板地址。

```text
  面板 / API ： http://127.0.0.1:8787   （在 Windows 浏览器里直接打开）
  查看状态   ： cdp-fleet list
  日志       ： journalctl -u cdp-fleet-manager -f      Chrome 自身日志：/var/log/cdp-fleet-manager/jd{店号}.log
```

接下来两件事：

1. **登录**：每个店铺会弹出一个 Chrome 窗口，在里面登录京东商智（每店一次）。登录态保存在各自的 profile 目录，重启实例、重启 WSL 都不会丢。
2. **告警**：在飞书群里添加「自定义机器人」，把 webhook 填到配置的 `alerts.feishu.webhook_url`（或用环境变量 `CDP_FLEET_FEISHU_WEBHOOK_URL`），然后 `sudo systemctl restart cdp-fleet-manager`。

常用操作：

```bash
sudo systemctl status | restart | stop cdp-fleet-manager     # stop 会连同 Chrome 实例一起优雅关闭
cdp-fleet check                                             # 部署自检：systemd / Chrome / 端口 / 目录 / webhook / 显示
cdp-fleet list --watch                                      # 实时状态表
sudo ./scripts/install.sh                                   # 升级：重新执行，配置不覆盖
sudo ./scripts/uninstall.sh [--purge]                       # 卸载（profile 目录里的登录态永远不自动删）
```

## 命令行

| 命令 | 说明 |
| --- | --- |
| `cdp-fleet list [--watch] [--json]` | 全部实例状态 |
| `cdp-fleet start <店号\|all>` / `stop <店号\|all>` / `restart <店号>` | 启停实例（`start all` = 所有常驻实例，加 `--all` 连按需实例） |
| `cdp-fleet login <店号>` | 登录态；已登录退出码 0，否则 1 |
| `cdp-fleet probe <店号>` | 立即巡检一次登录态 |
| `cdp-fleet port <店号>` / `cdp-fleet url <店号>` | 只输出端口 / `http://127.0.0.1:端口`，给采集脚本用 |
| `cdp-fleet simulate <店号> expired\|logged_in\|...\|clear` | 模拟登录态（验收用），走真实告警通道 |
| `cdp-fleet alerts [--limit N]` | 告警记录 |
| `cdp-fleet calibrate <店号>` | 打印商智页头的候选节点，用来校准店铺名选择器 |
| `cdp-fleet config show\|path` | 脱敏后的配置 / 配置文件位置 |
| `cdp-fleet check` | 部署自检 |
| `cdp-fleet serve` | 前台运行服务（systemd 单元内部使用） |

`cdp-fleet port/url` 在实例未运行时退出码为 3，采集脚本可据此先 `cdp-fleet start <店号>` 再重试。

## REST API

默认监听 `127.0.0.1:8787`，返回 JSON，时间戳为 epoch 秒。设置了 `server.auth_token` 后，`/api/*` 需要请求头 `X-Api-Token`。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/instances` | 全部实例 + 系统内存（`{"instances": [...], "system": {...}}`） |
| `GET /api/instances/{店号}` | 单个实例：`port`、`cdp_url`、`ws_url`、`pid`、`tabs`、`memory_mb`、`login_state` … |
| `POST /api/instances/{店号}/start?wait=true&timeout=30` | 启动；默认等到实例就绪或失败再返回 |
| `POST /api/instances/{店号}/stop` | 停止；先 CDP `Browser.close` 让 cookie 落盘，超时才 SIGTERM / SIGKILL |
| `POST /api/instances/{店号}/restart` | 重启 |
| `POST /api/instances/{店号}/probe` | 立即巡检登录态 |
| `GET /api/instances/{店号}/login_state` | `{store, status, shop_name, expected_shop_name, url, checked_at, error, ...}` |
| `POST /api/instances/{店号}/login_state/simulate` | 测试钩子，请求体 `{"status": "expired"}`；`DELETE` 同路径清除 |
| `POST /api/instances/start-all?scope=persistent\|all` | 一条命令拉起多个实例 |
| `POST /api/instances/stop-all` | 全部停止 |
| `GET /api/alerts?limit=50` | 告警历史（最新在前） |
| `GET /api/config` | 脱敏配置 |
| `POST /api/system/memory-simulate` | 测试钩子，请求体 `{"usage_pct": 85}`；`DELETE` 同路径恢复真实读数 |
| `GET /healthz` | 存活检查（不需要令牌） |

`login_state.status` 取值：`logged_in` 已登录 / `expired` 已过期 / `wrong_account` 登录成了别的店铺 / `unknown` 识别不出 / `offline` 实例未运行。
`state` 取值：`running` / `starting` / `stopping` / `stopped` / `error`。

采集脚本取端口：

```bash
PORT=$(cdp-fleet port 41)                       # 9241
curl -s http://127.0.0.1:8787/api/instances/41 | python3 -c 'import json,sys; print(json.load(sys.stdin)["instance"]["cdp_url"])'
curl -s -X POST http://127.0.0.1:8787/api/instances/104/start   # 按需实例：用到时再拉起
```

## 配置

完整带注释的示例见 [`config.example.yaml`](config.example.yaml)，安装后位于 `/etc/cdp-fleet-manager/config.yaml`，改完重启服务生效。最常改的几项：

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `instances[].mode` | 41/31/16/05/06 常驻，104 按需 | 常驻 = 服务启动即拉起、崩溃自动重启；按需 = API 调用才启动，空闲 `ondemand.idle_ttl`（30 分钟）后自动停止 |
| `instances[].expected_shop_name` | 空 | 填上后，登录成别的店铺会告警 `wrong_account` |
| `memory_guard.high_pct` / `resume_pct` | 80 / 70 | 内存守护的停止阈值与恢复阈值 |
| `login_probe.interval` | 300 | 登录态巡检间隔（秒） |
| `login_probe.shop_name_selectors` | 一组通用选择器 | 页头店铺名选择器，按顺序取第一个有文本的 |
| `lock.mode` | `honor` | 锁文件策略，见下 |
| `alerts.feishu.webhook_url` | 空 | 飞书群自定义机器人 webhook |
| `alerts.at_open_ids` | 空 | 告警里要 @ 的人的 open_id |

密钥不必写进文件：`CDP_FLEET_FEISHU_WEBHOOK_URL`、`CDP_FLEET_FEISHU_WEBHOOK_SECRET`、`CDP_FLEET_AUTH_TOKEN` 三个环境变量优先于配置文件。

## 行为细节

### 崩溃自动拉起

守护循环每秒巡视一次。实例进程消失（例如 `kill -9`）后立刻重拉，新的 DevTools 端口应答才算恢复运行。连续失败时按 `supervisor.restart_backoff` 退避，在 `crash_loop_window` 秒内失败满 `crash_loop_threshold` 次会告警 `crash_loop` 并继续重试。进程活着但 DevTools 端口连续 `cdp_dead_after` 秒不应答，视为卡死并重启。

### 内存守护

WSL 内存占用按 `/proc/meminfo` 的 `(MemTotal - MemAvailable) / MemTotal` 计算。达到 `high_pct` 时，每轮停掉一个**不活跃**的实例：先按需实例，后常驻实例，最久没活动的优先。被守护停掉的实例带 `stopped_by: guard` 标记，回到 `resume_pct` 以下后，常驻实例自动重新拉起，按需实例等下次调用。

「活跃」指最近 `ondemand.active_window`（10 分钟）内有 API 调用、有采集脚本连着该实例的 CDP 端口、锁文件被别的进程持有，或实例刚被启动 / 重启过。活跃实例不会被守护停掉。

### 登录态巡检与告警

每个实例每 `interval` 秒巡检一次：在实例里找一个已打开的 `jdsz.jd.com` 页面（没有就在后台标签页打开一个，读完即关），读页头店铺名并判定：

| 状态 | 判定 | 告警 |
| --- | --- | --- |
| `expired` | 页面跳到登录域名，或页面上出现登录表单 | `login_expired`（critical），持续过期时每 `cooldown_minutes` 重新提醒 |
| `wrong_account` | 店铺名与 `expected_shop_name` 不符 | `wrong_account`（critical） |
| `logged_in` | 读到店铺名 | 从过期 / 账号不符恢复时发一条 `login_recovered` |
| `unknown` | 页面没加载完，或没有选择器命中 | 连续 `unknown_alert_after` 次后告警 `login_unknown` |
| `offline` | 实例没在运行 | 不告警 |

**店铺名选择器需要按真实页面校准一次。** 默认给的是通用选择器（`[class*='shopName']` 等）。如果面板上店铺名一直是空、或出现 `login_unknown` 告警，执行：

```bash
cdp-fleet calibrate 41        # 打印页头候选节点（标签、class、文本、位置）
```

把稳定的那个写进配置 `login_probe.shop_name_selectors` 的第一项，重启服务。也可以直接填 `login_probe.shop_name_regex`（对页头文本取第一个捕获组）。

### 锁文件与现有采集脚本

每个实例对应一个锁文件 `/home/pc/.openclaw/workspace/tmp/cdp-jd{店号}.lock`。现有采集脚本怎么用这把锁，决定了 `lock.mode` 该选哪个：

| 模式 | 行为 | 适用场景 |
| --- | --- | --- |
| `honor`（默认） | 管理服务**不占锁**，只观测是否有别的进程持有，并把「被持有」视为该实例活跃 | 脚本用这把锁做采集互斥（例如 `flock`）。对现有脚本零影响 |
| `flock` | 实例运行期间持有排他 `flock`，文件内容写入 PID | 脚本把「锁被持有」当作「浏览器在运行」 |
| `pidfile` | 启动时独占创建文件并写入 PID，停止时删除 | 脚本把「文件存在」当作「浏览器在运行」 |

如果脚本用 `flock` 做采集互斥却选了 `flock` 模式，管理服务会一直占着锁，采集脚本会被全部挡住。不确定时保持 `honor`。

### 停止与重启的语义

- 停止实例：先经 CDP 发 `Browser.close` 让 Chrome 正常退出（cookie 落盘），超时后才 SIGTERM，再超时才 SIGKILL。
- `systemctl restart cdp-fleet-manager`：管理服务退出时默认把实例一并优雅停掉（`supervisor.shutdown_stop_instances`），重启后再拉起，正在进行的采集会被打断。
- 管理服务自身崩溃：systemd 3 秒后重启它，新进程会接管仍在运行的 Chrome 实例（面板上标「接管」），不会重启它们。

## 验收

```bash
bash /opt/cdp-fleet-manager/scripts/acceptance.sh            # 以运行服务的同一个用户执行
bash scripts/acceptance.sh --with-guard                      # 额外验证内存守护
```

| 项 | 检查内容 |
| --- | --- |
| ① | `start-all` 一条命令拉起全部常驻实例 |
| ② | 面板页面可访问，`/api/instances` 里每个实例的端口 / 状态 / 登录态齐全 |
| ③ | 每个店铺都能查到端口与登录态 |
| ④ | `kill -9` 一个实例，10 秒内以新 PID 恢复运行（打印实际耗时） |
| ⑤ | 模拟登录过期 → 生成 `login_expired` 告警并投递到飞书 webhook（未配置 webhook 时记为提醒） |
| ⑥（可选） | 模拟内存 85% → 不活跃实例被守护停止 → 内存回落后常驻实例恢复 |

## 排错

| 现象 | 处理 |
| --- | --- |
| 安装脚本报 PID 1 不是 systemd | `/etc/wsl.conf` 写入 `[boot]` `systemd=true`，Windows 里 `wsl --shutdown` 后重进 |
| Chrome 窗口不出现 | WSLg 不可用时给实例设 `headless: true`，或确认 systemd 单元里的 `DISPLAY`（`systemctl show cdp-fleet-manager -p Environment`） |
| 实例一直 `error` | 看 `cdp-fleet list` 备注列和 `journalctl -u cdp-fleet-manager`；常见是 Chrome 路径不对，或端口被别的进程占用 |
| 店铺名为空 / `login_unknown` | `cdp-fleet calibrate <店号>` 校准选择器 |
| 飞书收不到告警 | `cdp-fleet alerts` 看投递结果；确认 webhook 已配置且服务已重启；检查 `journalctl` 里的 `alert fired` |
| 内存守护一直介入 | WSL 内存上限由 `.wslconfig` 的 `memory=` 决定；减少常驻实例，或调高阈值 |

## 安全说明

- 面板和 API 默认只监听 `127.0.0.1`；Chrome 的 DevTools 端口也只绑定本机。要暴露到局域网时必须设置 `server.auth_token`。
- 任何能访问 DevTools 端口的进程都能以该店铺身份操作，请勿把 `9204–9241` 端口转发出去。
- 配置文件权限为 `600`，属主为运行服务的用户；webhook 等密钥建议用环境变量提供。

## 开发

```bash
python -m unittest discover -s tests       # 全部单元测试（不需要 Chrome；Linux 专属用例在 Windows 上自动跳过）
python -m cdp_fleet check --config config.example.yaml
```

```
cdp_fleet/
  config.py      配置模型与加载          supervisor.py  实例生命周期、崩溃重拉、内存守护
  models.py      共享数据类型            chrome.py      启动 / 接管 / 终止真实 Chrome
  cdp.py         CDP 客户端（HTTP+WS）    proc.py sysinfo.py  /proc 读取与解析
  daemon.py      四个后台循环            lock.py        锁文件三种模式
  probe.py       登录态巡检              alerter.py     飞书 webhook、告警去重与历史
  api.py         REST API                static/        Web 面板
  cli.py         命令行
scripts/         install.sh  uninstall.sh  acceptance.sh
systemd/         服务单元模板
```
