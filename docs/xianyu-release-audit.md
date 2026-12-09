# MouseShare v0.7.10 闲鱼上架深度调研审计与售前售后知识底稿

> 审计基准仓库：`/Users/z/ai_workspace/projects/MouseShare/MouseShare`  
> 审计提交：`608de3c`（产品代码提交 `4782408`，版本号 `0.7.10`）  
> 审计方式：逐行核查全部核心源码、打包与 CI 脚本、本地与历史构建产物，并在本机 Apple Silicon Mac mini（macOS 26.7.1 arm64）完成自动化测试、全新打包与实机烟雾运行验证。

---

## 一、真实支持平台与架构核查（零虚标）

### 1. 各平台与芯片架构支持矩阵

| 操作系统与架构 | 源码实现状态 | 最低系统要求 | 本次 v0.7.10 交付包覆盖 | 实机验收状态 | 售前标注建议 |
| --- | --- | --- | --- | --- | --- |
| **Windows 10 / 11（64 位 x64）** | 完整实现（Win32 Raw Input + LL 钩子 + SendInput） | Windows 10 64 位（`windows.iss` 强制 `x64compatible`） | **已包含** `Setup.exe`（Windows 11 实机编译产物） | Windows 11 x64（10.0.26200）实机安装、双机联网、283 项测试通过 | **主推支持**（注明 64 位 Win10/11） |
| **macOS Apple Silicon（M1–M4，arm64）** | 完整实现（Quartz HID EventTap + CursorShield） | macOS 13.0+（`Info.plist` `LSMinimumSystemVersion=13.0`） | **已包含** `.dmg`（本机全新 ad-hoc 签名打包实测） | Apple Silicon Mac mini（macOS 26.7.1）实机安装、双机联网、296 项测试通过 | **主推支持**（注明 M1/M2/M3/M4 芯片） |
| **macOS Intel（x86_64）** | 完整实现（同 `macos.py`，CI 配有 `macos-15-intel`） | macOS 13.0+ | **未包含 v0.7.10**（本机为 arm64 无法交叉编译；仓库仅有旧版 `v0.7.5`） | `v0.7.5` 曾通过 CI 260 项测试 | 补齐 CI v0.7.10 包前，**暂不承诺 Intel Mac** |
| **Linux X11 / Xorg（x64 / ARM64）** | 完整实现（XInput 2.1+ / XTEST / XRandR / D-Bus） | x64：Ubuntu 22.04+ / Debian 12+（glibc 2.35+）；ARM64：Ubuntu 24.04+ / Debian 13+（glibc 2.39+） | **未包含 v0.7.10**（需 Linux 环境或 CI 编译；仓库仅有旧版 `v0.7.5`） | **无实体机验收**（仅 CI Xvfb 虚拟桌面自动化测试） | **暂不作为闲鱼主打平台**，若咨询需如实告知仅支持 X11（Wayland 仅传文件）且无实机验收 |
| **Windows ARM64** | 未适配构建（`windows.iss` 限制 `x64compatible`） | — | 无 | 未测试 | **明确标注不支持** |
| **Windows 7 / 8 / 32 位** | 不支持（Python 3.13 + PySide6 6.10.3） | — | 无 | 不支持 | **明确标注不支持** |
| **Linux Wayland** | 仅支持文件传输与前台手动剪贴板同步，无法共享键鼠 | — | 无 | 仅 CI | **明确标注键鼠需切换 X11** |
| **iOS / iPadOS / Android** | 无代码实现 | — | 无 | 无 | **明确标注不支持手机平板** |

### 2. 重点核查：多台 Windows 互控与 Mac + Windows 跨系统支持

逐行核查 `mouseshare/engine.py`、`mouseshare/network.py`、`mouseshare/topology.py` 与 `mouseshare/input/windows.py` 确认：

1. **完全对等 P2P 架构（无需区分主控端 / 被控端）**：
   - 每个实例启动时同时开启 TCP 24872 监听（`Network.start`）、UDP 24871 局域网发现（`Discovery.run`）与主动发起连接能力（`Network.connect`）。
   - 单台电脑最多同时连接 **7 台其他已配对电脑**（`network.py:385`，共 **8 台**，对应 `topology.py:8` `MAX_DEVICES = 8`）。
   - 任意一台电脑都可以作为物理键鼠源端进入 `sending` 状态，或作为目标端进入 `receiving` 状态，或在 3 台及以上连续跨屏（A → B → C）时处于 `standby` 中继状态，原物理主机始终直接与当前目标通信。
