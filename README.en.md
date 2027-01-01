# fnOS Music Enhancer

<p align="center">
  <strong>A native macOS mini player &amp; OwnTone AirPlay 2 multi-room extension for Feiniu fnOS Music. Click synced lyrics to seek, cast lossless tracks to HomePod and JBL speakers, and switch back to local playback anytime.</strong>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14%2B-111827?logo=apple&logoColor=white" alt="macOS 14+">
  <img src="https://img.shields.io/badge/Swift-Native%20App-F05138?logo=swift&logoColor=white" alt="Swift">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/AirPlay%202-OwnTone-FA4A5C" alt="AirPlay 2 via OwnTone">
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/actions/workflows/ci.yml"><img src="https://github.com/clover980805-creator/fnos-music-enhancer/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/releases"><img src="https://img.shields.io/github/v/release/clover980805-creator/fnos-music-enhancer?include_prereleases&label=Release" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/clover980805-creator/fnos-music-enhancer" alt="MIT License"></a>
  <a href="https://github.com/clover980805-creator/fnos-music-enhancer/stargazers"><img src="https://img.shields.io/github/stars/clover980805-creator/fnos-music-enhancer?style=social" alt="GitHub Stars"></a>
</p>

<p align="center">
  <img src="docs/lyrics.png" width="48%" alt="fnOS Music macOS mini player with synced lyrics">
  <img src="docs/airplay.png" width="48%" alt="AirPlay multi-room picker with HomePod Mini and JBL BAR 500">
</p>

<p align="center">
  <sub>Previews are rendered from the real mini player UI using fictional track metadata and mock device states. Unofficial community project, not affiliated with Feiniu / fnOS. Source preview — requires your own NAS setup.</sub>
</p>

---

## Why fnOS Music Enhancer?

| Scenario | Stock fnOS Music Web | fnOS Music Enhancer |
| --- | --- | --- |
| **Desktop control** | Browser tab only | Native Swift floating mini player, menu bar controls, `⌘⇧M` instant toggle |
| **AirPlay 2 multi-room** | Local browser output only | OwnTone integration for HomePod / HomePod Mini / JBL, per-speaker mute, grouped volume scaling &amp; sync offset calibration |
| **External displays** | Inconsistent volume on DP/HDMI monitors | Unified CoreAudio + WebKit software volume routing, per-device memory, safe ≤ 30% initial cap for new software-volume outputs |
| **Lyrics &amp; long queues** | Web UI only | Clickable synced lyrics in mini player, 300+ track queue pagination, instant refresh on lyric replacement |
| **Library safety** | No version comparison | Quality/duplicate inspection, cover &amp; lyric completion, Trash-first deletes, explicit permanent replacement confirmation &amp; rollback |
| **Resilience** | Blank screen or silent empty states | Built-in error/retry page, exponential backoff &amp; WebKit crash recovery; NAS health banner for read-only/disk/DB/OwnTone failures |

## Architecture

```mermaid
flowchart LR
  Mac["macOS Swift Client<br/>Mini Player / Menu Bar / CoreAudio"] -->|"HTTPS /music/"| Proxy["fnOS Extension Proxy<br/>nas/proxy.py"]
  Proxy -->|"Unix Socket"| Trim["fnOS Native<br/>trim.music"]
  Proxy -->|"HTTP :3689 + WS :3688"| OwnTone["OwnTone<br/>AirPlay 2 Engine"]
  OwnTone --> HP["HomePod / Mini"]
  OwnTone --> JBL["JBL BAR 500 / AirPlay"]
  Mac -->|"Local / Software Gain"| Local["Mac Speakers / DP Monitor"]
```

## Tested Setup

- **Server**: fnOS `trim.music 1.1.19`, Python 3.12, OwnTone (HTTP `3689` + WebSocket `3688`)
- **Client**: macOS 14+ (built &amp; tested on macOS 15.7.7 arm64)
- **Devices**: `HomePod Mini`, `JBL BAR 500` (play, pause, progress sync, handoff back to Mac, favorite/unfavorite verified on both main window and mini player), DisplayPort monitor without CoreAudio hardware volume
- **Caveats**: State/progress verified via client &amp; OwnTone APIs (acoustic latency not measured). Public repo passed macOS build, Playwright regressions, and isolated NAS tests; clean-install end-to-end on a brand-new NAS is not yet verified.

## Quick Start (macOS)

Requires **macOS 14+**, Xcode Command Line Tools, and Python 3. Pass your own trusted HTTPS URL ending with `/music/`. Full features require the NAS extension below.

```bash
git clone https://github.com/clover980805-creator/fnos-music-enhancer.git
cd fnos-music-enhancer
./mac/build.sh https://nas.example.org:8888/music/
open "build/FnOS Music Enhancer.app"
```

The build script compiles for your host architecture and applies an ad-hoc signature. The server URL is embedded in the generated app — do not redistribute binaries built with your private address.

| Shortcut | Action |
| --- | --- |
| `⌘ ⇧ M` | Toggle between main window and mini player |
| `⌘ ⇧ T` | Toggle mini player always-on-top |
| `⌘ R` | Reload main page |
| `←` / `→` | Seek ±5s when mini progress bar is focused (`Shift` for ±1s) |

## NAS Extension

Read **[docs/NAS.md](docs/NAS.md)** (Chinese) for deployment, permissions, and rollback before installing. The proxy takes over the `trim.music` Unix socket; test in a recoverable environment with your own auth config.

This repository contains **no** credentials, API keys, personal domains/playlists, vendor binaries, stock assets, or minified-code theme patches.

- [`mac/`](mac/) — Swift wrapper, CoreAudio monitor, and floating mini player
- [`nas/`](nas/) — Extension proxy, web overlay, library index, online adapters &amp; OwnTone client
- [`tests/`](tests/) — Browser regression (`regress.cjs`), isolated NAS tests (`verify.py`) &amp; preview generator (`preview.cjs`)

> Online features send search queries and track metadata to selected services. Respect local laws, service terms, and copyright; back up your library before running bulk organization tools.

## Local Tests

```bash
npm install --no-save --no-package-lock playwright
npx playwright install chromium
node tests/regress.cjs
node tests/preview.cjs
```

Set `CHROME_PATH` to reuse an existing Chrome binary.

## Feedback &amp; Community

- Found a bug? Open a [Bug Report](../../issues/new?template=bug_report.yml)
- Tested another AirPlay speaker? Share it via [Device Compatibility](../../issues/new?template=device_compatibility.yml)
- Setup questions &amp; tips: join [Discussions](../../discussions) (redact domains, device IDs, paths, and credentials before posting)

If this project improves your self-hosted fnOS listening experience, consider leaving a **Star ⭐️**!

## License

[MIT License](LICENSE) · Original code only. Third-party software and media retain their respective rights.
