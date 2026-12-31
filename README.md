# PM3 一键工具

> 给 **Proxmark3 Easy（Iceman 固件）** 用的中文“一键式”图形界面：一键读卡 + 破解、按扇区查看卡数据（像手机版的 MCT 转储编辑器）、一键存 dump、一键写卡。

![说明图](docs/diagram.png)

## 功能

| 功能 | 底层命令 | 说明 |
| --- | --- | --- |
| **① 一键读卡 + 破解** | `hf mf autopwn` | 自动识别卡型，跑默认密钥 / nested / hardnested 等攻击，读出全部扇区并保存 dump；个别扇区无权限会提示“部分完成”，已读数据照样保存 |
| **卡信息** | `hf mf info` | 型号、UID、Magic capabilities（Gen1a / Gen2·CUID / …）、PRNG |
| **全频扫描** | `hf search` | 扫一遍常见标签类型 |
| **读 UID / 密码区自检** | `hf mf mad` | 检查 MAD 厂家信息 |
| **「卡数据」页** | — | 像手机 MIFARE Classic Tool 的转储编辑器：按扇区显示 16 个块，**紫**=UID/厂家信息、**黄**=值块、**绿**=密钥 A/B、**橙**=访问控制位；行首灰色是块号（十六进制） |
| **② 一键写卡** | `cload` → `cload --gdm` → `restore` | 自动依次尝试 gen1a 后门、GDM 后门、CUID/gen2 普通认证写；**逐块解析**输出里的 `( ok )` / `( fail )`，失败自动重试，并区分“成功 / 部分完成 / 失败” |
| 自定义命令 | 任意 pm3 命令 | 和 pm3 命令行一样的语法 |

## 截图

| 操作台 | 卡数据 |
| --- | --- |
| ![操作台](docs/screenshot-main.png) | ![卡数据](docs/screenshot-data.png) |

## 环境要求

