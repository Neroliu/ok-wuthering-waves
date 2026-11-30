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

完整接口定义可访问 `GET /openapi.json`。