2. **Windows 同时作为主控端（Sender）与被控端（Receiver）的逐行源码核实**：
   - **作为主控端（发出键鼠控制其他 Windows 或 Mac）**：`mouseshare/input/windows.py` 在独立消息循环线程注册 `WM_INPUT` 原始鼠标输入（`RIDEV_INPUTSINK`，解决屏幕边缘像素坐标贴边停住时的持续向外推力检测 `edge_pressure_moves`）、`WH_MOUSE_LL`（14）和 `WH_KEYBOARD_LL`（13）低级钩子；切换出控制权时启动 `WindowsCursorShield`（`windows_cursor.py`，透明工具窗隐藏本地光标）并拦截本地键鼠事件不落入本机应用。支持 5 键鼠标（左/右/中/侧键 X1/X2）、水平+垂直滚轮、扫描码 + `MapVirtualKeyW` 兜底映射 USB HID 物理键码。
   - **作为被控端（接收另一台 Windows 或 Mac 的键鼠控制）**：`mouseshare/input/windows.py` 使用 Win32 `SendInput` 注入带自定义标记 `MARKER = 0x4D534852` 的绝对虚拟桌面坐标鼠标移动（`MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE_NOCOALESCE`，原生适配多显示器与高 DPI 缩放）、5 键点击、水平/垂直滚轮以及硬件扫描码键盘输入；因钩子过滤 `MARKER` 与注入位，不会产生输入回环。本机键盘或鼠标操作会立即收回控制权（`local_keyboard_reclaims = True`）。
   - **结论**：**「多台 Windows 互控（如 Windows 台式机 + Windows 笔记本 / 2–8 台 Windows）」在源码层面 100% 原生完整支持**，与「Mac + Windows 跨系统」使用完全相同的安装包与对等逻辑。
   - **诚实边界补充**：`docs/ACCEPTANCE.md` 中的实机验收主要围绕「Windows 11 ↔ Apple Silicon Mac」展开，源码和自动化测试完整覆盖多机 TLS 通信与控制状态机，双 Windows / 多 Windows 真实多机场景建议在闲鱼开卖前再用两台 Windows 实机跑一遍完整跨屏与剪贴板核验。
3. **本机交叉编译 Windows 产物的真实卡点**：
   - `scripts/build.py` 使用 `PyInstaller 6.22.3` 打包当前宿主机的 Python 3.13 与 PySide6 Qt 原生二进制库，**无法在 macOS 上直接交叉编译出 Windows `.exe` 或便携 `.zip`**，必须在对应操作系统与架构上本地构建，或通过 `.github/workflows/build.yml` 的 `windows-latest` runner 构建。
   - 核查仓库已有产物发现：`artifacts/v0.7.10-local/MouseShare-0.7.10-Windows-x64-Setup.exe`（30.3 MB，SHA-256 `dbf35dd1629fe5b06eefdd962a2d2da50e0ad1c8e580a89f289d21e9712fa749`）是由主人的 Windows 11 机器基于完全一致的产品代码提交 `4782408` 编译生成，并有完整实机安装测试记录（`windows-verified.json`、`windows-tests.txt` 283 passed），可以直接纳入交付包。
   - **缺口记录**：`v0.7.10` 的 Windows 便携免安装版（`Windows-x64-portable.zip`）未从 Windows 拷回本地（仓库最新便携版为 `v0.7.8-local` 与 `packages-v0.7.5`）；如果买家公司电脑没有管理员权限无法运行 `Setup.exe`，需要后续在 Windows 或 CI 补打 `v0.7.10` 便携版 ZIP。

---

## 二、已实现并核实的功能清单 vs 未实现与已知局限

### 1. 已实现并可用的核心功能（源码逐项核实）

- **即时跨屏键鼠共享（`engine.py`、`displays.py`、`topology.py`）**：
  - 鼠标碰触相接屏幕边缘立即切换，零停留延迟；支持上/下/左/右四方向、错位排列、多台电脑不同分辨率与 DPI 缩放适配。
  - 自动读取每台电脑的全部活动显示器（Windows `EnumDisplayMonitors`、macOS `CGGetActiveDisplayList`、Linux `XRRGetMonitors`），支持多屏主机从外侧显示器跨屏与负坐标，热插拔显示器时自动安全收回控制并更新拓扑。
  - 可视化拖拽「屏幕布局」编辑器（`layout_ui.py`），带边缘磁吸、数值微调与显示高度比例调节，保存后自动同步给已配对的 v0.5.0+ 设备；关闭布局时可退回简单的双机方向设置。
  - 支持最多 8 台电脑对等互联与连续多跳跨屏（A → B → C）。
  - 接收端鼠标速度倍率可调（`0.25×` – `4.0×`）；接收端默认显示可换色/可关闭的穿透光圈（青绿/蓝/紫/橙，`pointer_ui.py`）。
  - 笔记本无外接鼠标友好：触控板直接跨屏，或按 `Ctrl+Alt+空格`（Mac：`Control+Option+Space`）一键切换控制目标并再次按下收回。
- **跨系统键盘与输入法兼容（`input/keymap.py`、`input/macos.py`、`engine.py`）**：
  - 全键盘通过 USB HID 物理键码跨系统映射（字母、数字、符号、F1–F12、方向/导航键、小键盘、左右修饰键），中文输入由接收端输入法原生处理。
  - 接收端可选开启「交换 Ctrl 与 ⌘ / Win」（`swap_ctrl_meta`），解决 Windows 与 Mac 复制粘贴快捷键习惯差异。
  - Mac 接收端专属体验（`macos.py:32` `local_keyboard_reclaims = False`）：Windows 鼠标控制 Mac 时，可直接敲 Mac 自己的键盘打字或 `⌘+Tab` 切窗口，同时保持远端鼠标可用；且 v0.7.10 新增打字 150ms 内 1 逻辑点微移暂缓机制，减少鼠标轻抖误唤醒隐藏光标。
