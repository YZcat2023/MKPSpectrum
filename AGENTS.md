# 项目记忆

## 访问范围：桌面、本项目、魔改 Orca、永久档案（2026-12-25，项目第一条）
- 用户没有明确要求时，只访问四处：`C:\Users\Administrator\Desktop`、本项目目录 `D:\MKPSpectrum`、长期允许访问的 `D:\OrcaSlicer` 及其全部子目录（无需逐次确认）、`D:\永久档案`；外加用户 2026-12-18 指定的临时区 `D:\TempFiles`。其它路径一律不列举、不搜索、不读取、不写入。
- 要碰这四处以外的文件，先说清楚要哪个路径、干什么，得到用户同意再动；不要顺手浏览，也不要为了“看看有没有”去扫盘。
- 本项目长期只读例外（2026-12-25）：用户允许自由读取 `C:\Users\Administrator\Documents\MKPSpectrum\Temp` 和 `C:\Users\Administrator\.codex` 及各自子目录，不必逐次询问；不扩大写入、清理或其他项目权限。
- 默认权限自 2026-12-19 起是完全访问（`config.toml` 的 `default_permissions = ":danger-full-access"`），沙盒不再兜底，越界只能靠这条自律。


## 生产工程与 Git 版本管理（2026-12-24）

- MKPSpectrum 和魔改 Orca 直接在现有生产工程修改、增量编译 Release，使用同一生产入口验证。用户已授权日常测试、替换生产版和正常重启，沿用已有授权；有未保存的工程时不得强制关闭。软件验证不包含自动启动实机打印。
- **用 Git 管版本和回退。** 除非用户明确要求独立版本，不为调参、验证或回退另建测试版，不复制整套工程或运行目录，不按轮次另存 EXE、DLL、`.bak`、`.before` 等版本副本。设备配置变更仍按下方设备部署规则单独备份。
- 修改前核对工作区和暂存区。每轮只提交自己改动的文件或片段；同时改到 `D:\MKPSpectrum` 和 `D:\OrcaSlicer\src` 时分别提交，报告对应提交号。回退时按提交撤销相关改动，按需重新构建，保留其他未提交和已暂存的工作。
- 临时输入、输出放在 `D:\TempFiles` 的本轮任务目录。禁止把生产资源目录联接到待清理目录。清理前核对绝对路径，在不跟随链接的前提下检查目录本身及子项；遇到目录联接、符号链接或其他重解析点立即停止，不得把含链接的目录交给 `trash.ps1`、跨盘移动或递归删除。

## 项目归属核对：开错项目要立刻拒绝（2026-11-20）

- 本项目是 3D 打印工科：切片、挤出、耗材、喷嘴/热床、G-code、固件、USB 设备、魔改 OrcaSlicer。
- `D:\Work` 是药物研发科研（文献、受体准备、配体库、虚拟筛选、分子动力学、多肽/蛋白互作、结构图、论文）；`D:\HST` 是艺术与建模（活字、造型、Blender、渲染）。
- 要求的是虚拟筛选、分子对接、文献汇报笔记、结构图、论文，或活字/艺术建模，就是开错项目：第一条回复只提醒并拒绝，指出该去的目录，不查本仓库代码、不运行命令、不改文件。
- 整件事放错才算错；顺带提到工具或设备不算。拿不准先问一句在哪个项目做。

- 写入或更新 `工作总结.docx` 时，禁止把内容写成一整段长段落；必须按进展、结果、问题、后续计划等清晰分条呈现，便于老师快速查看。
- 不管 Word 文档属于什么性质，重要内容都要标黄，但最提倡只标黄重要短语、关键词、关键数字或结论词；不允许整句、整段、整项大范围标黄。交付前要检查关键结论、关键结果、关键问题和后续重点是否以短语级高亮呈现。
- 修改任何 Word 文档时，正文中文和西文字体都必须保持或统一为微软雅黑；拆分 run、添加高亮、插入段落后必须检查 `w:rFonts`，不得让字体散成宋体、Calibri 或其他默认字体。

## U1 / mBrush USB 虚拟网卡与 Klipper 配置部署（本地源码审阅；2026-11-03 现场 SSH 未完成）

