# fnOS Music Enhancer

<p align="center">
  <strong>Three core upgrades for Feiniu fnOS Music: ① Online Music Library &amp; Discovery · ② Native Mini Player (macOS) · ③ AirPlay 2 Multi-Room Playback via OwnTone.</strong>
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
  <img src="docs/discover.jpg" width="92%" alt="fnOS Music online discovery library with charts and trending artists">
</p>

<p align="center">
  <img src="docs/mini-player.png" width="76%" alt="fnOS Music native macOS mini player (light mode)">
</p>

<p align="center">
  <img src="docs/lyrics.png" width="46%" alt="fnOS Music macOS mini player with synced lyrics">
  <img src="docs/airplay.png" width="46%" alt="AirPlay multi-room picker with HomePod Mini and JBL BAR 500">
</p>

<p align="center">
  <sub>Top discovery page and light mini player are real UI screenshots (public charts &amp; artists, no personal playlists or credentials). Dark lyrics/AirPlay cards are rendered from the real mini player UI with fictional metadata and mock device states. Unofficial community project, not affiliated with Feiniu / fnOS. Source preview — requires your own NAS setup.</sub>
</p>

---

## Core Highlights

### 1. Online Music Library &amp; Discovery
- **Online discovery &amp; streaming preview**: Browse charts, playlists, artists, new releases, and similar-track recommendations directly inside fnOS Music.
- **Cross-source version comparison &amp; library tools**: Inspect audio quality and duplicates, fill in missing covers and lyrics on demand.
- **Trustworthy imports &amp; safety**: Verify title, featured artists, lossless container format, and real indexed file path; Trash-first deletes, explicit confirmation for permanent replacement with rollback on failure, and serialized favorite toggling.

### 2. Native Mini Player (macOS)
- **Always-on-top Swift floating panel**: Menu bar controls and `⌘⇧M` instant toggle between main window and mini player.
- **Synced lyrics &amp; long queues**: Click any lyric line to seek (refreshes cleanly on same-line-count replacements), plus bidirectional pagination for 300+ track queues.
- **Safe volume routing &amp; resilience**: Unified CoreAudio + WebKit software volume routing with per-device memory (≤ 30% initial cap for new software-volume displays like DP monitors); built-in error/retry screen, exponential backoff, and WebKit crash recovery.

### 3. AirPlay 2 Multi-Room Playback (OwnTone)
- **Flexible speaker grouping**: Cast to HomePod / HomePod Mini / JBL BAR 500 and hand playback back to your Mac anytime.
- **Per-device control &amp; sync**: Independent speaker mute (preserving zero levels), proportional group volume scaling, and latency offset calibration.
- **Event-driven consistency**: Uses OwnTone WebSocket notifications to prevent missed background pauses and align progress after initial AirPlay connection.

---

## Stock vs Enhanced

| Scenario | Stock fnOS Music Web | fnOS Music Enhancer |
| --- | --- | --- |
| **Online discovery &amp; import** | Local indexed files only | Multi-source discovery/preview, similar tracks, version comparison, verified lossless import &amp; Trash-first safety |
| **Desktop mini player** | Browser tab only | Native Swift floating mini player (macOS), clickable synced lyrics &amp; 300+ queue pagination |
| **AirPlay 2 multi-room** | Local browser output only | OwnTone grouping, per-speaker mute, grouped volume scaling &amp; offset calibration |
| **External displays** | Inconsistent volume on DP/HDMI monitors | Unified hardware/software volume routing, per-device memory &amp; safe ≤ 30% initial cap |
| **Resilience** | Blank screen or silent empty states | Built-in error/retry page; NAS health banner for read-only/disk/DB/OwnTone failures |

## Architecture

```mermaid
flowchart LR
  Proxy["NAS Extension Proxy<br/>nas/proxy.py"] -->|"Online Adapters"| Online["Online Music Library<br/>Discover / Compare / Import"]
  Mac["macOS Mini Player<br/>Swift / CoreAudio"] -->|"HTTPS /music/"| Proxy
  Proxy -->|"Unix Socket"| Trim["fnOS Native<br/>trim.music"]
  Proxy -->|"HTTP :3689 + WS :3688"| OwnTone["OwnTone<br/>AirPlay 2"]
  OwnTone --> Speakers["HomePod / JBL / AirPlay"]
```

## Tested Setup

- **Server**: fnOS `trim.music 1.1.19`, Python 3.12, OwnTone (HTTP `3689` + WebSocket `3688`)
- **Mini player client**: Currently supports **macOS 14+** (built &amp; tested on macOS 15.7.7 arm64)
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

- [`nas/`](nas/) — Online music library adapters, extension proxy, web overlay, library index &amp; OwnTone client
- [`mac/`](mac/) — Native Swift macOS client, CoreAudio monitor, and floating mini player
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