- Windows 10 / 11（x64）
- Python 3（自带 tkinter 即可，**不需要 pip 安装任何库**）
- [Proxmark Studio](https://github.com/RfidResearchGroup/ProxmarkStudio/releases) v0.0.28 及以上（官方 GUI，内置 Iceman pm3 客户端）
- Proxmark3 Easy（512K）或其它 PM3 型号 + Iceman 固件 —— **固件版本需要和 Proxmark Studio 自带的客户端匹配**（不一致会报 `status -3`，此时用 Proxmark Studio 的“烧录固件”按钮刷同一版本的固件）
- 一张 MIFARE Classic 卡来读；写卡需要一张**魔术卡 / CUID 卡 / GDM 卡**

## 快速开始

1. 安装 [Proxmark Studio](https://github.com/RfidResearchGroup/ProxmarkStudio/releases)（Windows 安装版或便携版都行）。
2. 下载本仓库（`git clone` 或 右上角 *Code → Download ZIP*），解压到任意目录。
3. 双击 **`start.bat`**。
   - 首次启动如果没自动找到 `proxmark-studio.exe`，会弹出文件框让你选一次，选完会记到 `config.json`；
   - 工具会自动以调试模式启动 Proxmark Studio 并连接 COM 口（默认 `COM8`，可在界面右上角下拉框改）。
4. 之后可以最小化 Proxmark Studio 窗口，不影响本工具使用。

> 也可以在命令行运行：`python pm3_tool.pyw`（加 `--data` 参数则启动后直接打开“卡数据”页）。

## 使用步骤

### 1. 一键读卡 + 破解
把卡贴在 PM3 天线上（不要移动），点 **「① 一键读卡 + 破解」** → 确认 → 等待。
- 完成会弹窗给出 dump 文件路径
- 若显示「部分完成」：有少数扇区访问权限不允许读，属正常现象，已读到的数据照样保存，不影响大多数门禁/水卡使用

### 2. 看卡数据
在「操作台」的 Dump 列表里选中文件，**双击**或点「查看数据」（也可以切到「卡数据」页用下拉框选）：
```
扇区 0
00  2BECD74353080400D200000100000000   ← 紫色：UID + 厂家信息
01  00000000000000000000000000000000
02  00000000000000000000000000000000
03  FFFFFFFFFFFF FF078069 FFFFFFFFFFFF ← 绿：密钥A | 橙：访问控制 | 绿：密钥B
```

### 3. 一键写卡
先在列表里选中一个 dump，把目标卡贴到天线上，点 **「② 一键写卡 →」**：
- 默认模式：自动依次尝试 `hf mf cload`（gen1a）→ `hf mf cload --gdm`（GDM）→ `hf mf restore`（CUID/gen2），哪种成功都会告诉您
- 勾选「回写模式(restore)」：直接用 restore 回写（原卡或同 UID 卡）
- 有块没写进去会自动重试 3 次；仍失败会列出没写进去的块号（多半是卡没放稳，重新贴稳再点一次即可）

### 4. 自定义命令
底部输入框支持任意 pm3 命令，例如 `hf mf fchk * d`、`hf mf dump`、`hf 14a info`、`lf search`、`hw status`。

## 工作原理

本工具**不直接操作串口**，也不需要在 Windows 上编译 pm3 客户端：

```
PM3 一键工具 (Python/Tkinter)  ──WebView2 CDP 调试端口──▶  Proxmark Studio (内置 Iceman 客户端)
                                                             └─USB 串口 COMx─▶  Proxmark3 Easy ─RF─▶ 卡
```

- 启动 Proxmark Studio 时带上 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9223`，打开 WebView2 的调试端口
- 通过调试协议（CDP）直接调用 Proxmark Studio 暴露的 `plugin:proxmark3|connect / execute_stream / status` 等接口
- 再用它的事件通道 `proxmark3://output` 拿到流式输出，实时显示在日志框里

这样做的好处是：Proxmark Studio 已经内置了完整且与当前固件匹配的 Iceman 客户端；本工具只做一层“一键化”的壳。

## Dump 文件位置

```
%APPDATA%\com.rfidresearchgroup.proxmarkstudio\
├── hf-mf-<UID>-dump.bin    ← 卡数据（1024 字节 = 64 块）
├── hf-mf-<UID>-dump.json   ← 同样的数据 + 扇区/密钥说明（「卡数据」页优先读它）
└── hf-mf-<UID>-key.bin     ← 16 个扇区的 key A/B（192 字节）
```

同名文件重复读卡时会自动加 `-001`、`-002` 后缀。界面上的「打开文件夹」按钮可以直接打开该目录。

## 常见问题

| 现象 | 原因 / 解决 |
| --- | --- |
| 连接报 `cannot communicate with the Proxmark3 on 'COMx' (status -3)` | 固件与客户端不匹配（CAPABILITIES_VERSION 不一致）。用 Proxmark Studio 的“烧录固件”按钮刷成同版本 |
| 读卡后出现 `[命令返回错误] command failed with status -22` | `PM3_EPARTIAL`，部分成功。看日志里的 `Dump file is PARTIAL complete`，数据已保存 |
| 写卡报 `wupC1 error` / `Can't set magic card block: 0` | 目标卡不是 gen1a 魔术卡。工具会自动继续尝试 GDM 与 CUID(restore)；如果全失败，先用「卡信息」看 `Magic capabilities` |
| 写卡时偶发 `Can't select card` | 卡没放稳。重新贴稳再点一次写卡（整卡重写，安全） |
| 怎么知道卡是什么类型 | 点「卡信息」→ 看日志里的 `Magic capabilities... Gen 2 / CUID` 等 |
| 找不到 Proxmark Studio | 把 `proxmark-studio.exe` 放到本工具同目录，或手动编辑 `config.json` 的 `exe` 字段 |

## 免责声明

本工具仅供学习与**对自己拥有或获授权的卡片**（如自己家的门禁卡备份）使用。请勿用于未经授权复制他人卡片。

## 协议

[MITNC-1.1](LICENSE)（MIT + No Capture License）
