# X → 飞书监控

使用 Playwright 读取指定 X 账号的可见页面，按帖子 ID 去重，提供中文翻译、结构化分析与飞书卡片。本仓库为独立发布副本，不含账号、登录态、模型配置或运行历史。仅发布到用户自行创建的 **私有 GitHub 仓库**；私有仓库同样不得上传任何个人账号信息或凭据。

## 本机部署

使用 Python 3.11+；macOS 支持钥匙串和 launchd。其他平台需自行适配凭据存储与守护方式。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers"
.venv/bin/python -m playwright install chromium
export X_MONITOR_ACCOUNT=example_account
.venv/bin/python settings_server.py --open
```

`X_MONITOR_ACCOUNT` 是监控账号，不带 `@`，只允许 1–15 位 ASCII 字母、数字、下划线，默认 `example_account`。采集器、设置页、手动测试和状态查询应使用相同环境变量。`monitor.py --account` 可临时覆盖采集器账号，但不会修改设置页；常驻运行请统一使用环境变量。切换账号时先停止本机守护服务，再隔离原状态与专用浏览器目录，避免混用历史。不要把实际账号写入将要发布的文件。

设置页只监听回环地址，有请求令牌、Host/Origin 校验，不应对外暴露。浏览器需运行在同一图形会话。

### 模型来源与密钥

设置页支持：

- 自定义 HTTPS OpenAI-compatible API：自行输入服务地址、模型和密钥；测试会实际调用翻译及分析。
- Pi 用户目录：仅发现模型元数据，使用本机已授权的 Pi 运行环境。
- Codex 用户目录：仅发现缓存元数据，原生调用需要本机合法登录；发现型号不等于具有调用权限。
- 本机执行选择器只列用户目录中的可调用来源，不混用 Cindy 托管账号；发现层可能保留来源标记。

选择自己有权使用的来源。原生执行会调用本机工具，请先理解其本机登录机制。不要复制、导出或提交任何工具的认证文件。API 密钥及飞书 webhook/签名密钥由 macOS 本机钥匙串保存；项目 JSON 仅保存必要的本机配置，不应上传。`setup_translation_key.py` 可用于本机交互式设置 API 密钥。不要将密钥写入命令行或仓库。

飞书机器人在设置页配置，可分别启停。测试连接、手动发卡和重试均可能产生真实请求，只有本人明确需要时才使用。超时或结果不确定时先核查群消息，避免重复发送。

## 启动与守护

```sh
export X_MONITOR_ACCOUNT=example_account
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers"
.venv/bin/python monitor.py --once
# 持续采集（前台）；Ctrl-C 停止
.venv/bin/python monitor.py --poll
# 有界重试、保留冷却时间的守护器
.venv/bin/python supervisor.py
```

需要登录时使用 `monitor.py --login`，只使用项目专用浏览器目录，绝不指定个人浏览器 profile。公开预览可能不是最新时间线；遇到登录要求、验证码或访问限制时停止/冷却，不绕过限制。首次扫描作为基线，不自动补发全部历史。默认只处理最新一条，保留已有幂等、缓存及不确定投递保护。

macOS：将 `macos/*.plist.example` **复制到发布目录以外**，替换 `__PROJECT_DIR__` 为部署目录绝对路径、`__ACCOUNT__` 为本人选择的账号。两个服务必须一致。先创建部署目录下 `state/`，确认 Python 路径、Chromium 安装和图形会话，再把副本放入本机 `~/Library/LaunchAgents/`（去掉 `.example` 后缀）。用 `launchctl bootstrap gui/$(id -u) <本机plist路径>` 加载，用 `launchctl bootout gui/$(id -u) <本机plist路径>` 卸载。不要加载未替换的示例，不要把修改后的 plist 提交回仓库。守护器冷却不会因为重启而清空。

## 离线测试

```sh
export X_MONITOR_ACCOUNT=example_account
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers"
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest discover -s tests -v
```

先安装依赖和 Chromium。测试使用合成数据、HTML fixture、mock 与回环 HTTP 服务，不需要 X、模型或飞书连接，也不需要真实账号、配置或钥匙串凭据；请在无对外网络权限的独立测试环境运行。不要通过启动实际监控服务来做离线测试。

## 发布检查

首次发布使用独立脱敏副本和全新 Git 历史。后续提交或上传前，仍须逐项检查并保持私有仓库；不要直接把运行中的项目目录整体添加到 Git。

```sh
# 在尚未创建 Git 仓库的干净副本中检查全部文件
python3 tools/check_publish.py --tree
# 仓库创建后：检查 tracked 工作区文件及 staged 完整内容
python3 tools/check_publish.py
# 可选：在本仓库启用提交钩子
chmod +x .githooks/pre-commit
git config core.hooksPath .githooks
```

扫描器严格限制发布路径，拒绝状态、真实配置、profile、认证文件、日志、锁文件及非白名单文件，并检查私钥、JWT、GitHub/OpenAI token、真实格式飞书 webhook、个人主目录和非示例邮箱。诊断只含路径及类别，不输出匹配内容。它是辅助防线，不保证发现任意格式的秘密；新增文件需审查后调整白名单。默认模式不扫描未跟踪文件，必须在暂存后再次检查；`--tree` 检查所有文件，包含被忽略的文件，只适用于尚无运行产物的干净导出目录。