- **剪贴板共享（`clipboard.py`、`file_clipboard.py`）**：
  - 自动同步文字、HTML 富文本（合计上限 2 MiB）和截图/图片（PNG，上限 1600 万像素，单次剪贴板帧上限 8 MiB），仅同步连接后新复制的内容，带防回传标记并自动跳过密码管理器私密剪贴板。
  - **按需跨机文件复制粘贴**：在源电脑复制文件/文件夹，切到目标电脑按 `Ctrl+Alt+V`（Mac `Control+Option+V`）或直接按系统 `Ctrl+V` / `⌘V`（默认开启，仅当收到新鲜远端文件提议时接管），自动流式传输并校验后粘贴进目标窗口；支持 `Ctrl+Alt+C` 主动共享复制；支持可选「预先接收文件」（64 MiB 以内）以解锁系统右键「粘贴」；Windows 与 Ubuntu GNOME 可选开启文件管理器右键「接收文件到此处（MouseShare）」。
- **局域网加密大文件传输（`sharing.py`、`drop_overlay.py`、`backdrop.py`）**：
  - 单批最高 **100 GiB**、**4096 个文件/文件夹**、**32 层目录**；128 KiB 分块流式传输（不爆内存）、逐文件 SHA-256 校验、存入独立时间戳子文件夹防止同名覆盖；显示实时进度、速度、剩余时间，支持取消与重发，本机保留最近 20 条元数据记录。
  - 支持软件内拖拽/文件选择/文件夹选择/边缘毛玻璃投递提示（macOS `NSVisualEffectView` / Win11 Desktop Acrylic，无需屏幕录制权限；松手发送、Esc 取消，接收端从记录拖出）。
- **局域网自动发现与端到端加密安全（`network.py`、`security.py`）**：
  - UDP 24871 组播（`239.255.77.77`）+ 广播（`255.255.255.255`）自动发现，支持手动 IPv4 直连绕过隔离。
  - TCP 24872 全程 TLS 1.2+ 加密；首次启动本地生成 ECDSA P-256 证书和私钥，采用提交-揭示随机挑战 + ECDSA 私钥持有证明 + 双端核对 6 位配对码确认，信任后证书指纹固定自动重连。
  - 0.7 秒心跳与 3.5 秒断线超时自动释放远端按键并恢复本机控制。
  - 无云端中转、无账号、断外网纯内网可用、不记录按键与剪贴板内容。
- **游戏模式与安全边界保护（`games.py`、`engine.py`、`linux_session.py`）**：
  - 全局快捷键随时开启/关闭游戏模式与紧急收回键鼠；游戏模式双向锁定共享并中止传输。
  - Windows 端自动检测前台全屏窗口及 **32 组默认热门游戏进程**（三角洲行动、英雄联盟、无畏契约、CS2、PUBG、Apex、原神、黑神话：悟空等），支持自定义编辑与一键补齐。
  - 锁屏、UAC 安全桌面、系统休眠自动安全暂停。
- **日常体验细节（`app.py`、`startup.py`、`permissions.py`、`i18n.py`）**：
  - 关闭窗口常驻系统托盘/菜单栏；单实例防重开；可选登录开机自启；内置简体中文 / 英文即时切换（跟随系统自动识别）；macOS 内置交互式两步权限引导向导。

### 2. 未实现的功能与真实局限（售前必须如实说明）

| 类别 | 未实现项 / 真实边界 | 源码/事实依据 |
| --- | --- | --- |
| **功能边界** | **不支持画面投屏、远程桌面或虚拟扩展屏**（每台电脑使用自己的显示器，MouseShare 共享键鼠、剪贴板与文件） | 产品定位与协议 `protocol.py` |
| **网络边界** | **不支持跨外网/互联网远程控制**（仅限同一可互通局域网 IPv4，无云中转） | `network.py` |
| **文件拖放** | **不支持按住文件跨物理屏幕边缘直接拖进另一台电脑任意窗口**（采用「边缘毛玻璃投递提示 → 对方接收 → 从记录拖出」或「复制后在目标端按粘贴」实现） | `docs/SHARING.md`、`drop_overlay.py` |
| **断点续传** | **大文件传输中断后从头重传**，暂无断点续传 | `sharing.py` |
| **多屏布局** | 同一电脑的多块显示器在布局画布中**按系统排列成组拖动**，暂不支持在软件里单独拆分拖动某一台电脑的副屏 | `layout_ui.py` |
| **自动游戏模式** | **仅 Windows 支持**全屏与 32 组游戏进程自动检测；macOS / Linux 仅支持手动游戏模式 | `app.py:525-543`、`input/base.py:147` |
| **系统右键扩展** | 仅支持 Windows 资源管理器与 Linux GNOME Nautilus，**macOS Finder 暂不支持右键菜单扩展** | `context_menu.py:87-118` |
| **权限隔离（UIPI）** | Windows 端以普通用户运行，**无法向管理员权限窗口（任务管理器、UAC 弹窗、注册表等）及锁屏界面注入键鼠**；macOS 锁屏与密码安全输入区（Secure Input）同理 | `input/windows.py:368`、`input/macos.py:173` |
| **反作弊兼容** | 内核级反作弊游戏（如 Vanguard / ACE / BattlEye / EAC）可能限制全局输入钩子或模拟输入，游戏期间应保持游戏模式开启 | `README.md`、`docs/GAMES.md` |
| **其他设备** | 不支持音频共享、摄像头/USB 外设透传、手机/平板 | 源码全量核查 |
| **已知边缘观察** | 第三方语音输入法（如豆包语音）在 Mac 接收端偶发不上屏现象尚未抓到实机根因，普通键盘及输入法打字正常 | `artifacts/v0.7.10-local/MouseShare-0.7.10-现场验收.md` |

