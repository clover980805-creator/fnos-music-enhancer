# fnOS Music Enhancer · 飞牛音乐增强版

<p align="center">
  <strong>给飞牛 NAS 音乐补齐三大核心体验：① 联网音乐库（在线发现、版本对比与无损入库） · ② 迷你播放器（目前适配 macOS） · ③ AirPlay 2 多房间投放（HomePod / JBL）。</strong>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14%2B-111827?logo=apple&logoColor=white" alt="macOS 14+">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/Swift-Mini%20Player-F05138?logo=swift&logoColor=white" alt="Swift">
  <img src="https://img.shields.io/badge/AirPlay%202-OwnTone-FA4A5C" alt="AirPlay 2 via OwnTone">
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/actions/workflows/ci.yml"><img src="https://github.com/clover980805-creator/fnos-music-enhancer/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/releases"><img src="https://img.shields.io/github/v/release/clover980805-creator/fnos-music-enhancer?include_prereleases&label=Release" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/clover980805-creator/fnos-music-enhancer" alt="MIT License"></a>
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/stargazers"><img src="https://img.shields.io/github/stars/clover980805-creator/fnos-music-enhancer?style=social" alt="GitHub Stars"></a>
</p>

<p align="center">
  <img src="docs/discover.jpg" width="92%" alt="飞牛音乐联网音乐库：排行榜与热门歌手">
</p>

<p align="center">
  <img src="docs/mini-player.png" width="76%" alt="飞牛音乐 macOS 浅色模式迷你播放器实拍">
</p>

<p align="center">
  <img src="docs/lyrics.png" width="46%" alt="飞牛音乐 macOS 迷你播放器与同步歌词">
  <img src="docs/airplay.png" width="46%" alt="HomePod Mini 与 JBL BAR 500 隔空播放设备选择">
</p>

<p align="center">
  <sub>上方发现页与浅色迷你播放器为实机界面截图（公开榜单与歌手列表，不含个人歌单或凭证）；下方暗色歌词/投屏面板由实际迷你播放器页面渲染（虚构曲目与示例设备状态）。独立开源项目，与飞牛官方无隶属关系。当前为源码预览版，需要自行配置 NAS。</sub>
</p>

---

## 三大核心亮点

### 1. 联网音乐库（在线发现 + 版本对比 + 无损入库）
- **在线发现与搜索试听**：接入多源榜单、歌单、歌手与新歌频道，支持相似歌曲推荐与在线试听。
- **跨源版本比对与曲库整理**：识别本地音质与重复版本，按需补全缺失封面与歌词。
- **可信入库与安全保护**：下载前校验曲名、参与歌手与无损格式，写入后按真实路径确认索引；普通删除强制进飞牛回收站，永久替换独立确认，失败自动回滚；收藏支持串行去重防止竞态。

### 2. 迷你播放器（目前适配 macOS）
- **原生 Swift 常驻悬浮窗**：独立置顶控制、菜单栏快捷操作、`⌘⇧M` 主窗/迷你窗秒切。
- **同步歌词与长队列**：点击歌词瞬时跳转（等行数换词即时刷新），支持 300+ 长队列前后分页。
- **统一护耳音量与断线韧性**：CoreAudio 硬件音量与 WebKit 软件音量统一路由，按设备 UID 记忆音量（DisplayPort 等无硬件音量外设首次限幅 ≤ 30%）；内置连接失败诊断页、自动退避重连与 WebKit 进程恢复。

### 3. AirPlay 2 多房间投放（OwnTone）
- **多房间自由组合**：将飞牛音乐同步投到 HomePod / HomePod Mini / JBL BAR 500 等接收器，随时切回本机播放。
- **精细音量与同步控制**：单设备独立静音（保留零值状态）、分组等比音量缩放、设备延迟偏移校准。
- **后台与状态一致性**：通过 OwnTone WebSocket 接收状态变更，修复隐藏主窗漏暂停与首次连接进度偏差。

---

## 原版 vs 增强版

| 场景 | 原版飞牛音乐网页 | fnOS Music Enhancer |
| --- | --- | --- |
| **联网找歌与入库** | 仅播放本地已入库文件 | 多源发现/搜索试听、相似推荐、跨版本比对、无损校验入库与回收站安全保护 |
| **桌面迷你控制** | 只有浏览器标签页 | 原生 Swift 置顶迷你播放器（目前适配 macOS）、同步歌词跳转与 300+ 长队列分页 |
| **多房间 AirPlay 2** | 仅本机网页输出 | OwnTone 多房间投放、单设备静音、分组音量缩放、延迟偏移校准 |
| **外接显示器音量** | DP/HDMI 显示器无系统音量体验割裂 | 统一硬件/软件音量路由，按设备记忆，陌生无硬件音量设备首次 ≤ 30% |
| **异常与断线韧性** | 白屏或静默显示空数据 | Mac 连接失败诊断重试页；NAS 健康检查提示只读/空间/DB/OwnTone 异常 |

