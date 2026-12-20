// UI chrome only. Messages, code, paths, terminal output and model/provider diagnostics are never translated.
(() => {
  const zh = {
    "Prompt Cache": "提示缓存", "Cache profiles": "缓存配置", "TTL Probe": "TTL 探测",
    "Keep-Alive": "缓存保活", "Keep warm": "保持缓存", "Warm": "保活中", "Tool cache warming": "工具运行期间缓存保活",
    "Keep warm after run": "完成后保持缓存", "Cancel warm-up": "取消预定保活", "Stop warming": "停止保活",
    "Warming continues in the background. Pings may incur charges.": "保活将在后台继续，请求可能产生费用。",
    "Keep warm after every eligible reply": "在每次符合条件的回复后保持缓存",
    "Turn off repeat without stopping this warm-up.": "关闭重复保活，本次保活继续。",
    "Warm after every eligible reply in this chat. Background pings may incur charges.":
      "在此会话的每次符合条件的回复后保持缓存。后台请求可能产生费用。",
    "Run cost": "本次费用", "Compacted": "已压缩",
    "Estimated tokens freed by summaries and context edits this session": "本次会话中摘要和上下文编辑预计释放的 Token 数",
    "Model calls since the prompt, including follow-ups and queued messages": "从提问开始的模型调用，包括追问和排队消息",
    "Auto-stop in": "自动停止倒计时", "Expires in": "过期倒计时",
    "Auto keep-alive during long agent tool runs": "工具长时间运行时自动保持缓存",
    "Min context tokens": "最少上下文 Token 数", "Ping interval ratio": "保活间隔比例",
    "Idle auto-stop limit (fraction of a cache miss)": "空闲保活费用上限（缓存未命中费用的比例）",
    "Idle max duration (s, optional)": "空闲保活最长时间（秒，可选）", "Idle max pings": "空闲保活请求次数上限",
    "Save Keep-Alive settings": "保存缓存保活设置", "Keep-Alive settings saved.": "已保存缓存保活设置。",
    "Keep-Alive is unavailable for this turn.": "本轮无法使用缓存保活。",
    "This route uses request fields that Keep-Alive cannot safely replay.": "此路由使用了缓存保活无法安全重放的请求字段。",
    "Keep-Alive stopped after a cache miss.": "缓存未命中，已停止保活。",
    "Keep-Alive stopped because the API key changed or is unavailable.": "API 密钥已更改或不可用，已停止保活。",
    "Keep-Alive reached its cost limit.": "已达到保活费用上限。",
    "Keep-Alive reached its duration limit.": "已达到保活时间上限。",
    "Keep-Alive reached its ping limit.": "已达到保活请求次数上限。",
    "Keep-Alive request failed.": "保活请求失败。", "The provider did not report token usage.": "提供方未报告 Token 用量。",
    "Measure how long model routes keep a cached prompt and set per-route TTL overrides.":
      "测量模型路由的缓存时长，并设置各路由的 TTL 覆盖值。",
    "Model route": "模型路由", "Effective TTL (s)": "有效 TTL（秒）", "Sliding": "滑动过期",
    "Keep-Alive compatibility": "保活兼容性", "Measured at": "测量时间", "Manual TTL (s)": "手动 TTL（秒）",
    "No model routes available.": "没有可用的模型路由。", "Discover models": "发现模型",
    "Instances per model": "每个模型的实例数", "Start gap (s)": "起始间隔（秒）", "Precision (s)": "精度（秒）",
    "Approximate prefix tokens": "前缀 Token 估算值", "Attempts per instance": "每个实例的尝试次数",
    "Optional budget (USD)": "预算（美元，可选）", "Start Probe": "开始探测", "Apply results": "应用结果",
    "Worst-case cost": "最高估算费用", "Max requests": "请求上限", "Input / output token bounds": "输入／输出 Token 上限",
    "Worst case (USD)": "最高估算费用（美元）",
    "Uses available list rates and a conservative token count per request.": "根据公开费率和每次请求的保守 Token 上限估算。",
    "OpenRouter estimates include endpoint rates and request fees. Actual charges can vary.":
      "OpenRouter 估算包含端点费率和每次请求费用。实际费用可能有所不同。",
    "A USD budget requires a known estimate for each supported route.": "设置美元预算前须知道每条受支持路由的估算费用。",
    "Probe status": "探测状态", "Provider-reported": "提供方报告费用", "Estimated at list rates": "按公开费率估算",
    "Requests with unknown cost": "费用未知的请求数", "No cache hit in sanity check": "预检未命中缓存",
    "Attempt limit reached": "已达到尝试次数上限", "Budget stop": "因预算停止", "Probe failed": "探测失败",
    "Lower bound only": "仅确定下限", "Inconclusive": "结果未确定", "Warm-up": "预热", "Sanity check": "缓存预检",
    "One-token check": "单 Token 检查", "16-token fallback": "16 Token 回退", "Effort check": "推理强度检查",
    "TTL search": "TTL 搜索", "Rewarm": "重新预热", "Sliding warm-up": "滑动过期预热",
    "Sliding first check": "滑动过期首次检查", "Sliding second check": "滑动过期二次检查",
    "This route does not accept an output token cap.": "此路由不支持限制输出 Token。",
    "Configure an endpoint for this connection.": "请为此连接配置端点。",
    "This route has custom request parameters the probe cannot safely send.": "此路由含有探测无法安全发送的自定义参数。",
    "Token usage unavailable": "无法获取 Token 用量", "Token bound exceeded": "超出 Token 上限",
    "Provider cost exceeded the estimate": "提供方费用超出估算",
    "Credentials unavailable": "凭据不可用", "Transport failed": "请求传输失败", "Request refused": "请求被拒绝",
    "Incomplete response": "响应未完成",
    "Sliding TTL": "滑动 TTL", "Fixed TTL": "固定 TTL", "Probe results applied.": "已应用探测结果。",
    "Check": "检查", "Gap (s)": "间隔（秒）", "TTFT (s)": "首 Token 延迟（秒）", "Latency (s)": "总延迟（秒）",
    "Cached tokens": "缓存 Token", "Hit": "命中", "Miss": "未命中",
    "Saved connections": "已保存的连接", "Connection name": "连接名称", "Service preset": "服务预设",
    "Context window": "上下文窗口", "Output token limit": "输出 Token 上限",
    "Override model ID": "覆盖模型 ID", "Override reasoning_effort": "覆盖推理强度",
    "Override context_window": "覆盖上下文窗口", "Override max_output_tokens": "覆盖输出 Token 上限",
    "Override request_extra": "覆盖请求参数", "Custom compatible service": "自定义兼容服务",
    "ChatGPT sign-in": "ChatGPT 登录", "Ollama (local)": "Ollama（本地）", "LM Studio (local)": "LM Studio（本地）",
    "Current connection": "当前连接", "Authentication": "认证方式",
    "Endpoint key": "接口密钥", "Available models": "可用模型",
    "Collapse queued message": "收起排队消息",
    "Waiting messages": "待发送消息", "Queued for after this turn": "排队中，当前轮结束后发送",
    "Waiting to be sent": "等待发送",
    ["This running service cannot queue a separate turn. Your message has not been sent. "
      + "Wait for running tasks to finish, then restart the local service; reloading the window is not enough."]:
      "当前本地服务不支持排队到下一轮，消息尚未发送。请等待正在运行的任务结束后重启本地服务；仅刷新窗口不够。",
    "Confirm Undo": "确认回退", "Confirm": "确认", "Revert file changes": "同时回退文件改动",
    "The conversation will go back to before this message.": "对话将回退到这条消息发送之前。",
    "No file changes to revert.": "没有需要回退的文件改动。",
    "No saved file checkpoint for this message.": "这条消息没有保存文件检查点，仅回退对话。",
    "The file checkpoint is still being saved. Only the conversation will be undone.":
      "文件检查点仍在保存中，本次仅回退对话。",
    "File preview unavailable. Your selection has not changed.": "暂时无法预览文件改动，已保留你的回退选项。",
    "Files are checked again when you confirm.": "确认时会再次检查文件是否可以安全回退。",
    "Some file changes may not be listed. Files are checked again when you confirm.":
      "部分文件改动可能未列出，确认时会再次检查文件是否可以安全回退。",
    "The service returned an invalid file preview.": "本地服务返回的文件预览格式不正确。",
    ["This running service cannot preview this message. You can still choose whether to revert files; "
      + "they will be checked when you confirm."]: "当前本地服务不支持预览这条消息。你仍可选择是否回退文件，确认时会检查。",
    "Another conversation is working in this folder. Only the conversation will be undone.":
      "另一个会话正在使用此目录，本次仅回退对话。",
    "Search": "搜索", "Filter sessions": "筛选会话", "Navigation": "导航",
    "More actions…": "更多操作…", "Export…": "导出…", "Loading changes…": "正在加载改动…",
    "Loading conversation…": "正在加载会话…", "Could not open this conversation.": "无法打开此会话。",
    "Copy transcript path": "复制会话记录路径", "Copy session folder path": "复制会话文件夹路径",
    "Archived conversations": "已归档会话", "Search in the sidebar": "在侧栏中搜索",
    "Welcome to Freehand": "欢迎使用 Freehand", "Give the model a freehand.": "让模型放手去做。",
    "Your model. Your files. Room to get things done.": "用你选择的模型，在你的文件里，把想法变成成果。",
    "Local file": "本地文件", "Attached files": "附件",
    "Add images or files (or paste, or drop them here)": "添加图片或文件（也可以粘贴或拖入）",
    "Ask anything, or describe a task": "问个问题，或描述你想完成的任务",
    "Each conversation has its own local folder": "每个会话都有自己的本地工作目录",
    "General": "通用", "Tools & connections": "工具与连接", "Workspace & data": "工作区与数据",
    "Application": "应用", "Settings sections": "设置分类", "Settings section": "设置分类",
    "Close settings": "关闭设置", "Workspace": "工作区", "Workspace tools": "工作区工具",
    "Workspace overview": "工作区总览", "Hide terminal": "隐藏终端",
    "Language": "语言", "Font": "字体", "Density": "密度", "Keyboard shortcuts": "快捷键",
    "Settings": "设置", "Account": "账户", "Defaults": "默认选项", "MCP servers": "MCP 服务",
    "Skills": "技能", "About": "关于", "Close": "关闭", "Cancel": "取消", "OK": "确定", "Save": "保存",
    "Remove": "移除", "Delete": "删除", "Replace": "替换", "Continue": "继续", "Open": "打开",
    "Copy path": "复制路径", "Refresh": "刷新", "Copy": "复制", "Download": "下载", "Preview": "预览",
    "Open in app": "用应用打开", "File preview": "文件预览", "Rendered": "预览", "Source": "源码",
    "Show in Finder": "在 Finder 中显示", "Show in folder": "显示所在文件夹",
    "Show rendered HTML": "显示 HTML 渲染结果", "Show HTML source": "显示 HTML 源码",
    "Show rendered Markdown": "显示 Markdown 渲染结果", "Show Markdown source": "显示 Markdown 源码",
    "No project": "无项目", "New session": "新建会话", "New conversation": "新建会话", "Projects": "项目",
    "Conversations": "会话", "Go anywhere": "快速跳转", "Search sessions": "搜索会话", "Quick switcher": "快速切换",
    "Files": "文件", "Git": "Git", "Terminal": "终端", "Activity": "活动", "More…": "更多…",
    "Loading…": "加载中…", "Try again": "重试", "Workbench": "工作台", "Working files": "工作文件",
    "Conversation data": "会话数据", "All files": "全部文件", "Changed files": "改动文件", "Name": "名称",
    "Recently modified": "最近修改", "Folder": "文件夹", "Editor": "编辑器", "Save as…": "另存为…",
    "Feedback": "反馈", "Review feedback": "评审反馈", "Comment / feedback": "评论 / 反馈",
    "Changes": "改动", "History": "历史", "Branches": "分支", "Worktrees": "工作树", "Remotes": "远程仓库",
    "Stage selected": "暂存所选文件", "Unstage": "取消暂存", "Discard unstaged…": "丢弃未暂存改动…",
    "Commit message": "提交说明", "Commit staged": "提交暂存改动", "Staged": "已暂存", "Stashes": "贮藏",
    "Working tree clean": "工作目录干净", "No commits yet.": "还没有提交。", "No stashes": "没有贮藏",
    "Fetch": "获取", "Pull": "拉取", "Push": "推送", "Switch": "切换", "Delete…": "删除…", "Merge…": "合并…",
    "Remove…": "移除…", "Create & switch branch…": "新建并切换分支…", "Add remote…": "添加远程仓库…",
    "Open project": "打开项目", "New isolated worktree…": "新建隔离工作树…",
    "Stash (including untracked)": "贮藏（含未跟踪文件）", "Pop stash": "恢复最近的贮藏",
    "New terminal": "新建终端", "Interrupt": "中断", "Clear screen": "清屏", "Close terminal…": "关闭终端…",
    "Terminal input": "终端输入", "Connect / reload": "连接 / 重载", "Open in browser": "在浏览器中打开",
    "Desktop": "桌面", "Mobile": "手机", "Local development server": "本地开发服务器",
    "Running": "运行中", "Failed / interrupted": "失败 / 中断", "Needs review": "待查看", "All": "全部",
    "Mark reviewed": "标记已查看", "Stop": "停止", "Clean up…": "清理…", "Restore": "恢复",
    "Delete permanently…": "永久删除…", "Trash is empty.": "废纸篓为空。", "No managed workspaces yet.": "暂无托管工作空间。",
    "This month": "本月", "Last 7 days": "最近 7 天", "All time": "全部时间", "Protocol": "协议",
    "Default model": "默认模型", "Custom API endpoint": "自定义 API 地址", "API key environment variable": "API 密钥变量名",
    "Reasoning effort": "推理强度", "Shell timeout (seconds)": "终端命令超时（秒）",
    "Retry wait cap (seconds, optional)": "累计重试等待上限（秒，可选）", "Save defaults": "保存默认配置",
    "HTTP request retries": "HTTP 请求重试次数", "Stream reconnect retries": "流中断重试次数",
    "Stream idle timeout (milliseconds)": "流空闲超时（毫秒）", "Wait for network recovery": "等待网络恢复",
    "On": "开启", "Waiting for network": "正在等待网络恢复", "Retrying request": "正在重试请求",
    "Retrying empty reply": "正在重试空回复", "Reconnecting": "正在重新连接", "Retrying now": "正在重试",
    "Falling back from WebSockets to HTTPS transport.": "正在从 WebSocket 切换到 HTTPS 连接。",
    "Connection interrupted — reconnecting…": "连接中断，正在重新连接…",
    "Extra request parameters (JSON)": "额外请求参数（JSON）", "Shell environment policy (JSON)": "Shell 环境策略（JSON）",
    "Custom endpoint API key (optional; kept in credential storage)": "自定义服务 API 密钥（可选，保存到凭据库）",
    "Skill name": "技能名称", "New skill": "新建技能", "Save skill": "保存技能", "Edit": "编辑",
    "Import SKILL.md": "导入 SKILL.md", "Install & edit skills": "安装与编辑技能", "Your instructions": "你的指令",
    "Language & shortcuts": "语言与快捷键",
    "Service health & recovery": "服务健康与恢复", "System": "跟随系统", "Monospace": "等宽字体", "Serif": "衬线字体",
    "Comfortable": "舒适", "Compact": "紧凑", "Font size": "字号", "Default editor": "默认编辑器",
    "Sidebar": "侧栏", "Reset shortcuts": "重置快捷键", "Press keys…": "按下快捷键…",
    "Copy diagnostics": "复制诊断信息", "Flush drafts": "立即保存草稿", "Export current draft": "导出当前草稿",
    "Restart service…": "重启服务…", "Check for updates": "检查更新", "Configuration: valid": "配置文件有效",
    "Draft storage is connected.": "草稿存储已连接。",
    "Back up and reset invalid configuration": "备份并重置无效配置", "Theme": "主题", "Light": "浅色", "Dark": "深色",
    "Notifications": "通知", "Off": "关闭", "Full": "完整", "Titles": "仅标题", "Model": "模型",
    "Connect": "连接", "Sign out": "退出登录", "Sign in": "登录", "Add a server": "添加服务",
    "Environment (or headers, for an address): NAME=VALUE, separated by spaces": "环境变量（或 HTTP 请求头）：NAME=VALUE，空格分隔",
    "The command that starts it, or its address": "启动命令或服务地址", "Add": "添加", "Pin": "置顶",
    "Unpin": "取消置顶", "Archive": "归档", "Rename": "重命名", "Export": "导出", "Split": "分栏", "Wrap": "折行",
    "Undo these": "撤销这些改动", "Nothing here. Running, failed and unread conversations appear automatically.":
      "暂无任务。运行中、失败和未读会话会自动显示在这里。",
    "Choose New terminal to start a shell in this conversation's folder.": "点击“新建终端”，在当前会话的工作文件夹启动 Shell。",
    "If framing is blocked by the development server, open it in your browser instead.":
      "如果开发服务器禁止内嵌显示，请改用浏览器打开。",
    "Local session estimates, not a provider bill or remaining subscription quota.":
      "本机会话的估算用量，不是服务商账单或订阅剩余额度。",
    "Read only · first 1,000 rows / 100 columns": "只读预览 · 最多显示 1,000 行、100 列",
    "Some models have unknown pricing; totals are incomplete.": "部分模型价格未知，总额不完整。",
    "Sent while the model worked": "在模型工作时发送",
    "Send": "发送",
    "Stopped": "已停止",
    "Loading file…": "正在加载文件…",
    "Could not load this image.": "无法加载此图片。",
    "Show fewer": "收起",
    "No projects yet": "还没有项目",
    "Give the model a freehand!": "放手让模型去做！",
    "Connect a model": "连接模型",
    "One loop, one bash tool, and a transcript the model edits itself.": "一个循环，一个 bash 工具，一份模型自己编辑的记录。",
    "Work in": "工作于",
    "Keys and commands": "快捷键与命令",
    "Revert this file…": "还原此文件…",
    "The diff is long; only its beginning is shown.": "差异较长，仅显示开头部分。",
    "Copy the file's path": "复制文件路径",
    "Use": "使用",
    "Save & use": "保存并使用",
    "Credentials": "凭据",
    "Open the sign-in page": "打开登录页面",
    "Appearance": "外观",
    "Check": "检查",
    "None yet.": "暂无。",
    "File path copied": "已复制文件路径", "Folder path copied": "已复制文件夹路径",
    "This document type has no inline preview. Download it or open it with an app instead.":
      "暂不支持预览此类文件，可以下载或使用默认应用打开。",
    "This is a binary file or not UTF-8 text. Download it or open it with an app instead.":
      "此文件是二进制文件或不是 UTF-8 文本，可以下载后查看。",
    "Preview in sidebar": "在侧栏预览", "Browse files": "浏览文件", "Preview unavailable": "暂时无法预览",
    "Previewed files": "已打开的文件",
    "Show PDF controls": "显示 PDF 工具栏", "Hide PDF controls": "隐藏 PDF 工具栏",
    "Open with default app": "用默认应用打开",
    "Open in Preview": "在预览中打开",
    "New session here": "在此新建会话",
    "Copy its path": "复制路径",
    "Remove from the sidebar": "从侧栏移除",
    "Export as a web page": "导出为网页",
    "Export as Markdown": "导出为 Markdown",
    "Add a project…": "添加项目…",
    "What the files changed": "文件改动",
    "Undo those changes": "撤销这些改动",
    "Go back to an earlier message": "回到更早的消息",
    "Look inside the model's context": "查看模型上下文",
    "Copy the last reply": "复制最后一条回复",
    "Copy working directory": "复制工作目录",
    "Copied": "已复制",
    "Copy reply": "复制回复",
    "Show it whole": "完整显示", "Image preview": "图片预览", "Preview image": "预览图片",
    "Previous image": "上一张", "Next image": "下一张",
    "Zoom in": "放大", "Zoom out": "缩小", "Zoom level": "缩放比例", "Actual size": "原始大小",
    "Fit": "适应", "Fit to window": "适应窗口", "Scroll to zoom · Drag to pan · Double-click to fit":
      "滚动缩放 · 拖动查看 · 双击适应窗口",
    "Could not reach the clipboard": "无法访问剪贴板",
    "Nothing to copy yet": "还没有可复制的内容",
    "Moved to the trash": "已移到废纸篓",
    "Key removed": "密钥已移除",
    "Branched into a new chat": "已分支为新会话",
    "Nothing to go back to yet": "还没有可回退的内容",
    "There is no session yet": "还没有会话",
    "No session yet": "还没有会话",
    "No file has changed since your last message": "自你上一条消息以来没有文件改动",
    "Finish signing in in your browser": "请在浏览器中完成登录",
    "Each new session gets its own local work folder. Files stay when you close the app.":
      "每个新会话都有自己的本地工作目录，关闭应用后文件仍会保留。",
    "/ commands · @ files · ! your own shell": "/ 命令 · @ 文件 · ! 你自己的 shell",
    "Enter steers · ⌘Enter queues · Esc stops": "Enter 引导 · ⌘Enter 排队 · Esc 停止",
    "Enter steers · Ctrl+Enter queues · Esc stops": "Enter 引导 · Ctrl+Enter 排队 · Esc 停止",
    "Enter sends for the next step · ⌘Enter queues · Esc stops": "Enter 下一步读入 · ⌘Enter 排队 · Esc 停止",
    "Enter sends for the next step · Ctrl+Enter queues · Esc stops": "Enter 下一步读入 · Ctrl+Enter 排队 · Esc 停止",
    "Enter sends · ⌘Enter queues · Shift+Enter new line": "Enter 发送 · ⌘Enter 排队 · Shift+Enter 换行",
    "Enter sends · Ctrl+Enter queues · Shift+Enter new line": "Enter 发送 · Ctrl+Enter 排队 · Shift+Enter 换行",
    "Queued messages were not sent; they are back in the input.": "排队消息未发送，已放回输入框。",
    "Steer (Enter)": "引导（Enter）",
    "send; while working, steer": "发送；工作时引导",
    "queue until the current turn finishes": "排队，当前任务完成后发送",
    "Esc stops the model · Enter steers it as it works": "Esc 停止模型 · Enter 在其工作时引导它",
    "Esc stops the model · Enter queues a message for its next step": "Esc 停止模型 · Enter 为下一步排队一条消息",
    "Working in another Freehand window or terminal: followed here as it goes": "正在另一个 Freehand 窗口或终端中工作：这里同步显示",
    "Stopping…": "正在停止…",
    "Working": "工作中",
    "Worked": "已完成",
    "Back to latest ↓": "回到最新 ↓",
    "What should the model do?": "希望模型做些什么？",
    "Message to the model": "发给模型的消息",
    "Model and reasoning effort": "模型与推理强度",
    "Attach images or files": "附加图片或文件",
    "Session menu": "会话菜单",
    "Rename (Enter or F2)": "重命名（Enter 或 F2）",
    "Find in this conversation": "在此会话中查找",
    "Appearance & keys": "外观与快捷键",
    "Connections": "连接与参数",
    "Usage": "用量",
    "Workspaces": "工作空间",
    "Trash": "废纸篓",
    "Service health": "服务健康",
    "Install & edit skills": "安装与编辑技能",
    "Activity: running, failed and unread conversations": "活动：运行中、失败和未读的会话",
    "Pinned": "已置顶",
    "New session": "新建会话",
    "Split": "并排",
    "Wrap": "换行",
    "Undo": "撤销",
    "Added": "新增",
    "Changed": "修改",
    "Removed": "删除",
    "Rewind": "回退",
    "Branch": "分支",
    "Pin": "置顶",
    "Unpin": "取消置顶",
    "Archive": "归档",
    "Rename": "重命名",
    "Rename…": "重命名…",
    "Archive…": "归档…",
    "Delete…": "删除…",
    "Show more": "显示更多",
    "Sessions, projects and actions": "会话、项目与操作",
    "Search sessions, projects and actions…": "搜索会话、项目和操作…",
    "Sessions": "会话",
    "Actions": "操作",
    "No title": "无标题",
    "(no title)": "（无标题）",
  };
  // * Static subagent card labels. Descriptions, aliases, model ids, and results are never keys here.
  Object.assign(zh, {
    "Subagent": "子代理", "Prompt": "提示", "Pending model": "模型待定", "Unknown model": "未知模型",
    "read_only": "只读", "no_tools": "无工具", "read_write": "可写", "Route": "路由", "Provider": "服务商",
    "Directory": "目录", "Resume id": "续接标识", "Exit code": "退出码", "Duration": "耗时", "Integrity": "完整性",
    "Artifact": "结果文件", "Metadata": "元数据", "Reason": "原因", "Underlying status": "原始状态",
    "Created paths": "新建的路径", "Modified paths": "修改的路径", "Deleted paths": "删除的路径",
    "Unreadable paths": "不可读的路径", "Integrity audit incomplete": "完整性检查未完成",
    "More paths were not included": "其余路径未列入",
    "Background subagents": "后台子代理", "background": "后台", "Subagent jobs": "子代理任务",
    "Stop subagent": "停止子代理", "Job": "任务", "Process": "进程", "queued": "排队中",
    "no recent progress": "近期无进展", "process finished · checking": "进程已结束 · 正在检查",
    "timed out": "已超时", "violation": "违规", "detached": "已断开",
    "Journal error": "日志错误", "Delivery error": "交付错误",
  });
  Object.assign(zh, {
    "File tools": "文件工具", "Allow write_file and edit_file for UTF-8 text from the next turn.":
      "从下一轮开始，允许使用 write_file 和 edit_file 写入和编辑 UTF-8 文本。",
    "Task plan": "任务计划", "Let the model use todo to track this session’s tasks from the next turn.":
      "从下一轮开始，允许模型使用 todo 跟踪本会话的任务。",
    "Completed tasks": "已完成的任务", "The current task plan will be kept.": "将保留当前任务计划。",
    "The rewind kept this task plan.": "回退时已保留此任务计划。",
    "Could not read the task plan. Check todos.json.": "无法读取任务计划，请检查 todos.json。",
    "created": "已创建", "overwrite": "覆盖", "append": "追加", "ok": "成功", "error": "错误",
    "incomplete": "未完成", "cancelled": "已取消", "stopped": "已停止", "running": "运行中",
  });
  // * Patterns match labels with a variable number or name.
  const patterns = [
    [/^(\d+\/\d+) completed$/, "已完成 $1"],
    [/^(\d+) blocked$/, "$1 个受阻"],
    [/^Subagents \((\d+)\)$/, "子代理 ($1)"],
    [/^([\d,]+\+?) tok, cost unknown$/, "$1 Token，费用未知"],
    [/^(\d+) bytes · (\d+) lines$/, "$1 字节 · $2 行"],
    [/^running · (.+)$/, "运行中 · $1"],
    [new RegExp("^(?:The files could not be restored: )?Cannot restore files: nested Git repository at "
      + "([\\s\\S]+)\\. The checkpoint does not contain its files or history\\. "
      + "No files were changed; checkpoints were kept\\. "
      + "Restore other files individually or use Git for this repository\\.$"),
    "无法还原文件：此操作会影响内嵌 Git 仓库「$1」。检查点未备份该仓库的文件和历史。"
      + "未改动任何文件，检查点已保留。请单独还原其他文件，或使用 Git 处理此仓库。"],
    [/^Read only · (.+)$/, "只读 · $1"],
    [/^Retrying in (\d+)s$/, "$1 秒后重试"],
    [/^Reconnecting (\d+\/\d+)$/, "正在重新连接 $1"],
    [/^Retrying request (\d+\/\d+)$/, "正在重试请求 $1"],
    [/^Retrying empty reply (\d+\/\d+)$/, "正在重试空回复 $1"],
    [/^Changes since “(.+)”$/, "自“$1”以来的改动"], [/^(\d+) files? · $/, "$1 个文件 · "],
    [/^ since “(.+)”$/, " 自“$1”以来"],
    [/^Worked for (.+)$/, "已工作 $1"], [/^(\d+) commands?$/, "$1 条命令"], [/^(\d+) failed$/, "$1 条失败"],
    [/^(\d+) pings$/, "$1 次保活请求"], [/^Keep-Alive (.+)$/, "缓存保活 $1"], [/^Expires in (.+)$/, "$1 后过期"],
    [/^(\d+) stopped$/, "$1 条已停止"], [/^Ran (\d+) commands?$/, "运行了 $1 条命令"], [/^· (\d+) failed$/, "· $1 条失败"],
    [/^(\d+) files? changed$/, "$1 个文件有改动"], [/^(\d+) files?$/, "$1 个文件"],
    [/^Show (\d+) more$/, "再显示 $1 个"], [/^(\d+)m$/, "$1 分钟"], [/^(\d+)h$/, "$1 小时"],
  ];
  const translate = (source) => {
    const key = source.trim();
    if (zh[key]) return zh[key];
    for (const [re, to] of patterns) if (re.test(key)) return key.replace(re, to);
    return null;
  };
  Object.assign(zh, { "No conversations yet": "还没有会话", "No sessions yet": "还没有会话", "High": "高",
    "Medium": "中", "Low": "低", "Minimal": "最低", "Max": "最高", "Extra high": "极高" });
  // What a walk through every page in Chinese still found in English: page bodies, tooltips, the pickers.
  Object.assign(zh, {
    "Context": "上下文", "Hide the sidebar": "隐藏侧栏", "Close the sidebar": "关闭侧栏",
    "Session cost": "会话费用", "Root cost": "主代理费用", "Team total": "团队总计", "cost unknown": "费用未知",
    "Show the sidebar": "显示侧栏", "New conversation without a project": "新建不属于项目的会话",
    "Add a project": "添加项目", "Add a project: a folder to work in": "添加项目：选择一个工作文件夹",
    "Resize sessions sidebar": "调整侧栏宽度", "Resize details panel": "调整侧边面板宽度",
    "The branch the work is on": "当前工作所在的分支", "Send (Enter)": "发送（Enter）", "Stop (Esc)": "停止（Esc）",
    "Send to the model as it works (Enter)": "在模型工作时发送（Enter）",
    "The model works on this session elsewhere; send once it is done": "模型正在别处处理此会话，完成后再发送",
    "Pin to the top": "置顶", "Search models": "搜索模型", "Models": "模型", "Favorites": "收藏",
    "Recent": "最近使用", "All models": "全部模型", "Loading models…": "正在加载模型…",
    "Other connections' models": "其他连接的模型",
    "This connection lists no models.": "该连接没有提供模型列表。",
    "Add a key or sign in under Settings → Models.": "请前往 设置 → 模型 添加密钥或登录。",
    "This service does not list its models. Type a model's name to use it.":
      "该服务没有提供模型列表。输入模型名称即可使用。",
    "Kept in auth.json in Freehand's home, readable by your account only. A key is never shown again once saved.":
      "保存在 Freehand 主目录的 auth.json 中，仅你的系统账户可读。密钥保存后不会再次显示。",
    "Your ChatGPT plan": "你的 ChatGPT 订阅", "Continue with ChatGPT": "使用 ChatGPT 登录",
    "Add a key": "添加密钥", "Hide other providers": "收起其他服务商", "saved": "已保存",
    "The model's thinking": "模型的思考过程",
    "Shown as text, as one line each to open, or not at all": "以正文显示、折叠为可展开的标题，或完全不显示",
    "Text": "正文", "Hidden": "隐藏", "Conversation": "对话",
    "When a turn ends while you are elsewhere": "一轮结束而你不在此页面时",
    "A system notification": "发送一条系统通知", "Quiet": "静默", "Notify": "通知",
    ["Notifications are blocked for this page: allow them in the browser's settings for this site, then choose "
      + "Notify again."]: "此页面的通知已被阻止：请在浏览器的网站设置中允许通知，然后再次选择“通知”。",
    "This browser cannot show notifications.": "这个浏览器无法显示通知。",
    "Nothing spent in this period.": "这段时间没有花费。",
    "Open in editor": "在编辑器中打开",
    "Automatic compaction": "自动压缩", "Choose how Freehand looks and works.": "选择 Freehand 的外观与操作方式。",
    "Select a shortcut and press new keys. Esc cancels.": "选中一个快捷键后按下新的按键，Esc 取消。",
    "Terminal drawer": "终端抽屉", "Side panel": "侧边面板",
    ["Defaults for new conversations. Existing conversations keep their configuration. Keys stay in Account "
      + "settings or environment variables, never in the endpoint URL."]:
      "新会话的默认配置，已有会话保持各自的配置。密钥只保存在“账户”设置或环境变量中，不会写进服务地址。",
    ["A session is told their names; the model reaches them from bash with `freehand mcp`, and lists a server's "
      + "tools only when it wants them."]:
      "会话只会被告知这些服务的名称；模型在 bash 中通过 `freehand mcp` 访问它们，需要时才列出某个服务的工具。",
    ["Instructions you keep for particular kinds of task, one SKILL.md each. A session is told their names and "
      + "descriptions; the model reads one when the task matches."]:
      "为特定类型任务保存的指令，每个技能一份 SKILL.md。会话会被告知它们的名称和描述，任务匹配时模型才读取。",
    ["Install a local SKILL.md or paste text below. Review it before installing. Only user skills are editable "
      + "here. Project skills stay in their project. No installer is run."]:
      "安装本地的 SKILL.md，或在下方粘贴内容。安装前请先检查。这里只能编辑用户技能，项目技能留在各自的项目中，"
      + "不会运行任何安装程序。",
    ["Time filters include whole sessions last updated in the period, not exact invoice periods. Provider quota "
      + "is not exposed by all APIs; no balance is invented here."]:
      "时间筛选按会话最后更新时间归入整段会话，并非精确的账单周期。并非所有服务都提供额度信息，这里不会估造余额。",
    "Monthly budget (USD, informational; does not stop models)": "每月预算（美元，仅供参考，不会停止模型）",
    "No budget": "未设预算", "Estimated cost over time": "预估费用趋势",
    ["No project folders are persistent, not temporary. Forks can share one folder. Trash still owns its files; "
      + "only unreferenced workspaces can be cleaned."]:
      "无项目会话的文件夹是持久保存的，不是临时目录。分支会话可以共用同一个文件夹；废纸篓中的会话仍占有其文件，"
      + "只有不再被引用的工作空间才能清理。",
    ["Deleted conversations can be restored with their history, attachments and snapshots. Permanent deletion "
      + "does not delete their working files."]:
      "已删除的会话可以连同历史、附件和快照一起恢复。永久删除不会删除它们的工作文件。",
    ["The terminal has the same sessions: `freehand -c` continues the latest one here, `freehand --resume` "
      + "picks one."]: "终端里也是同一批会话：`freehand -c` 继续这里最近的一个，`freehand --resume` 可以挑选。",
    ["Start your dev server in Terminal, then connect here. This does not start commands or proxy credentials. "
      + "Only local servers are allowed."]:
      "先在终端启动开发服务器，再在这里连接。这里不会运行命令，也不会代理凭据，只允许本机服务。",
    "Side-by-side diff": "并排显示差异", "Wrap diff lines": "差异自动换行",
    "↑ ↓ to choose · Enter to open · Esc to close": "↑ ↓ 选择 · Enter 打开 · Esc 关闭",
    "Quick switcher results": "快速切换结果", "Clear": "清屏", "Send Ctrl-C": "发送 Ctrl-C",
    "Clear the screen": "清屏", "Hide the terminal": "隐藏终端", "Dismiss": "关闭提示",
    "Previous match": "上一个匹配", "Next match": "下一个匹配", "Sessions": "会话", "Suggestions": "建议",
    "Details": "详情", "Conversation turns": "会话轮次", "Conversation preview": "会话预览", "Undo": "撤销",
    "Only archived sessions": "只有已归档的会话", "Unarchive": "取消归档",
    "Archived": "已归档", "Unarchived": "已取消归档", "Pinned to the top": "已置顶", "Unpinned": "已取消置顶",
  });
  // the first things a new person meets: connecting a model, and whether a folder is trusted
  Object.assign(zh, {
    "Freehand talks to the model service you choose, with your own account or key.":
      "Freehand 直接连接你选择的模型服务，使用你自己的账户或密钥。",
    "Connect a model to send this. Your message stays here until you do.": "连接一个模型后才能发送，消息会一直留在这里。",
    "Use your ChatGPT plan": "使用你的 ChatGPT 订阅", "Paste an OpenAI API key": "粘贴 OpenAI API 密钥",
    "Billed to your API account": "按你的 API 账户计费", "API key": "API 密钥",
    "Choose a connection": "选择连接", "Continue in a new session": "在新会话中继续",
    "Manage connections": "管理连接", "Subscription key": "订阅密钥",
    "Pick the service you have an account with to start.": "选择一个你有账户的服务开始。",
    "Freehand talks to the service directly, with your own account or key.":
      "Freehand 直接连接服务，使用你自己的账户或密钥。",
    "More services": "更多服务", "Local or compatible server": "本地或兼容服务器",
    ["This connection is no longer supported. Its settings are preserved. "
      + "Choose a supported connection in Settings."]: "此连接已不受支持，原有设置仍然保留。请在设置中选择可用的连接。",
    ["This conversation is read-only. Choose a supported connection to continue in a new session. "
      + "The original and journal events are preserved. The new model context excludes provider-specific "
      + "reasoning and replaces unavailable images with explanatory notes."]:
      "此会话为只读。请选择受支持的连接，在新会话中继续。原会话和事件日志均会保留。"
      + "新模型的上下文不包含原服务专用的推理内容，无法使用的图片将替换为文字说明。",
    ["Read-only. Showing the last valid transcript because transcript.json is invalid. "
      + "Fix the edit before continuing in a new session with a supported connection."]:
      "只读。由于 transcript.json 无效，当前显示的是上次有效的会话记录。"
      + "请先修正编辑错误，再选择受支持的连接，在新会话中继续。",
    "Do you trust the files in this folder?": "你信任这个文件夹里的文件吗？",
    "Yes, I trust this folder": "是，我信任这个文件夹", "No": "否",
    "Its AGENTS.md and project skills are loaded": "会加载其中的 AGENTS.md 和项目技能",
    "Its AGENTS.md and project skills are left out": "不会加载其中的 AGENTS.md 和项目技能",
    ["Either way, commands run with your permissions: Freehand has no sandbox. Use a container for code you do not "
      + "trust."]: "无论如何选择，命令都以你的权限运行：Freehand 没有沙箱。不信任的代码请放在容器中运行。",
    "Delete this session?": "删除这个会话？", "A title for this session.": "为这个会话起个标题。",
  });
  patterns.push(
    [new RegExp("^(.+)\\nEither way, commands run with your permissions: Freehand has no sandbox\\. "
      + "Use a container for code you do not trust\\.$"),
     "$1\n无论如何选择，命令都以你的权限运行：Freehand 没有沙箱。不信任的代码请放在容器中运行。"],
    [new RegExp("^“(.+)”\\nIt is moved to the trash folder in Freehand's home, not erased\\. "
      + "The files it changed stay as they are\\.$"),
     "“$1”\n它会被移到 Freehand 主目录的废纸篓，而不是被抹除。它改动过的文件保持原样。"],
  );
  // what the foot of the page says after an action (said with a capital)
  Object.assign(zh, {
    "Archived: out of the list, and found by search": "已归档：不再显示在列表中，仍可通过搜索找到",
    "Back in the list": "已回到列表", "Pinned to the top of the list": "已置顶", "Restored": "已恢复",
    "Rewound": "已回退", "Nothing to revert": "没有可还原的改动", "Copy saved": "副本已保存",
    "Skill saved": "技能已保存", "Sent in place of the earlier message": "已替换之前的消息并发送",
    "This waits until the model is done": "请等模型完成当前工作", "Open a session to use this file.": "请先打开一个会话再使用此文件。",
    "Still stopping — try again in a moment": "仍在停止中，请稍后再试",
    "Wait for the attached files to finish reading": "请等待附件读取完成",
    "Some attachments could not be added. Remove or reattach the failed files before sending.":
      "部分附件添加失败。请先移除或重新添加失败的文件，再发送消息。",
    "Requires a local file path": "需要本地文件路径",
    "Paths inserted only — file contents are not attached": "仅插入了路径，文件内容没有作为附件",
    "This is the folder Freehand was opened in: it stays": "这是 Freehand 启动时所在的文件夹，会一直保留",
    "This session was deleted (moved to Freehand's trash folder)": "该会话已删除（已移入 Freehand 的废纸篓）",
    "The sign-in could not start": "无法开始登录",
    "Choose a unique modified shortcut. Editing and system shortcuts are reserved.":
      "请选择一个未被占用、带修饰键的快捷键。编辑类和系统快捷键已被保留。",
    "Native shortcut settings could not be updated.": "无法更新系统菜单中的快捷键。",
    "Worktree created. New conversations here have an isolated working folder.":
      "工作树已创建，在这里新建的会话会使用独立的工作文件夹。",
  });
  patterns.push(
    [/^(\d+) files? restored$/, "已恢复 $1 个文件"], [/^Reverted (\d+) files?$/, "已还原 $1 个文件"],
    [/^Model: (.+), for this new session$/, "模型：$1，用于这个新会话"],
    [/^Model: (.+), from your next message$/, "模型：$1，从下一条消息起生效"],
    [/^“(.+)” is done$/, "“$1”已完成"],
    [/^Add to favorites \((.+)\)$/, "加入收藏（$1）"], [/^Remove from favorites \((.+)\)$/, "取消收藏（$1）"],
    [/^Hide the sidebar \((.+)\)$/, "隐藏侧栏（$1）"], [/^Show the sidebar \((.+)\)$/, "显示侧栏（$1）"],
    [/^Sessions, projects and actions \((.+)\)$/, "会话、项目与操作（$1）"],
    // by name: a session called "Rotate the API key" keeps its title
    [/^(OpenAI|OpenRouter|Kimi Coding) API key$/, "$1 API 密钥"],
    [/^More providers \((\d+)\)…$/, "更多服务商（$1）…"],
    [/^New sessions use the (.+) API at (.+)\.$/, "新会话使用 $1 接口，地址为 $2。"],
    [/^New sessions use the (.+) API\.$/, "新会话使用 $1 接口。"],
    [/^No file has changed since “(.+)”\.$/, "自“$1”以来没有文件改动。"],
    [/^\$([\d.,]+) estimated · (\d+) sessions?$/, "预估 $$$1 · $2 个会话"],
    [/^([\d,]+) input tokens · ([\d,]+) output tokens$/, "输入 $1 tokens · 输出 $2 tokens"],
    [/^(.+) in managed workspaces · (.+) disk space available$/, "托管工作空间占用 $1 · 磁盘可用 $2"],
  );
  // the settings window and the side panel, as redrawn: pages of grouped rows, a panel with tabs in its header
  Object.assign(zh, {
    "Shortcuts": "快捷键", "Advanced": "高级", "Tools": "工具", "Data": "数据",
    "Progress updates": "进度汇报",
    ["Restart the local service to use progress updates. Reloading the window only refreshes "
      + "the interface."]: "重启本地服务后即可使用进度汇报，仅重新加载窗口不会更新后端服务。",
    ["Restart the local service to use progress updates. Reloading the window only refreshes "
      + "the interface. Stop and restart freehand web, then reopen its address."]:
      "重启本地服务后即可使用进度汇报。请停止并重新启动 freehand web，然后打开新的地址；仅刷新页面不会更新后端。",
    "Restart required": "需要重启服务",
    "Progress updates saved": "进度汇报设置已保存",
    "Apply progress updates to": "进度汇报应用于",
    "Brief updates before tools, at key findings and when work goes quiet. On by default.":
      "在调用工具前、有重要发现或持续未汇报时简短更新。默认开启。",
    "Automatic titles": "自动生成标题", "Title model": "标题模型", "Title connection": "标题服务连接",
    "Saved title model": "已保存的标题模型",
    "Title settings changed. Review the current selection and try again.":
      "标题设置已更改。请检查当前选择后重试。",
    "Current": "当前模型", "Fixed model": "固定模型", "Other model…": "其他模型…", "Model ID": "模型 ID",
    "Choose a model…": "选择模型…", "Save title model": "保存标题模型", "Title model saved": "标题模型已保存",
    ["For each title, the selected service receives your entire first message, including embedded "
      + "file text and local paths, and up to 1,000 characters of the first reply. Separate images are excluded. "
      + "This separate request may incur charges."]:
      "生成标题时，所选服务会收到完整的首条消息（包括嵌入的文件文本和本地路径）以及首次回复的前 1,000 个字符。"
      + "不会发送单独附加的图片。这次单独请求可能会产生费用。",
    "Each conversation uses its own model and service.": "每个会话使用自己的模型和服务。",
    "Title service unavailable. No title requests will be sent. Check Models or choose another service.":
      "标题服务不可用，系统将跳过标题请求。请在“模型”中检查连接或选择其他服务。",
    "Save a working connection in Models first.": "请先在“模型”中保存一个可用的连接。",
    "Could not list models. Enter a model ID manually.": "无法加载模型列表。请手动输入模型 ID。",
    "The connection changed. Reopen Settings to choose it again.": "连接已更改。请重新打开设置并再次选择。",
    "Choose a saved connection and a single-line model ID (1–1000 characters).":
      "请选择已保存的连接并输入单行模型 ID（1 至 1000 个字符）。",
    "Title connection unavailable.": "标题服务连接不可用。",
    "Check the title connection and its credentials in Models.": "请在“模型”中检查标题服务连接及其凭据。",
    "Check the title model and its connection.": "请检查标题模型及其连接。",
    "Next question": "下一问建议", "Enable next-question suggestions?": "开启下一问建议？",
    "Enable suggestions": "开启建议", "Next-question suggestions saved": "下一问建议设置已保存",
    "Apply next-question suggestions to": "下一问建议应用于", "Suggested next message": "下一条消息建议",
    ["A suggested next message after a reply. Tab or → accepts; nothing is sent automatically. Off by default."]:
      "回复后显示一条下一问建议。按 Tab、→ 或点击采用，不会自动发送。默认关闭。",
    ["This may increase your costs. Each suggestion sends recent conversation text to this conversation's "
      + "model in a separate request, not included in its cost counter. Cancelling cannot undo tokens already "
      + "billed. Suggestions never send themselves."]:
      "这可能会增加您的费用。每条建议会通过独立请求，将近期对话文字发给当前会话所用的模型，"
      + "不计入会话内的费用统计。取消无法撤销已计费的 tokens。建议绝不会自动发送。",
    ["Restart the local service to use next-question suggestions. Reloading the window only refreshes "
      + "the interface."]: "重启本地服务后即可使用下一问建议，仅重新加载窗口不会更新后端服务。",
    ["Restart the local service to use next-question suggestions. Reloading the window only refreshes "
      + "the interface. Stop and restart freehand web, then reopen its address."]:
      "重启本地服务后即可使用下一问建议。请停止并重新启动 freehand web，然后打开新的地址；仅刷新页面不会更新后端。",
    "Applies after the current turn": "将在当前轮次结束后生效",
    "This conversation and new ones": "当前会话及新会话",
    "How conversations behave, and when Freehand asks for your attention.": "会话如何运作，以及 Freehand 何时提醒你。",
    "Theme, type and spacing. The theme follows you to every window.": "主题、文字与间距。主题会同步到每个窗口。",
    "Keys for what you do most. Choose one and press the new keys.": "常用操作的快捷键。点击后按下新的组合键。",
    "The services that run your models. Keys stay on this computer.": "运行模型的服务。密钥只保存在这台电脑上。",
    "What happens when a long conversation outgrows the model's context window.":
      "长对话超出模型上下文窗口时的处理方式。",
    "Tools from MCP servers. The model reaches them from bash with freehand mcp.":
      "来自 MCP 服务器的工具。模型通过 bash 中的 freehand mcp 使用它们。",
    "Type / followed by a skill name to include its instructions in your message.":
      "输入 / 和技能名称，即可在消息中包含该技能的说明。",
    "Shared personal skills (read-only)": "共享的个人技能（只读）",
    "What your conversations cost, estimated from the tokens they used.": "根据用量估算的会话花费。",
    "Folders Freehand made so a conversation could work apart from your checkout.":
      "Freehand 为会话单独创建的工作目录，与你的检出互不干扰。",
    "Deleted conversations, with their history, until you delete them for good.": "已删除的会话及其记录，直到你永久删除。",
    "Defaults for new conversations: protocol, endpoint and limits.": "新会话的默认设置：协议、地址与限制。",
    "The model new conversations use, and how Freehand reaches it. Open conversations keep theirs.":
      "新会话使用的模型，以及 Freehand 如何连接它。已打开的会话保持不变。",
    "Sign in or save a key once; every connection to that service uses it. Keys stay on this computer.":
      "登录或保存一次密钥，连接该服务的所有连接都会使用它。密钥保存在本机。",
    "Accounts and keys": "账户与密钥", "More providers": "更多服务商", "Fewer providers": "收起服务商",
    "New conversations": "新会话", "Service": "服务", "Change…": "更改…", "From environment": "来自环境变量",
    "Saved": "已保存", "Signed in": "已登录",
    "New conversations use": "新会话使用", "Default": "默认", "Make default": "设为默认",
    "Save and make default": "保存并设为默认", "Advanced…": "高级…", "Custom endpoint": "自定义地址",
    "Protocol, endpoint and limits": "协议、地址与限制",
    "New conversations use this service": "新会话使用这个服务",
    "New conversations will use this service": "新会话将使用这个服务",
    "Remove the saved key?": "移除已保存的密钥？", "key removed": "密钥已移除",
    "Pick another service below with Make default. Conversations already open keep the one they started with.":
      "可在下方用“设为默认”换一个服务。已打开的会话继续使用它开始时的服务。",
    "Keys are kept in auth.json in Freehand's home, readable by your account only, and never shown again once saved.":
      "密钥保存在 Freehand 目录的 auth.json 中，仅你的账户可读，保存后不会再显示。",
    "As text, as a title you can open, or not at all":
      "显示为文字、可展开的标题，或不显示",
    "Open files in": "打开文件方式", "The editor that Open in editor uses": "“在编辑器中打开”使用的编辑器",
    "When a reply is ready": "回复完成时",
    "A notification, while you are in another window or conversation": "当你在其他窗口或会话中时发送通知",
    "Notify when a reply is ready": "回复完成时通知",
    ["Notifications are blocked for this page: allow them in the browser's settings for this site, then turn "
      + "this on again."]: "此页面的通知已被阻止：请在浏览器的站点设置中允许通知，然后再次开启。",
    "Servers": "服务器", "No MCP servers yet.": "还没有 MCP 服务器。",
    "Subagents": "子代理", "Routes": "路由", "No subagent routes yet.": "还没有子代理路由。",
    "Routes the model can delegate to. Changes apply on the next turn you start.":
      "模型可以委派任务的路由。更改会在你开始下一轮时生效。",
    "Enable subagent tool": "启用子代理工具", "Default route": "默认路由",
    "Move active subagents to the background": "将活跃的子代理转入后台",
    "At the configured timeout. Only explicit call limits cap background launches.":
      "达到配置的超时时间时转入后台。直接在后台启动的任务仅受调用时明确指定的时限约束。",
    "None (require explicit model)": "无（必须指定模型）",
    "AgentRelay script": "AgentRelay 脚本", "PowerShell executable": "PowerShell 可执行文件",
    "Maximum depth": "最大深度", "Default timeout (seconds)": "默认超时（秒）",
    "Maximum output characters": "最大输出字符数", "Save settings": "保存设置",
    "Maximum parallel subagents": "最大并行子代理数", "Workspace audit": "工作区审计",
    "Automatic": "自动", "Git only": "仅 Git",
    "Audit reason": "审计说明", "The same directory was shared with a read_write call.": "同一目录有并发的读写调用。",
    "Subagent settings saved": "已保存子代理设置",
    "Add route": "添加路由", "Edit route": "编辑路由", "Save route": "保存路由", "Delete this route?": "删除此路由？",
    "Alias (name visible to agent)": "别名（代理可见）", "Provider / Harness": "服务商 / 运行框架",
    "Reasoning / Effort": "推理 / 强度", "Description (optional, shown to agent)": "描述（可选，代理可见）",
    "Total timeout (seconds)": "总超时（秒）",
    "Role file": "角色文件", "Additional role files (JSON array)": "附加角色文件（JSON 数组）",
    "Inline role instructions": "内联角色指令", "Allow further delegation": "允许继续委派",
    "Relative paths start at FREEHAND_HOME. Files come first, then inline text.":
      "相对路径以 FREEHAND_HOME 为起点。先读取文件，再附加内联文本。",
    "Enter a non-blank path of up to 1024 characters without NUL.": "请输入不含 NUL 的非空路径，最多 1024 个字符。",
    "Enter non-blank instructions without NUL.": "请输入不含 NUL 的非空指令。",
    "Enter a JSON array of non-blank paths of up to 1024 characters each without NUL.":
      "请输入由非空路径组成的 JSON 数组。每条路径最多 1024 个字符，且不能包含 NUL。",
    "Idle timeout (seconds)": "空闲超时（秒）", "Provider arguments": "服务商参数",
    "Enter arguments as a JSON array of strings.": "请以 JSON 字符串数组输入参数。",
    "Enter arguments as a JSON array of strings. Leave blank to clear.": "请以 JSON 字符串数组输入参数。留空即可清除。",
    "How the model refers to it": "模型如何称呼它", "Command or address": "命令或地址",
    "What starts it, or its http(s) address": "启动它的命令，或它的 http(s) 地址", "Environment": "环境变量",
    "NAME=VALUE pairs (headers, for an address)": "NAME=VALUE 形式（地址则为请求头）", "Add server": "添加服务器",
    "Ask the server which tools it offers": "询问服务器提供哪些工具", "Asking…": "正在询问…",
    "It answers, and offers no tools.": "它有响应，但没有提供工具。",
    "From this project": "来自此项目", "Instructions for every conversation": "每个会话的说明",
    "Where things are": "文件位置",
    "The terminal has the same conversations: freehand -c continues the latest one here, freehand --resume picks one.":
      "终端里是同样的会话：freehand -c 继续最近的一个，freehand --resume 选择一个。",
    "No changes yet": "还没有改动", "Nothing changed": "没有改动", "Changes are not tracked here": "这里不跟踪改动",
    "Side by side": "左右对比", "Wrap long lines": "长行换行",
    "Its own folder": "独立目录", "Search projects": "搜索项目", "Choose a project": "选择项目",
    "No project matches": "没有匹配的项目", "New conversation here": "在这里新建会话",
    "Preview a local site": "预览本地网站", "Open a terminal": "打开终端",
    "Load again": "重新加载", "Open in your browser": "在浏览器中打开", "As wide as the panel": "与面板同宽",
    "As wide as a phone": "手机宽度", "Development server URL": "开发服务器地址",
    "Nothing to commit": "没有可提交的内容", "Git actions": "Git 操作",
    "Close (Esc)": "关闭（Esc）", "Show": "显示", "Sort by": "排序",
    "View options and actions": "显示选项与操作", "Folder actions": "文件夹操作", "Filter this folder": "筛选当前文件夹",
  });
  patterns.push(
    [/^(\d+)% left$/, "剩余 $1%"], [/^Resets in (.+)$/, "$1 后重置"], [/^(\d+)h limit$/, "$1 小时限额"],
    [/^(\d+)-day limit$/, "$1 天限额"], [/^Weekly limit$/, "每周限额"],
    [/^(.+) · The (.+) API, at (.+)$/, "$1 · $2 接口，地址 $3"],
    [/^(.+) · The (.+) API$/, "$1 · $2 接口"],
    [/^The (.+) API, at (.+)$/, "$1 接口，地址 $2"],
    [/^The (.+) API$/, "$1 接口"], [/^New conversation in (.+)$/, "在 $1 中新建会话"],
    // a picker group pick, with the connection's name and the model both captured
    [/^New conversations will use (.+) with (.+)$/, "新会话将使用 $1 的 $2"],
    [/^Saved (.+) as (.+)'s default; new conversations will use (.+)$/,
      "$1 已保存为 $2 的默认模型；新会话将使用 $3"],
    [/^New conversations will use (.+)$/, "新会话将使用 $1"], [/^Paste ([A-Z][A-Z0-9_]*)…$/, "粘贴 $1…"],
    [/^(.+) saved; new conversations will use it$/, "$1 已保存，新会话将使用它"],
    [/^Remove (.+)\?$/, "移除 $1？"], [/^(.+) removed$/, "已移除 $1"], [/^(.+) added$/, "已添加 $1"],
    [/^Put every file back as it was since “(.+)”$/, "把所有文件恢复到“$1”之前"],
    [/^No file has changed since “(.+)”\. What the model edits shows up here, to review before you keep it\.$/,
      "自“$1”以来没有文件改动。模型编辑的内容会显示在这里，供你检查后保留。"],
    [/^(.+), given to the model at the start of every conversation$/, "$1，在每个会话开始时交给模型"],
    [/^Not written yet\. Write (.+) and the model reads it at the start of every conversation\.$/,
      "尚未创建。写好 $1 后，模型会在每个会话开始时读取。"],
  );
  const originals = new WeakMap();
  let language = "en", scheduled = false;
  // the conversation itself is never translated, only the chrome around it (the welcome page, the folded work's
  // summaries, the footers of replies)
  const excluded = "#log .say,#log .you,#log .step,code,pre,.math,textarea,.file-name,.commit-row,"
    + ".palette-option,#title,.terminal-screen,.d-body,.diagnostic,.model-status,#next-question-text,.raw,"
    + "#session-loading .name";
  const roots = "#side,#head,#drawer,#dialog,dialog,.pop,#findbar,#dock,#notice,#toasts,.termdock,#log .welcome,"
    + "#session-loading,#log details.work > summary,#log .turn > summary,#log .retry-status,#log .transport-warning,"
    + "#log .foot,#log .ctx,#log .tag,#log .chip,#latest,#log .step [data-chrome]";
  function update() {
    scheduled = false;
    for (const root of document.querySelectorAll(roots)) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const node = walker.currentNode;
        // * Labels marked data-chrome stay translatable inside a step. Descriptions and results do not.
        if (node.parentElement?.closest(excluded) && !node.parentElement?.closest("[data-chrome]")) continue;
        let source = originals.get(node) || node.nodeValue;
        if (node.nodeValue !== source && node.nodeValue !== translate(source)) source = node.nodeValue;
        const translated = translate(source);
        if (!translated) continue;
        originals.set(node, source);
        const value = language === "zh" ? translated : source;
        if (node.nodeValue !== value) node.nodeValue = value;
      }
      for (const node of root.querySelectorAll("[placeholder],[aria-label],[title]")) {
        if (node.closest(excluded) && !node.closest("[data-chrome]")) continue;
        for (const key of ["placeholder", "aria-label", "title"]) {
          const originalKey = "data-i18n-" + key;
          const now = node.getAttribute(key);
          let original = node.getAttribute(originalKey) || now;
          // set anew by the page since (a tooltip that says what is current): that is the original now
          if (now !== null && now !== original && now !== translate(original)) original = now;
          // a tooltip with a key in it ("Hide the sidebar (⌘B)") is found by pattern, as text is
          const to = original === null ? null : translate(original);
          if (!to) { if (node.hasAttribute(originalKey)) node.removeAttribute(originalKey); continue; }
          node.setAttribute(originalKey, original);
          node.setAttribute(key, language === "zh" ? to : original);
        }
      }
    }
  }
  const observer = new MutationObserver(() => {
    if (!scheduled) { scheduled = true; requestAnimationFrame(update); }
  });
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  window.freehandTranslate = (source) => language === "zh" ? translate(source) ?? source : source;
  window.freehandLanguage = (value) => {
    language = value;
    document.documentElement.lang = value === "zh" ? "zh-CN" : "en";
    window.drawUsage?.();
    update();
  };
})();