---

## 三、代码签名、系统安全弹窗与隐私风险核查

普通买家电脑上实际会遇到的系统拦截与处理步骤，逐项实测确认如下：

### 1. 重大隐私核查发现（已在新交付包修复）
- 核查本机签名配置 `~/Library/Application Support/MouseShare-build/signing-identity` 及已有产物 `artifacts/v0.7.10-local/MouseShare-0.7.10-macOS-arm64.dmg` 发现：原本地构建使用了个人 `Apple Development` 证书签名，导致两个后果：
  1. `spctl -a -vv` 仍为 **`rejected`**（Apple Development 证书不具备 Gatekeeper 公证放行能力，外发给买家照样弹窗拦截）；
  2. 二进制签名信息 `codesign -dv` 中直接暴露了开发者的**个人 QQ 邮箱与姓名**。
- **处理措施**：本次交付包中的 `MouseShare-0.7.10-macOS-arm64.dmg` 已通过 `MOUSESHARE_SIGN_IDENTITY=-` 重新以干净的 **ad-hoc 临时签名**编译打包，经 `codesign -dv` 核验 `Signature=adhoc`、`TeamIdentifier=not set`，**零个人邮箱与身份信息残留**。

### 2. 买家电脑真实会遇到的弹窗与逐步放行方案

| 平台 | 买家会遇到的真实提示 | 原因 | 买家一步步解决方式 |
| --- | --- | --- | --- |
| **Windows 10/11** | 蓝底「Windows 已保护你的电脑 / 未知发布者」（SmartScreen） | 安装包 `Setup.exe` 未购买商业 Authenticode 代码签名证书（PE Cert Table Size = 0） | 弹窗点 **「更多信息」→「仍要运行」** |
| **Windows 10/11** | UAC 管理员确认弹窗 | 安装至 `Program Files` 并写入专用网络防火墙规则 | 点击 **「是」**；安装完成后软件以普通用户运行 |
| **Windows 10/11** | Windows Defender / 360 / 火绒误报提醒 | 未签名 PyInstaller 打包程序 + 全局低级键鼠钩子（`WH_KEYBOARD_LL`/`WH_MOUSE_LL`）易触发启发式告警 | 核对 `SHA256SUMS.txt` 后在杀软中将 `MouseShare.exe` 设为信任（保持杀软开启） |
| **Windows 10/11** | 搜不到电脑或连不上 | 新 Wi-Fi 默认「公用网络」，安装程序添加的防火墙规则仅对 **专用网络（Private）本地子网** 生效（TCP 24872 / UDP 24871） | 系统设置 → 网络和 Internet → 当前网络属性 → 改为 **「专用网络」** |
| **macOS 13+** | 「Apple 无法验证 MouseShare 是否包含恶意软件」/「无法打开，因为无法验证开发者」 | 未购买 Apple Developer ID Application 证书与公证（Notarization），下载文件带 `com.apple.quarantine` 属性 | 先尝试打开一次点取消/完成 → 打开「系统设置 → 隐私与安全性」→ 底部点 **「仍要打开」** 并输入密码/Touch ID；若报「已损坏」，终端运行 `xattr -dr com.apple.quarantine /Applications/MouseShare.app` |
| **macOS 13+** | 首次启动弹出权限引导向导 | macOS 强制要求手工授权「辅助功能」「输入监控」「本地网络」 | 按软件内置向导分两步开启「辅助功能」和「输入监控」，按提示退出重开；弹窗询问「本地网络」点「允许」；注意每次升级 ad-hoc 签名新版需重新勾选授权 |

---

## 四、本机编译测试与交付压缩包实测验证

