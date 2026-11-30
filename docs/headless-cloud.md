# OK-WW Headless 云游戏插件使用指南

本插件以 **零侵入方式** 为 `ok-wuthering-waves` 增加 Headless 无头云游戏支持（参考 `StarRailAssistant` 的云游戏、服务端 HTTP API 与多模态 LLM 视觉定位架构），**不修改任何上游文件**，不影响每日自动同步上游 `master`，也不影响原版 `main.py` 桌面端。

## 1. 功能特性

- **全平台无头云游戏**：支持 Windows（含 Win10，无需 Win11 WGC，不弹窗不抢键鼠）与 Linux / Docker 容器部署。
- **高帧率 WebRTC 抓帧 + CDP 预览**：复用 `ok-script` 的 WebRTC 视频流抓帧用于游戏识别，同时通过 CDP 合成器直出 JPEG 供 Web 控制台低延迟预览。
- **手机号验证码登录 + 长效持久化**：按账号标签独立保存 Playwright Profile（Cookies + localStorage + IndexedDB + 设备指纹），首次通过 Web 控制台完成一次手机号登录（若触发滑块/图形验证可在左侧实时画面手动拖动完成），之后日常任务自动免登录复用。
- **服务器维护自动识别、退出与通知**：网页层（HTTP 502-504 / 维护公告）+ 游戏内画面 OCR 双阶段监测，命中维护后保存现场截图、中止任务、优雅关闭无头浏览器，并通过 Webhook（通用 JSON / 飞书 / 钉钉 / 企业微信 / Bark / PushPlus / Server酱 / Telegram）推送通知；CLI 模式返回专用退出码 `20`。
- **多模态 LLM 增强识图**：支持任意 OpenAI 兼容接口（`base_url` + `api_key` + `model`），支持模板视觉定位、自然语言语义定位、画面分析及可选的限流兜底。
- **外部 HTTP API（对齐 SRAServer）**：统一 JSON 信封、Bearer Token 鉴权、SSE 实时日志流与 `/openapi.json`。

---

## 2. 快速启动

### 2.1 Windows 本地无头运行

在已有的 OK-WW Python 虚拟环境中直接运行：

```bash
# 方式 A：启动 Web 控制台 + 外部 HTTP API（默认 http://127.0.0.1:5074）
python main_headless.py --serve

# 方式 B：命令行单次执行日常任务并在结束后关闭浏览器（适合 Windows 任务计划程序）
python main_headless.py --task DailyTask --exit

# 方式 C：调试时临时显示浏览器窗口
python main_headless.py --serve --headed
```

### 2.2 Linux / Docker 一键部署

```bash
# 修改 docker-compose.yml 中的 OKWW_ACCESS_TOKEN 与可选通知/LLM配置后启动
docker compose up -d --build

# 查看日志
docker compose logs -f
```

浏览器打开 `http://<服务器IP>:5074` 即可：
1. 点击 **启动浏览器**，在右侧输入手机号完成一次短信验证码登录（如出现滑块验证直接在左侧画面鼠标拖动）。
2. 在 **维护 / 通知 / 定时** 标签页配置 Webhook 通知与每日定时时间（如 `04:30`）。
3. 可在 **LLM 增强识图** 标签页填入 `base_url`、`api_key`、`model` 并一键测试连通性。

---

## 3. CLI 退出码规范

使用 `python main_headless.py --task DailyTask --exit` 时，退出码含义如下：

| 退出码 | 含义 |
| --- | --- |
| `0` | 任务执行成功 |
| `1` | 一般错误 |
| `20` | 检测到云游戏或游戏服务器维护，已自动关闭浏览器并发送通知 |
| `21` | 云游戏登录态已过期，需通过 Web 控制台重新完成手机号验证码登录 |

---

## 4. 外部 HTTP API 调用示例

所有接口均返回统一信封 `{"success": true, "message": "...", "data": ...}`。若设置了 `OKWW_ACCESS_TOKEN`，请求头携带 `Authorization: Bearer <TOKEN>`。