## 架构一览

```mermaid
flowchart LR
  Proxy["NAS 扩展代理<br/>nas/proxy.py"] -->|"在线源适配"| Online["联网音乐库<br/>发现 / 比对 / 入库"]
  Mac["macOS 迷你播放器<br/>Swift / CoreAudio"] -->|"HTTPS /music/"| Proxy
  Proxy -->|"Unix Socket"| Trim["飞牛原生<br/>trim.music"]
  Proxy -->|"HTTP :3689 + WS :3688"| OwnTone["OwnTone<br/>AirPlay 2"]
  OwnTone --> Speakers["HomePod / JBL 等接收器"]
```

## 已验证环境与兼容性

- **服务端**：fnOS `trim.music 1.1.19`、Python 3.12、OwnTone（HTTP `3689` + WebSocket `3688`）
- **迷你播放器客户端**：目前适配 **macOS 14+**（已在 macOS 15.7.7 arm64 实测构建与运行）
- **实测音频设备**：`HomePod Mini`、`JBL BAR 500`（主窗与迷你窗双端均验证播放、暂停、进度对齐、切回本机与收藏/取消收藏）、无硬件音量的 DisplayPort 外接显示器
- **说明**：上述验证依据为客户端及 OwnTone 实际状态与进度，未测量声学延迟；公开版已完成 Mac 编译、浏览器回归和隔离 NAS 测试，尚未在全新 NAS 上完成端到端安装验证。

## 快速开始（macOS）

需要 **macOS 14+**、Xcode Command Line Tools 与 Python 3。请使用你自己的可信 HTTPS 地址，保留末尾 `/music/`。完整功能依赖下方 NAS 扩展。

```bash
git clone https://github.com/clover980805-creator/fnos-music-enhancer.git
cd fnos-music-enhancer
./mac/build.sh https://nas.example.org:8888/music/
open "build/FnOS Music Enhancer.app"
```

构建脚本按本机架构编译并做 ad-hoc 签名；服务器地址会写入生成的应用，换地址需重新构建。首次启动请在飞牛原生页面登录。**请勿分发带有私人地址的构建产物。**

| 快捷键 | 功能 |
| --- | --- |
| `⌘ ⇧ M` | 在主窗口和迷你窗口之间切换 |
| `⌘ ⇧ T` | 切换迷你窗口置顶 |
| `⌘ R` | 刷新主页面 |
| `←` / `→` | 聚焦迷你进度条后跳转 5 秒，按住 `Shift` 改为 1 秒 |

## NAS 端部署

先读 **[部署、权限和回退文档](docs/NAS.md)**。扩展会接管飞牛音乐 Unix 套接字，请在可恢复的测试环境使用自己的授权配置部署。

仓库**不含**任何登录信息、服务密钥、个人域名/歌单、飞牛安装包、原厂静态资源或依赖特定压缩代码的主题补丁。

- [`nas/`](nas/)：联网音乐库适配、扩展代理、页面增强、曲库索引与 OwnTone 控制
- [`mac/`](mac/)：macOS 原生 Swift 客户端、CoreAudio 监听与迷你播放器界面
- [`tests/`](tests/)：浏览器回归（`regress.cjs`）、NAS 隔离测试（`verify.py`）与预览图生成器（`preview.cjs`）

> 在线功能会向所选来源服务发送搜索词及曲目信息。请遵守当地法律、来源服务条款和版权授权，仅处理有权使用的内容；首次使用整理功能请先备份曲库。

## 本地测试

```bash
npm install --no-save --no-package-lock playwright
npx playwright install chromium
node tests/regress.cjs
node tests/preview.cjs
```

已有 Chrome 时可通过 `CHROME_PATH` 指定可执行文件。NAS 隔离测试见 [docs/NAS.md](docs/NAS.md)。

## 反馈与贡献

飞牛更新可能改变网页结构或播放器状态接口。遇到问题或想报备新的 AirPlay 兼容设备，欢迎：

- 提交 [Bug 报告](../../issues/new?template=bug_report.yml) 或 [设备兼容性反馈](../../issues/new?template=device_compatibility.yml)
- 前往 [Discussions](../../discussions) 交流配置经验（提问前请隐去域名、设备标识、曲库路径和登录信息）

如果这个项目帮到了你的飞牛 NAS 听歌体验，欢迎点一颗 **Star ⭐️** 支持，也可以分享给同样在用 fnOS 的朋友。

## 许可证

[MIT License](LICENSE) · 仅适用于本仓库原创代码，第三方软件与内容保留各自权利。