### 1. 本机验证结果（2026-12-05，Mac mini arm64 / macOS 26.7.1）
- **代码静态检查**：`.venv/bin/python -m ruff check .` → `All checks passed!`
- **自动化测试套件**：`.venv/bin/python -m pytest -q` → `296 passed, 33 skipped in 8.99s`（Windows 侧已有同代码实机测试记录 `283 passed, 46 skipped`）。
- **全新 macOS arm64 无隐私签名构建**：执行 `MOUSESHARE_SIGN_IDENTITY=- .venv/bin/python scripts/build.py` 成功产出 `dist/MouseShare-0.7.10-macOS-arm64.dmg`。
- **产物完整实测校验**：
  - `hdiutil verify dist/MouseShare-0.7.10-macOS-arm64.dmg` → `VALID`。
  - 挂载 DMG 后 `codesign --verify --deep --strict` 通过；`codesign -dv` 确认 `Signature=adhoc` 且无个人身份信息。
  - `otool -L` 扫描主程序与 `Contents/Frameworks` 下全部 `.dylib`/`.so` → **零 `/opt/homebrew`、`/usr/local` 或 `/Users/` 外部依赖，100% 自包含**。
  - 挂载镜像内直接运行 `MouseShare --smoke-test` → `MouseShare 0.7.10 smoke test OK (Darwin arm64)`；运行 `--drop-smoke-test` → `MouseShare drop overlay smoke OK; native blur=True`。
  - 无头模式启动 `QT_QPA_PLATFORM=offscreen dist/MouseShare.app/Contents/MacOS/MouseShare --demo` 持续运行 2.5 秒无崩溃，正常响应退出信号。
- **Windows 安装包核验**：`artifacts/v0.7.10-local/MouseShare-0.7.10-Windows-x64-Setup.exe` 核对 PE32 Inno Setup 6 结构、`0.7.10` 版本标记、无个人邮箱、SHA-256 与 Windows 11 实机验收报告 `windows-verified.json` 完全一致。

### 2. 可交付压缩包清单与校验
- **绝对路径**：`/Users/z/ai_workspace/projects/MouseShare/MouseShare/dist/MouseShare-0.7.10-Win+Mac交付包.zip`
- **文件大小**：67.90 MiB
- **ZIP SHA-256**：`c5bc50201a4f98ed46a1f8e5c19152bb75969ee82c3c3ee68570a96b67ac4040`
- **编码与实测**：全部条目均带 UTF-8 标志位（Windows 资源管理器与 macOS 归档实用工具解压中文零乱码），已执行独立目录完整解压 + `shasum -a 256 -c SHA256SUMS.txt` 全项 `OK` + 解压后 DMG 再次 `hdiutil verify` 通过。
- **包内文件结构**：
  ```text
  MouseShare-0.7.10-交付包/
  ├── 安装与使用指南.pdf                            (7 页排版中文 PDF，非技术买家双击即看)
  ├── 安装与使用指南.md                             (同版 UTF-8 Markdown 文档)
  ├── SHA256SUMS.txt                                (全部文件真实 SHA-256 校验清单)
  ├── Windows/
  │   └── MouseShare-0.7.10-Windows-x64-Setup.exe  (30.3 MB，Win10/11 64位实机验收版)
  └── macOS/
      └── MouseShare-0.7.10-macOS-arm64.dmg        (40.1 MB，M1–M4 全新 ad-hoc 签名实测版)
  ```

---

## 五、闲鱼上架核心卖点与售前售后知识底稿

### 1. 核心使用场景（买单人群与痛点）
1. **双 Windows / 多 Windows 办公桌搭（台式机 + 笔记本 / 多主机）**：主力 Windows 台式机 + 公司配发 Windows 笔记本，或者电商/剪辑/开发工作室桌面摆 2–4 台 Windows，桌上放两三套键鼠占地又总拿错鼠标。用 MouseShare 一套键鼠丝滑划屏控制全部机器，还能直接 `Ctrl+C / Ctrl+V` 传文件和截图。
2. **Mac + Windows 跨系统双机协作**：主力 Windows 台式机（办公/渲染/游戏）+ MacBook 或 Mac mini（写代码/日常/生态应用）。桌面只需留一套顺手的键鼠，跨屏无感切换，勾选「交换 Ctrl 与 ⌘」就能沿用熟悉的复制粘贴手感，而且在 Mac 上打字时用 Mac 键盘、移动鼠标继续用 Windows 鼠标互不冲突。
3. **无外接键鼠的双笔记本极简出行**：出差或桌面空间有限时，单靠一台笔记本的触控板就能跨屏或按 `Ctrl+Alt+空格` 控制旁边的另一台笔记本，互传文档、截图不用找 U 盘或发微信文件传输助手。
4. **内网/隐私敏感办公环境**：研发机、财务机、断外网局域网环境，无法用微信/网盘传文件也不敢走云端中转工具；MouseShare 纯局域网直连 TLS 加密，无账号无云端，断外网照常工作。

### 2. 如何使用（两套高频场景 3 分钟上手概览）
完整逐步图文文档已内置在交付包《安装与使用指南.pdf/.md》中（源码路径 `docs/安装与使用指南.md`），核心闭环如下：
- **场景 A：多台 Windows 互控（2–8 台）**
  1. 每台 Windows（10/11 64 位）安装同一份 `Setup.exe`（SmartScreen 点「更多信息 → 仍要运行」，保留防火墙规则勾选）。
  2. 确认每台 Windows 所连 Wi-Fi/网线均设为「专用网络」，且在同一局域网下。
  3. 任意一台打开「设备连接」→ 选中对方点「配对并连接」（搜不到就点右下角「通过 IP 连接」输入对方局域网 IPv4）→ 两端核对相同 6 位配对码并分别确认。
  4. 打开「屏幕布局」，按真实桌面摆放拖动各电脑矩形让边缘紧贴 → 点「保存并应用布局」→ 鼠标滑过边缘即刻跨屏。