```bash
# 健康检查（免鉴权）
curl http://127.0.0.1:5074/api/health

# 查看系统、云游戏、维护与任务状态
curl -H "Authorization: Bearer change-me" http://127.0.0.1:5074/api/app/system-info

# 启动单个任务（支持中文名如“每日任务”或类名 DailyTask）
curl -X POST http://127.0.0.1:5074/api/task/single \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"task": "每日任务", "exit_browser_after": true}'

# 查看所有任务列表（返回官方中文名称、说明、分组与配置项数量）
curl -H "Authorization: Bearer change-me" http://127.0.0.1:5074/api/tasks

# 获取“每日任务”完整中文配置项（含字段类型、下拉/多选中文选项、联动显隐规则与当前值）
curl -H "Authorization: Bearer change-me" http://127.0.0.1:5074/api/tasks/DailyTask/config

# 修改“每日任务”配置（同时支持中文键/值或原始英文键/值，修改会同步写入 configs/DailyTask.json）
curl -X PUT http://127.0.0.1:5074/api/tasks/DailyTask/config \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{
    "刷什么": "凝素领域",
    "刷第几个凝素领域(F2列表)": 2,
    "使用梦魇巢穴获取日常声骸": true,
    "每日任务后运行的附加任务": ["检查每周乐园", "自动刷所有梦魇巢穴"]
  }'

# 查看与修改全局配置（游戏快捷键 / 角色设置 / 小月卡设置）
curl -H "Authorization: Bearer change-me" http://127.0.0.1:5074/api/global-configs
curl -X PUT http://127.0.0.1:5074/api/global-configs/Monthly%20Card%20Config \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"是否检查月卡": true, "月卡时间": 4}'

# 停止任务
curl -X POST -H "Authorization: Bearer change-me" http://127.0.0.1:5074/api/task/stop

# 配置多模态 LLM 增强识图
curl -X PUT http://127.0.0.1:5074/api/settings \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{
    "llm_vision": {
      "enabled": true,
      "base_url": "https://api.openai.com/v1",
      "api_key": "sk-xxxx",
      "model": "gpt-4o-mini",
      "fallback_enabled": true
    }
  }'

# 调用 LLM 对当前云游戏画面进行语义定位或分析
curl -X POST http://127.0.0.1:5074/api/vision/locate \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "开始游戏按钮"}'

# 调用远程 Operator（对齐 SRA）
curl -X POST http://127.0.0.1:5074/api/operator/call \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"method": "click", "params": {"x": 960, "y": 540}}'
```

### 云游戏分步登录（手机号验证码）

登录拆分为多个可独立调用的步骤，便于在无头浏览器中逐步推进、观察阶段并处理人机验证。以下命令默认 `BASE=http://127.0.0.1:5074`、`TOKEN=change-me`：

```bash
BASE=http://127.0.0.1:5074
TOKEN=change-me

# 1) 拉起登录框（打开云端登录页面并轮询库洛 H5 SDK iframe #anchor-phone；支持 force=true 强制拉起）
curl -X POST "$BASE/api/cloudgame/login/open" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"force": false, "timeout": 8.0, "poll_interval": 0.4}'

# 2) 填入手机号并勾选协议（agree 默认为 true）
curl -X POST "$BASE/api/cloudgame/login/phone" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"phone": "13800000000", "agree": true}'

# 3) 获取短信验证码（可选 timeout / poll_interval）
curl -X POST "$BASE/api/cloudgame/login/code/send" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"timeout": 4.0, "poll_interval": 0.4}'

# 4) 人机验证（如触发）：先查询状态，判断 captcha_required / captcha.box / captcha.hint
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/captcha"

# 4.1) 下载当前人机验证截图（PNG，便于人工查看；未触发验证时返回 404）
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/captcha/image" -o captcha.png

# 4.2) 人工在实时画面上完成拖动/点选后，或需要重新获取题目时，刷新人机验证
curl -X POST "$BASE/api/cloudgame/login/captcha/interact" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action": "refresh"}'

# 如需程序化转发人工拖动/点选（坐标均相对于视口，relative_to_box=true 时相对于验证框）
curl -X POST "$BASE/api/cloudgame/login/captcha/interact" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action": "drag", "x1": 100, "y1": 200, "x2": 260, "y2": 200, "relative_to_box": true}'

# 5) 填入短信验证码
curl -X POST "$BASE/api/cloudgame/login/code/input" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"code": "123456"}'

# 6) 提交登录并严格校验登录态（可选 timeout / poll_interval）
#    只有确认真实登录成功时才返回 HTTP 200 且 data.logged_in = true；
#    未登录或校验超时返回 HTTP 400、success = false，需根据 data.stage / error_message 继续处理。
curl -X POST "$BASE/api/cloudgame/login/submit" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"account_tag": "default", "timeout": 15.0, "poll_interval": 0.5}'

# 7) 随时查询实时登录态（也用于轮询倒计时、阶段与错误信息；含 has_sdk_token 与 cuid 诊断字段）
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/status"

# 8) 可选进阶：直接注入外部（如用户端极验 v4 + 短信登录获取的）库洛 H5 SDK sdkLoginInfo
#    自动写入 localStorage["useMcCloudGameAppStore"]（及可选 __KrSDK__），刷新页面并严格校验登录态后持久化
curl -X POST "$BASE/api/cloudgame/session/inject" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "account_tag": "default",
    "auto_start": true,
    "sdk_login_info": {
      "token": "<sdk_token>",
      "cuid": "<sdk_cuid>",
      "phone": "138****0000",
      "sdk_openid": "<optional_openid>"
    },
    "reload": true
  }'
```

`login/status` 返回的 `data` 包含 `logged_in`、`has_sdk_token`、`cuid`、`h5_sdk_frame_present`、`h5_sdk_phone_visible`、`stage`、`state`、`captcha_required`、`captcha`（`active`/`box`/`hint`）、`sms_countdown`、`error_message`、`login_dialog_visible` 等字段。`login/open`、`login/phone`、`login/code/send`、`login/code/input` 等步骤只推进流程，**不会**把未登录状态伪装为成功；只有 `login/submit` 或 `session/inject` 在确认真实 Pinia `sdkLoginInfo` 登录态生效后才会返回 HTTP 200 与 `logged_in: true`。

完整接口定义可访问 `GET /openapi.json`。
