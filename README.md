# Remote Screen v3（局域网超低延迟 Linux 远程桌面）

将局域网内的 Linux X11 桌面通过 **Intel VA-API H.264 硬件编码**（或 **MIT-SHM + TurboJPEG 4:4:4 脏分片**）与双通道 WebSocket 推送到 Windows 浏览器中操作，支持**双向剪贴板自动同步**和 **Windows 中文输入法直通**。

```text
Windows 浏览器 (WebCodecs / IME 代理)
    ├── 视频/控制/剪贴板 WebSocket ──> 127.0.0.1:8000 (client/lan_proxy.py 物理网卡直连 + Win32 剪贴板同步)
    └── 局域网直连 (TCP_NODELAY) ────> Linux:8000 (server/screen_server.py -> X11 / VA-API / XTest / XFixes)
```

> 若局域网直连端口被防火墙阻断，`connect.bat` 会自动回退为 `ssh -L` 隧道连接。

---

## 一、目录结构

```text
remote-screen/
├── connect.bat              # 日常双击：连接默认主机并打开浏览器
├── deploy.bat               # 一键部署：上传 server/、依赖自检、重启并打开浏览器
├── config.example.ini       # 主机配置模板（复制为 config.ini 后填写）
├── README.md                # 本文档
├── targets/
│   └── example.ini          # 备用多主机配置模板
├── client/
│   ├── lan_proxy.py         # 本地低延迟直连代理 + Windows 后台双向剪贴板同步
│   ├── find_host.py         # 多网络自动寻址（固定 LAN / 有线直连 / 移动热点 / mDNS）
│   ├── _config.bat          # 配置解析公共脚本
│   └── setup-key.bat        # 新主机 SSH 免密公钥安装助手
├── server/
│   ├── screen_server.py     # v3 主服务端（视频/控制/剪贴板三通道 WS + 鉴权）
│   ├── media_encoder.py     # VA-API H.264 与 MIT-SHM TurboJPEG 编码器
│   ├── x11_input.py         # X11 显示检测、XFixes 光标抓取与 XTest 键鼠注入
│   ├── clipboard_sync.py    # XFixes 剪贴板监听、xclip 读写与 IME 瞬时粘贴恢复
│   ├── ws_proto.py          # 轻量零依赖 RFC 6455 WebSocket 协议实现
│   ├── web_ui.html          # 浏览器前端（WebCodecs 解码、剪贴板面板、输入法代理）
│   ├── start.sh / stop.sh / status.sh / install.sh
│   └── ssh-screen.service   # Linux systemd 自启模板
└── ops/
    ├── enable-gpu-display.sh # 无显示器 Intel N150 虚拟 HDMI EDID + GPU 硬件加速脚本
    └── tune-minipc-perf.sh   # Intel N150 满血性能与 Wi-Fi 防休眠调优脚本
```

---

## 二、快速上手

### 1. 配置目标主机
复制 `config.example.ini` 为 `config.ini`（已被 `.gitignore` 忽略，不会泄露私密信息），将 `***` 替换为你的实际主机信息：

| 字段 | 示例值 | 说明 |
|---|---|---|
| `HOST_LAN` | `***` | Linux 主机局域网 IP |
| `SSH_USER` | `***` | SSH 登录用户名 |
| `PORT` | `8000` | 服务与本地代理端口 |
| `SSH_KEY` | `C:\Users\***\.ssh\id_ed25519` | 私钥路径（留空则自动尝试 `ssh_screen_ed25519` 或默认密钥） |
| `REMOTE_DIR` | `~/ssh-screen` | Linux 上服务端部署路径 |
| `FPS` | `30` | 默认帧率 |

> 规则：等号两侧不留空格，保持纯 ASCII 编码。如需管理多台机器，复制 `targets\example.ini` 为 `targets\<主机名>.ini` 即可。

### 2. 首次部署服务端
如目标主机尚未配置 SSH 免密，先运行一次 `client\setup-key.bat`（或多主机 `client\setup-key.bat ***`），随后双击根目录的 **`deploy.bat`**：
1. 通过 `scp` 上传 `server/` 下全部 v3 文件并自动转换 `LF` 换行符；
2. 运行 `server/install.sh` 检查依赖（缺包时可交互确认 `apt install`）；
3. 自动调用 `connect.bat` 重启远端服务并打开浏览器。