- **场景 B：Mac + Windows 跨系统共用一套键鼠**
  1. Windows 完成安装并设为「专用网络」；Mac（M 系列芯片）拖入「应用程序」→ 隐私与安全性「仍要打开」→ 按内置向导开启「辅助功能」「输入监控」并允许「本地网络」。
  2. 同一局域网内发起配对、两端核对 6 位配对码确认、在「屏幕布局」拖齐边缘保存。
  3. 在接收端「共享设置」按习惯勾选「交换 Ctrl 与 ⌘ / Win」并微调鼠标速度倍率即可长期自动重连使用。

### 3. 方便在哪（与主流方案的客观对比）

| 对比维度 | MouseShare（本工具） | 硬件 KVM 切换器 | 蓝牙多设备鼠标/键盘 | Synergy / ShareMouse（海外付费软件） |
| --- | --- | --- | --- | --- |
| **切换方式** | 鼠标滑到屏幕边缘**自动瞬间跨屏**，键盘同步跟随 | 需伸手按切换器实体按键，存在 1–3 秒 USB 重连黑屏/卡顿 | 需反复翻鼠标/键盘切通道，键鼠容易切不同步 | 支持跨屏，但商业版门槛高 |
| **跨机剪贴板与传文件** | **原生支持**文字、富文本、截图自动同步 + 最高 100 GiB 文件复制粘贴与拖拽 | **不支持** | **不支持** | 免费版受限或需高价 Pro 版 |
| **多机与跨系统** | 支持多台 Windows 与 Mac+Win 混连，最多 8 台可视化拖拽布局 | 受限于接口数量（常见仅 2 口/4 口），走线杂乱 | 常见最多 3 台且通道切换繁琐 | 跨平台支持好，但多机/多屏常需付费升级 |
| **安全与网络** | 纯局域网 TLS 1.2+ 加密 + 6 位配对码，**无账号、无云端、断外网可用** | 纯物理隔离 | 蓝牙直连 | 部分商业软件需登录账号联网激活 |
| **游戏防误切** | Windows 内置 32 组热门游戏 + 全屏自动锁定，一键热键保护 | 物理独占无误切 | 通道独立无误切 | 多数缺少中文热门游戏进程默认保护 |
| **成本与中文体验** | 一次交付无订阅，全中文界面与中文安装指南 | 稳定 4K 高刷 KVM 常见 ¥200–¥800+ 且占桌面理线 | 换全套多模键鼠成本数百元 | Synergy 付费买断/订阅，ShareMouse 专业版约 $49–$89 且英文为主 |

### 4. 售前售后高频 FAQ（15 问标准回复库）

1. **Q：支持两台或多台 Windows 电脑互控吗？（比如 Windows 台式机 + Windows 笔记本）**  
   A：完全支持。MouseShare 是对等架构，两台或多台 Windows 10/11（64 位）都安装同一份安装包即可，每台既能控别人也能被别人控，最多同时连 8 台电脑。
2. **Q：支持 Mac 和 Windows 跨系统共用一套键鼠吗？支持哪些芯片？**  
   A：支持。当前交付包覆盖 **Windows 10/11 64 位（x64）** 和 **Apple Silicon Mac（M1/M2/M3/M4，macOS 13+）**。暂不支持 Windows ARM 电脑、Win7/Win8、32 位系统及手机/平板；Intel 芯片老款 Mac 拍前请先联系确认版本。
3. **Q：这是投屏软件吗？能把笔记本变成台式机的副屏吗？**  
   A：MouseShare 是局域网多电脑键鼠、剪贴板与文件共享工具，每台电脑使用各自的显示器，鼠标滑过边缘无缝操作另一台电脑。如需屏幕画面投屏或虚拟扩展屏，建议选用专门的投屏/远程桌面工具。
4. **Q：两台电脑必须连同一个 Wi-Fi 吗？没有外网（纯内网）能用吗？**  
   A：只需处于同一个可互通的局域网即可（一台插网线、一台连同一路由器的 Wi-Fi 也可以）。软件纯本地局域网直连，不需要外网、不需要注册账号，断外网只连路由器照常使用。
5. **Q：Mac 和 Windows 复制粘贴快捷键不一样，会很难适应吗？**  
   A：软件内置「交换 Ctrl 与 ⌘ / Win」开关，在接收端的「共享设置」勾选后即可沿用你惯用的复制粘贴手势；中文打字会自动调用当前被控电脑自己的输入法。
6. **Q：能不能跨电脑复制文字、截图和传文件？大文件支持多大？**  
   A：支持。连上后新复制的文字、网页富文本（2 MiB 内）和截图/图片（8 MiB / 1600 万像素内）自动同步；文件与文件夹支持像本地一样 `Ctrl+C` 后到另一台按 `Ctrl+V`（或 `Ctrl+Alt+V`）按需传过来并自动粘贴，也支持拖拽进软件或边缘投递，单批上限 100 GiB / 4096 项，全程 SHA-256 校验。
