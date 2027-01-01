# fnOS Music Enhancer · 飞牛音乐增强版

在 Mac 上用迷你播放器控制飞牛 NAS 曲库，点歌词跳转，把音乐投到 HomePod 或 JBL，随时切回本机。

**Unofficial fnOS Music extensions for macOS and NAS.** A native Swift mini player, synced lyrics, per-device volume and AirPlay multi-room playback through OwnTone.

<p align="center">
  <img src="docs/lyrics.png" width="47%" alt="飞牛音乐 macOS 迷你播放器与同步歌词">
  <img src="docs/airplay.png" width="47%" alt="HomePod Mini 与 JBL BAR 500 隔空播放设备选择">
</p>

预览由实际迷你播放器页面渲染，使用虚构曲目和示例设备状态。项目独立开发，与飞牛官方无隶属关系。当前为源码预览版，需要自行配置 NAS。

## 能做什么

| 使用场景 | 对应功能 |
| --- | --- |
| 全屏办公时听歌 | 迷你窗口置顶、菜单栏控制、收藏、队列翻页、歌词定位 |
| 在房间之间切换 | OwnTone 切换或组合 AirPlay 输出、单设备静音、分组音量、同步偏移 |
| 接显示器或 USB 音箱 | 通过 CoreAudio 调节可控设备，记忆其他设备的软件音量 |
| 整理本地曲库 | 查看音质和重复版本、检查缺失封面与歌词、按需补全 |
| NAS 临时离线 | 连接失败页、重试、存储状态提示 |

## 在 Mac 上编译

需要 macOS 14 或更新版本、Xcode Command Line Tools 和 Python 3。请使用自己的可信 HTTPS 地址，保留末尾的 `/music/`。完整功能依赖下方的 NAS 扩展。

```bash
git clone https://github.com/clover980805-creator/fnos-music-enhancer.git
cd fnos-music-enhancer
./mac/build.sh https://nas.example.org:8888/music/
open "build/FnOS Music Enhancer.app"
```

构建脚本按本机架构编译并做 ad-hoc 签名。服务器地址会写入生成的应用，换服务器需重新构建。首次启动在飞牛原生页面登录。请勿分发带有私人地址的构建产物。

| 快捷键 | 功能 |
| --- | --- |
| ⌘ ⇧ M | 在主窗口和迷你窗口之间切换 |
| ⌘ ⇧ T | 切换迷你窗口置顶 |
| ⌘ R | 刷新主页面 |
| ← / → | 聚焦迷你进度条后跳转 5 秒，按住 Shift 改为 1 秒 |

## NAS 端

先读 [部署、权限和回退](docs/NAS.md)。扩展会接管飞牛音乐 Unix 套接字，需要具备可恢复的测试环境、自己的授权配置及现有飞牛音乐安装。仓库不含登录信息、服务密钥、飞牛安装包、原厂静态资源或依赖特定压缩代码的主题补丁。

- [mac/](mac/) 包含 Swift 客户端、CoreAudio 监听与迷你播放器。
- [nas/](nas/) 包含扩展代理、页面增强、曲库索引、在线来源适配与 OwnTone 控制。
- [tests/](tests/) 包含浏览器回归、NAS 集成测试和界面预览生成器。

在线功能会向所选服务发送搜索词及曲目信息。请遵守当地法律、来源服务条款和版权授权，只处理有权使用的内容。首次使用整理功能请先备份曲库。

## 验证与反馈

实际部署环境用 HomePod Mini 和 JBL BAR 500 分别测试了主窗口与迷你窗口的播放、暂停和切回本机，也测试了本地曲目的收藏与取消。验证依据为客户端和 OwnTone 的设备状态、播放进度，未测量声学延迟。公开版完成了 Mac 编译、页面回归和隔离 NAS 测试，尚未在全新 NAS 上完成端到端安装验证。

```bash
npm install --no-save --no-package-lock playwright
npx playwright install chromium
node tests/regress.cjs
node tests/preview.cjs
```

若已有 Chrome，可通过 `CHROME_PATH` 指定可执行文件。NAS 测试见部署文档。

飞牛更新可能改变页面结构和播放器状态接口。提交 Issue 时请提供飞牛音乐版本、macOS 版本、接收器型号、操作顺序和预期结果。请先隐去域名、设备标识、曲库路径和登录信息。

[MIT License](LICENSE) · 适用于本仓库原创代码。第三方软件与内容保留各自权利。
