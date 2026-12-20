# 小红书低 Token 自动获客 Agent（Mac 视觉版）

面向 **Token 算力 / 视频模型算力** 业务的小红书自动获客工具。采用 **「Mac 原生免费视觉识别 + 本地关键词初筛 + DeepSeek 批量文本意向判定 + DeepSeek 极少次兜底」** 分层架构，避免全程 Computer Use 烧 Token，并内置每日频控、去重、预算熔断与风控弹窗自动暂停。

## 核心特点

- **零第三方 Python 依赖**：仅使用 Python 3.10+ 标准库 + macOS 原生 Apple Vision OCR / CoreGraphics / AppleScript。
- **省 Token 三层过滤**：
  1. 已看过的帖子自动跳过（0 Token）。
  2. 本地关键词初筛过滤无关帖（0 Token）。
  3. 仅疑似目标批量打包发给 DeepSeek 纯文本 API 判断意向并生成评论/私信草稿；单次运行带 Token 上限与兜底次数硬熔断。
- **模型自动回复（评论 / 私信）**：DeepSeek 识别高意向客户并生成自然回复后，Mac 自动定位输入框、粘贴并点击「发送」；默认已开启自动回复，并自带每日评论/私信上限（默认每日 8 条评论、5 条私信）、90~210 秒随机间隔、同帖去重与验证码自动暂停。如需先演练不真发，可加 `--dry-run`。
- **本地线索看板**：浏览器打开 `http://127.0.0.1:8765` 查看高意向线索、判断理由、一键复制话术、Token 消耗与触达记录。

## 双击启动总控台（macOS）

在 Finder 中双击 `启动总控台.command`，首次运行请右键选择「打开」并确认。若提示没有执行权限，在项目目录执行 `chmod +x 启动总控台.command start_mac.sh` 后重试。首次启动会按需从模板生成 `config.json`，并在首次运行或 Swift 源文件更新时编译辅助程序。

浏览器会打开 [本机总控台](http://127.0.0.1:8765)。保留终端窗口，选择模拟模式或真实模式后点击「启动任务」。真实运行前请完成下方权限和 API Key 配置。启用触达且关闭演练时，真实任务会发送评论和私信。保存参数会同时保存演练开关。点击「停止」结束任务，在终端按 Ctrl+C 关闭服务。

## 快速上手（macOS 真实运行）

1. 将整个 `xhs-lead-agent` 文件夹复制到 Mac，先在 Mac 版 **Google Chrome** 中登录小红书网页版（`https://www.xiaohongshu.com`）。
   在 Chrome 前台时，从 Mac 顶部系统菜单栏开启「显示 -> 开发者 -> 允许 Apple Events 中的 JavaScript」。此选项不在 Chrome 设置页。
2. 在 macOS「系统设置 -> 隐私与安全性」中，为你的终端应用（Terminal / iTerm2）开启：
   - **屏幕录制**（用于截屏与 Apple Vision 识字）
   - **辅助功能**（用于自动滚动、点击与粘贴回复）
3. 复制配置文件并填入 DeepSeek API Key：
   ```bash
   cp config.example.json config.json
   export DEEPSEEK_API_KEY="你的_deepseek_key"
   ```
4. 一键启动（首次会自动编译原生 Swift 视觉组件，识别到高意向客户后自动由模型生成内容并发送评论/私信）：
   ```bash
   chmod +x start_mac.sh
   ./start_mac.sh mac
   ```
5. 每日上限与回复频率可在 `config.json` 中调整（`max_comments_per_day`、`max_dms_per_day`、`min_interval_seconds`）；如临时想只演练不真发，可运行 `python3 -m xhs_agent.runner --mode mac --dry-run`。

## Windows / 离线模拟验证

无需 Mac 权限和真实 API Key，即可在任意电脑跑通完整闭环：

```bash
# 运行全部单元测试
python -m unittest discover -s tests -v

# 跑一次端到端模拟抓取与导出
python -m xhs_agent.runner --mode mock

# 启动本地线索看板查看结果
python -m xhs_agent.dashboard
```

## 目录说明

- `config.example.json`：完整配置模板（关键词、预算熔断、触达频控、DeepSeek 参数）
- `xhs_agent/mac_vision.py`：Mac 原生视觉抓取与模拟视觉适配层
- `xhs_agent/prefilter.py`：零 Token 关键词初筛与风控弹窗识别
- `xhs_agent/deepseek_client.py`：DeepSeek 批量意向评估、OCR 兜底规划与预算熔断
- `xhs_agent/outreach.py`：安全评论/私信执行器（dry-run、每日限额、去重、随机间隔）
- `xhs_agent/storage.py`：SQLite 去重与线索/运行/触达持久化 + CSV/JSON 导出
- `xhs_agent/runner.py`：主调度流程与命令行入口
- `xhs_agent/dashboard.py` & `web/index.html`：本地获客总控台
- `scripts/mac_ocr.swift` & `scripts/mac_input.swift`：macOS 原生 Apple Vision OCR 与输入脚本