7. **Q：下载后 Windows 弹「Windows 已保护你的电脑」或杀毒软件提醒怎么办？安全吗？**  
   A：因为本软件是独立开发工具，未购买昂贵的商业代码签名证书，加上跨屏控制需要读取与模拟键鼠输入，Windows SmartScreen 或杀软首次会弹出「未知发布者」提醒。请先核对交付包内 `SHA256SUMS.txt` 校验值，在 SmartScreen 点「更多信息 → 仍要运行」；如遇杀软拦截，将 `MouseShare.exe` 加入信任区即可（保持杀软开启）。软件纯局域网运行，无云端上报，不记录按键与剪贴板。
8. **Q：Mac 提示「无法验证开发者」或「已损坏，无法打开」怎么办？**  
   A：同样因未购买 Apple 商业公证，macOS 会拦截网络下载的未公证应用。先将应用拖进「应用程序」，尝试打开一次后前往「系统设置 → 隐私与安全性」底部点「仍要打开」；若提示「已损坏」，在终端执行 `xattr -dr com.apple.quarantine /Applications/MouseShare.app` 即可，随包 PDF 指南有完整截图级文字步骤。
9. **Q：Mac 已经打开软件了，为什么不能跨屏或不能被控制？**  
   A：macOS 系统强制要求给软件开启「辅助功能」和「输入监控」两项权限，并在弹窗时允许「本地网络」。点击软件左侧「系统权限」，按向导两步点击开启，若系统提示「退出并重新打开」请重启软件。覆盖升级新版本后如开关已亮但无效，在系统设置里先「－」删掉 MouseShare 再「＋」重新添加即可。
10. **Q：两台电脑都在列表里搜不到对方，怎么排查？**  
    A：按顺序排查 4 步：① 确认两台电脑连在同一路由器局域网（关闭路由器 AP/访客隔离，临时关闭全局 VPN）；② 确认 Windows 当前网络已设为「专用网络」（公用网络会挡防火墙规则）；③ 确认防火墙放行 TCP 24872 与 UDP 24871，Mac 允许「本地网络」；④ 直接点首页右下角「通过 IP 连接」，手动输入对方的局域网 IPv4（如 `192.168.1.20`）即可绕过自动发现。
11. **Q：已经显示「已连接」，但鼠标滑到边缘过不去怎么办？**  
    A：排查 4 点：① 检查两端是否处于「游戏模式」或「暂停共享」（Windows 开全屏视频也会触发全屏保护，可在游戏模式页取消「全屏自动开启」）；② 打开「屏幕布局」确认两台电脑矩形边缘确实紧贴，且点击了「保存并应用布局」；③ 检查 Mac 侧栏是否显示「系统权限 · 已就绪」；④ 跨屏时不要按住鼠标按键或键盘键（软件刻意在拖动/按键期间防误切）。
12. **Q：打游戏时会不会一甩鼠标滑到另一台电脑上去？**  
    A：不会。Windows 端默认开启自动游戏保护（识别全屏窗口 + 32 组热门游戏进程如 LOL、三角洲行动、CS2、瓦罗兰特、PUBG、原神等），触发时自动把键鼠锁在本机；也可随时按 `Ctrl+Alt+F12`（Mac：`Control+Option+F12`）手动锁死。涉及强内核反作弊的游戏，建议开局前保持开启游戏模式。
13. **Q：控制另一台 Windows 时，为什么点不动任务管理器或管理员弹窗？**  
    A：MouseShare 平时以普通用户身份运行以保障系统安全，Windows 的 UIPI 安全机制限制普通程序操作「以管理员身份运行」的窗口、UAC 弹窗和锁屏界面，遇到这类系统窗口时用该电脑本机键鼠点一下即可。
14. **Q：用着用着想立刻把键鼠收回来，或者卡住了怎么办？**  
    A：任何时候按 **`Ctrl+Alt+Esc`**（Mac：**`Control+Option+Esc`**）都会立刻强制收回本机键鼠并释放远端所有按键；也可以直接在被控电脑上动一下它自己的鼠标。万一断网，3.5 秒内两端也会自动释放并恢复本机控制。
15. **Q：售后范围和退款边界是什么？**  
    A：交付包内含完整安装包与图文级中文 PDF 指南，售前请先确认系统版本（Win10/11 64 位、M 系列 Mac macOS 13+）与同一局域网环境。因虚拟资料具备可复制性，发送后非软件无法运行原因原则上不支持无理由退款；若买家在符合要求的 Win10/11 x64 或 M 芯片 Mac 局域网环境下按排查流程仍无法建立基本连接，经核实确属本软件兼容性问题，可全额退款。

### 5. 闲鱼合规避坑指南与合规文案底稿

- **严格定位**：始终将商品表述为 **「局域网多电脑键鼠共享工具 / 跨屏办公效率软件」**。
- **高危违禁词黑名单（标题、正文、图片文字、聊天回复中严禁出现）**：
  - 严禁出现：`外挂`、`辅助`、`连点器`、`脚本`、`宏`、`群控`、`同步器`、`多开`、`搬砖`、`工作室控机`、`破解`、`免激活`、`去授权`、`激活码`、`免费白嫖商业版`、`远程监控`、`隐蔽控制`。