### 3. 日常连接
直接双击根目录的 **`connect.bat`**（全程约 3~5 秒）：
- 启动前通过 `client/find_host.py` 自动探测目标主机当前可用地址（依次尝试 `config.ini` 中的 `HOST_LAN`、网线直连 `169.254.x.x`、Windows 移动热点局域网设备、`<SSH_USER>.local` mDNS 及可选 `HOST_VPN`），切换网络环境无需手动改 IP；
- 自动拉起远端 `screen_server.py` 与本地最小化 `lan-proxy` 窗口，并弹出浏览器桌面；
- 关掉最小化的 `lan-proxy` 窗口即断开本地转发。

支持命令行传参切换帧率或目标主机：
```bat
connect.bat              :: 默认主机 config.ini，默认 30 fps
connect.bat 60           :: 默认主机，以 60 fps 启动
connect.bat ***          :: 连接备用主机 targets\***.ini
connect.bat *** 30       :: 连接备用主机，以 30 fps 启动
```

---

## 三、核心功能

### 1. 画面引擎与顶栏控制
鼠标移到浏览器顶部中间即可呼出控制栏：
- **引擎**：`H.264 硬件`（Intel QuickSync VA-API，低带宽高流畅度） / `JPEG 锐利文字`（MIT-SHM + TurboJPEG 4:4:4 脏分片，文字零色度压缩）
- **帧率 / 画质**：`15 / 30 / 60 fps` 与 `流畅 / 均衡 / 原画`，均支持实时热切换不断流
- **快捷按钮**：`全屏`、`终端`（发送 `Ctrl+Alt+T`）、`剪贴板`（手动收发面板与图片预览）、`休眠:5分`（一键切换 `5分 / 15分 / 关` 自动节能休眠）
- **自动静默休眠**：无键鼠操作超过设定时长（默认 5 分钟）或浏览器标签页切到后台超过 3 秒后，服务端自动停止视频编码与推流（前端弹出休眠遮罩，移动鼠标/按键/点击即刻唤醒）。

### 2. 双向剪贴板共享
- **文本自动同步**：只要本地 `lan-proxy` 在运行，Windows 与 Linux 之间复制的文本会自动后台互通（哪怕浏览器未聚焦）。
- **直贴图片与文本**：在远端桌面中直接按 `Ctrl+V`（终端内用 `Ctrl+Shift+V`），可无权限弹窗直接粘贴本机剪贴板中的文本或截图（如 `Win+Shift+S`）。
- **手动面板**：点顶栏 **剪贴板** 按钮可查看/拉取 Linux 剪贴板文本及截图预览。

### 3. Windows 中文输入法直通（内外同步）
- 点击远端 Linux 任意输入框后，直接使用本机 Windows 输入法（微软拼音 / 搜狗 / 微信 / Rime 等）即可输入中文与中文标点，并在候选栏上方同步显示实时拼音串。
- 内外共用同一个 Windows 输入法状态，按平时习惯（如 `Shift` / `Win+Space`）切换中英文即内外同步。
- 中文上屏自动识别当前聚焦窗口类型（终端类用 `Ctrl+Shift+V`，普通 GUI 窗口用 `Ctrl+V`），并在输入停顿 `0.35s` 后自动静默恢复原有剪贴板内容。

---

## 四、Linux 端排查与一次性初始化

### 常用排查命令（在 Linux 主机执行）
```bash
cd ~/ssh-screen
bash status.sh            # 查看 /health、/stats（含 clipboard/hw_h264 状态）和进程占用
tail -n 30 ssh-screen.log # 查看服务端日志
bash stop.sh              # 停止服务
sh install.sh             # 环境依赖与 X11 会话自检
```

### 一次性硬件调优脚本（`ops/`）
适用于无显示器 Intel N150 迷你主机（仅在新机器初始化时按需手动上传以 `sudo` 执行）：
- `ops/enable-gpu-display.sh`：配置 1920×1080@60Hz 虚拟 HDMI EDID，启用 Intel i915 硬件加速 Xorg（替代纯 CPU dummy 驱动）。
- `ops/tune-minipc-perf.sh`：常驻解锁持续功耗墙（PL1=25W、PL2=25W）、CPU `performance` 模式（`min_perf_pct=100`）、GPU 600~1000MHz 并关闭 Wi-Fi 节能。

> **注意**：服务端依赖 **X11** 桌面会话（Wayland 无法抓取全屏画面）。