- U1 地址从 `Documents\MKPSpectrum\printer_settings.json` 的 `printerAddress` 读取，运行时剥离端口；不要把设备 IP 写死到源代码或文档。SSH 凭据只从用户批准的密钥或凭据存储取得，不要硬编码、放入命令行参数或日志。2026-11-03 本机只读 SSH 尝试未通过认证；不要用源码里的密码绕过，也不要把密码复制到命令、脚本或记录。首次见到的 SSH 主机密钥必须与独立可信来源核对，不得仅凭目标当前呈现的指纹建立信任。
- 静态源码审阅发现：`install_printer_plugin()` 从源码读取 SSH 密码并作为子进程参数传递；`_u1_session_hostkey()` 取得目标当次呈现的指纹后立即信任，未与独立可信记录比对。修复认证和主机密钥校验前禁止使用该部署函数。安装流程还会触碰 `/oem/.debug`、修改设备文件并可能重启 Klipper；部署前必须单独备份并审阅当前 U1 配置。
- mBrush USB 网络由 CDC-ECM/RNDIS 暴露为 U1 上的 `usb0`；mBrush 固定为 `192.168.88.1`，U1 应通过该 USB 链路的 DHCP 获得 `192.168.88.0/24` 内地址。不要把 `.1` 配给 U1，也不要为此改动 U1 的 Wi-Fi/主路由。
- 项目安装器创建 `/usr/local/sbin/mbrush-usb-network`，只处理 `usb0`：接口存在时拉起链路，已有 `192.168.88.x` 地址则直接返回，否则用 `udhcpc` 重试（最多 8 轮、轮间 1 秒）。`/etc/init.d/S59mbrush-usb-network` 在 start/restart 时调用该脚本；`/etc/udev/rules.d/99-mbrush-usb-network.rules` 对 `usb0` 的 `add|change` 事件调用同一脚本。写入后设置可执行权限、重载 udev 规则并运行一次启动脚本。
- 设备侧验证必须检查 `ip link show dev usb0`、`ip -4 addr show dev usb0` 和 `ip route get 192.168.88.1`；路由结果必须经 `dev usb0` 后才调用 mBrush `get_info`。脚本/规则已安装不代表 USB 链路当下已连接。
- `gcode_shell_command.py` 先部署到 Klipper 运行目录 `/home/lava/klipper/klippy/extras/`，并复制到 `/oem/printer_data/klippy/extras/` 做持久化；核实属主/权限和持久副本后再按明确需求重启 Klipper。
- 主配置文件为 `/home/lava/printer_data/config/printer.cfg`。注入前先备份；只在 `#*# <---------------------- SAVE_CONFIG ---------------------->` 标记之前检查和补入缺失 section，保留标记及其后的自动生成内容原样。当前注入器按 section 标题去重，不会更新已存在 section 的内容；需更新时应先明确目标段并做差异检查。写入后核实 section 位置/重复项及配置有效性，再决定是否重启 Klipper。
- 设备侧小文本文件通过 `_remote_write_text(path, content)` 写入：先将 UTF-8 内容 base64 编码，再由远端 `python3 -c` 解码后以二进制写文件，避免 SSH shell 对多行文本/引号的转义损坏。`printer.cfg` 注入则把 Python 注入脚本 base64 编码，经远端 Python 解码并 `exec`；读取 `/home/lava/printer_data/config/printer.cfg`，以首个 `#*#` 为边界拆分普通区与 Klipper 自动生成区，分别检查每个 section 标题，只把缺失段追加到普通区，再拼回自动生成区。无改动返回 `CFG_EXISTS`，有写入返回 `CFG_OK`。现有代码不自动备份且只按标题去重；任何改进都应先备份、保持幂等，并原样保留 `SAVE_CONFIG` 区。
- 仓库内的 `printer.cfg` 只是快照，不保证与 U1 当前配置一致。本次（2026-11-03）因 SSH 认证未成功，未能比较设备现状；每次改设备配置前必须先从 U1 备份并核对当前版本，禁止把仓库快照整份覆盖到设备。历史 USB 成功记录只能说明当时链路可用，不能证明 U1 当前在线或配置未变。
## 手册与截图：只认魔改版 Orca（2026-11-19）

- 用户手册、界面截图、目录与功能描述，一律以魔改版 OrcaSlicer（`D:\MKPSpectrum\reference\OrcaSlicer-src`，当前 2.5.0 分支的本地修改）为准。
- 禁止把旧 Python 版 MKPSpectrum.py / PyQt 界面（首页、准备、预览、平面、绘图仪、激光雕刻、拖刀切割、设备、配置 那一套标签页）的页面或截图当作新版本内容使用；沿用即视为错误交付。
- 需要界面证据时，直接运行 `build\src\Release\orca-slicer.exe` 截图，不得凭旧截图库推断新界面。

## 插件命名与交付口径（2026-11-20）

- Orca 切片插件的名字固定为 **MKPSupport**（mkp_gcode_style.py 的 # name、能力名、安装目录名、dev_install.ps1 的 plugin_name 都必须是 MKPSupport）。
- 不要叫 "MKP G-code Style"、"MKP"、"MKPSupport 后处理" 之类变体；侧栏/欢迎页/关于页的展示名同样是 MKPSupport。
- 插件只提供动作「打开 MKPSupport 控制台」，拉起独立的 pywebview 主程序窗口，不自制侧边栏 GUI。