- **合规推荐标题示例**（任选一条微调）：
  - `自研局域网多电脑键鼠共享工具 多台Windows互控 Mac+Win跨屏办公 剪贴板传文件`
  - `一套键鼠控制多台电脑 局域网跨屏共享软件 支持双Win/多Win与Mac+Windows 附中文指南`
- **合规商品详情要点模板**：
  > 桌面摆了两台 Windows（台式机+笔记本）或者 Mac+Windows，总要摆两套键鼠来回换？  
  > 本工具是个人自研的**局域网多电脑键鼠、剪贴板与文件共享工具**（v0.7.10），纯局域网加密直连，无账号、无云端，断外网照常使用：  
  > 1. **一套键鼠无缝跨屏**：支持多台 Windows 10/11（64位）互控，也支持 Mac（M1–M4）与 Windows 跨系统互控，最多连 8 台，可视化拖拽排列屏幕位置。  
  > 2. **剪贴板与文件直传**：文字、富文本、截图复制即同步；文件支持跨电脑直接复制粘贴（单批最高 100 GiB），局域网满速传输并做完整性校验。  
  > 3. **办公与游戏兼顾**：Windows 内置全屏与 32 款常见游戏防误跨屏保护，随时热键收回控制权。  
  > 4. **发货内容**：Windows 64 位安装包 + Apple Silicon Mac 安装包 + 7 页详细中文 PDF 安装排查指南 + 校验码（发网盘/邮箱）。  
  > **拍前必看**：仅限同一局域网下的电脑使用，非远程投屏软件；暂不支持手机/平板、Win7、32位系统、Windows ARM 及 Intel 老款 Mac；独立开发工具暂未购商业签名，首次运行需按指南点击系统放行，介意系统安全提示的买家慎拍。

---

## 六、上架前需主人拍板的阻断项与经营建议

在真正发布闲鱼商品前，以下 **5 项真实事实**需要主人拍板决策：

1. **【架构覆盖决策】Intel Mac 与 Linux v0.7.10 包暂缺**
   - 本机为 Apple Silicon Mac mini，PyInstaller 无法交叉编译 `macOS-x86_64` 与 Linux 包；当前交付 ZIP 覆盖最主流的 **Windows 10/11 x64 + Apple Silicon Mac（M1–M4）**。
   - **选项**：① 先按「Win10/11 64 位 + M 芯片 Mac」直接上架并在详情页写清不含 Intel Mac；② 或由主人推送本地提交到 GitHub 触发 `.github/workflows/build.yml` 全 5 平台 CI 构建后再打包全架构版本。
2. **【签名与弹窗门槛决策】未商业签名会显著拉高闲鱼小白售后咨询量**
   - Windows SmartScreen 蓝屏提示、macOS Gatekeeper「无法验证开发者」+ 两项系统权限手工授权，对非技术买家有一定上手门槛。
   - **建议**：短期内务必在详情页首屏提前告知「无商业签名，首次打开需按指南放行」（筛掉极度排斥弹窗的买家）；长期若销量稳定，建议配置 Apple `Developer ID Application` 证书完成公证（Notarization），可彻底消除 Mac 端拦截提示且免去升级重授权。
3. **【开源与合规透明度决策】软件本身 MIT 开源且软件内自带 GitHub 链接**
   - `LICENSE` 为 MIT，`app.py:203` 侧栏「使用说明」按钮直接跳转公开仓库 `https://github.com/413180794/MouseShare/blob/main/README.md`。
   - **拍板点**：闲鱼商品文案绝不能暗示「闭源独占」或「商业授权码」，应坦诚定位为 **「作者自研整理成品包 + 详细中文安装排错指南 + 售后技术支持」**（卖省心打包、图文教程和一对一排错服务）。如需避免引导买家去 GitHub 看英文/技术文档，也可后续评估是否把「使用说明」改为打开随包中文文档。
4. **【Windows 便携版补齐】公司电脑无管理员权限场景**
   - 本次交付包的 Windows 端为 `Setup.exe`（安装时需要一次管理员权限写 `Program Files` 和防火墙规则）。如果目标买家包含「公司电脑锁死管理员权限」的上班族，建议在 Windows 机器上运行 `python scripts/build.py` 补拷出 `MouseShare-0.7.10-Windows-x64-portable.zip` 便携免安装版一起放入交付包。
5. **【建议定价与分层策略】**
   - 结合工具本身开源属性与未签名带来的售后时间成本：
     - **基础交付版（安装包 + 7 页中文 PDF 指南 + 基础留言答疑）**：建议 **¥9.9 – ¥19.9**（走量、低预期冲突）。
     - **省心安装调试版（交付包 + 1 对 1 远程协助配对/权限/防火墙调通）**：建议 **¥29.9 – ¥49.9**（覆盖小白买家人工时间成本）。
   - **开卖前强烈建议**：主人先用两台真实 Windows 电脑实测一遍 `v0.7.10` 的双 Windows 跨屏、剪贴板与文件粘贴闭环，补齐「双 Windows 实机验收」记录。
