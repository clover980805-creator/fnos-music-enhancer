(() => {
  if (window.__fnosMusicExtLoaded) return;
  window.__fnosMusicExtLoaded = true;

  // Keep valid login cookie persistent across Safari Web App / browser restarts (matches server 30d token TTL).
  try {
    const desc = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
    if (desc && typeof desc.get === "function" && typeof desc.set === "function") {
      Object.defineProperty(document, "cookie", {
        configurable: true,
        get() { return desc.get.call(document); },
        set(val) {
          let s = String(val ?? "");
          if (/^\s*music-token=[^;\s]+/i.test(s) && !/;\s*(max-age|expires)=/i.test(s)) {
            s += "; Max-Age=2592000";
          }
          return desc.set.call(document, s);
        },
      });
      const existing = String(desc.get.call(document) || "").split("; ").find((p) => p.startsWith("music-token="));
      if (existing && existing.length > "music-token=".length) {
        desc.set.call(document, `${existing}; Path=/; Max-Age=2592000; SameSite=Strict`);
      }
    }
  } catch {}

  // Fallback outerWidth/outerHeight polyfill when embedded WebKit reports 0 so NowPlaying minimize never stalls
  try {
    if (!window.__fnosOuterPolyfilled && (window.outerHeight === 0 || window.outerWidth === 0)) {
      window.__fnosOuterPolyfilled = true;
      const origOwDesc = Object.getOwnPropertyDescriptor(window, "outerWidth");
      const origOhDesc = Object.getOwnPropertyDescriptor(window, "outerHeight");
      Object.defineProperty(window, "outerWidth", {
        configurable: true,
        get() {
          if (window.__fnosOuterWidth > 0) return window.__fnosOuterWidth;
          const native = origOwDesc?.get ? origOwDesc.get.call(window) : 0;
          return native > 0 ? native : window.innerWidth;
        },
      });
      Object.defineProperty(window, "outerHeight", {
        configurable: true,
        get() {
          if (window.__fnosOuterHeight > 0) return window.__fnosOuterHeight;
          const native = origOhDesc?.get ? origOhDesc.get.call(window) : 0;
          return native > 0 ? native : (window.innerHeight + (document.fullscreenElement ? 0 : 28));
        },
      });
    }
  } catch {}

  const NATIVE_MAC_NAME = "本机 Mac";

  const CACHE_LIST_MAX = 24;
  const CACHE_LABEL_MAX = 400;
  const CACHE_VGUID_MAX = 2000;
  const CHANNELS_HOME_TTL_MS = 15 * 60 * 1000;

  function lruMapGet(map, key) {
    if (!map.has(key)) return undefined;
    const val = map.get(key);
    map.delete(key);
    map.set(key, val);
    return val;
  }

  function lruMapSet(map, key, val, maxSize) {
    if (map.has(key)) map.delete(key);
    map.set(key, val);
    while (map.size > maxSize) {
      const oldest = map.keys().next().value;
      if (oldest === undefined) break;
      map.delete(oldest);
    }
  }

  function boundedSetAdd(set, val, maxSize) {
    if (set.has(val)) set.delete(val);
    set.add(val);
    while (set.size > maxSize) {
      const oldest = set.values().next().value;
      if (oldest === undefined) break;
      set.delete(oldest);
    }
  }

  let qualityMap = {};
  let downloadedVguids = new Set();
  let downloadedTrackFingerprints = new Set();
  function trackFingerprint(title, artist) {
    const norm = (s) => String(s || "").normalize("NFKC").toLowerCase().replace(/[\s\u3000/_\-·,，、&+()（）\[\]【】'"]+/g, "");
    const t = norm(title);
    const a = norm(String(artist || "").split(/[/,&、;+]|\s+feat\.?\s+/i).map(norm).sort().join("|"));
    return t ? `${t}|${a}` : "";
  }
  function markTrackInLibrary(vguid, title = "", artist = "") {
    if (vguid) boundedSetAdd(downloadedVguids, vguid, CACHE_VGUID_MAX);
    const fp = trackFingerprint(title, artist);
    if (fp) boundedSetAdd(downloadedTrackFingerprints, fp, CACHE_VGUID_MAX);
  }
  function isTrackMarkedInLibrary(vguid, title = "", artist = "") {
    if (vguid && downloadedVguids.has(vguid)) return true;
    const fp = trackFingerprint(title, artist);
    return Boolean(fp && downloadedTrackFingerprints.has(fp));
  }
  let downloadingVguids = new Set();
  let playlistTracksCache = new Map();
  let artistTracksCache = new Map();
  const selectedVersionLabels = new Map();
  let batchDownloadingPlaylist = "";
  let currentGuid = null;
  let currentAudioEl = null;
  let lastPlayInvokeAt = 0;
  let localPausedDriftCount = 0;
  let localStallCheck = { guid: "", time: -1, count: 0, recovered: false, notified: false };
  let localPauseSyncTimer = null;
  let relayEnabled = false;
  let localDeviceChecked = true;
  let lastRelayedGuid = null;
  let routingAirPlay = false;
  let relayRequest = 0;
  let relayFailed = false;
  let isCalibratingSeek = false;
  let lastAirPlaySeekAt = 0;
  let pendingPausedSeek = null;
  let lastEndedGuid = null;
  let lastEndedAt = 0;
  let lastAutoRecoverKey = "";
  let lastAutoRecoverAt = 0;
  let lastOwnTonePlayProgress = null;
  let relayInFlightCount = 0;
  let inFlightRelay = null;
  let currentTrackChangedAt = 0;
  let lastHandledOtEndKey = "";
  let lastHandledOtEndAt = 0;
  let otEndWaitingKey = "";
  let otEndWaitingSince = 0;
  const autoRecoverAttempts = new Map();
  let boundTrimStore = null;
  let prevStoreSnapshot = null;
  let desiredPausedAt = 0;
  let lastPauseSentAt = 0;
  const prewarmedGuids = new Set();

  function prewarmVirtualGuid(guid, delayMs = 0) {
    const target = String(guid || "").trim();
    if (!target.startsWith("fnos-ch-") || prewarmedGuids.has(target)) return;
    boundedSetAdd(prewarmedGuids, target, 80);
    const send = () => {
      api("/music/api/ext/online/prewarm", {
        method: "POST",
        body: JSON.stringify({ guid: target }),
      }).catch(() => {});
    };
    if (delayMs > 0) setTimeout(send, delayMs);
    else send();
  }

  function maybePrewarmNextVirtualTrack() {
    try {
      const st = getTrimPlayerStore()?.getState?.();
      const queue = st?.queue;
      const idx = Number(st?.currentIndex);
      if (!Array.isArray(queue) || !Number.isFinite(idx) || idx < 0 || queue.length === 0) return;
      const nextTrack = idx + 1 < queue.length
        ? queue[idx + 1]
        : (st?.repeatMode === "all" && queue.length > 1 ? queue[0] : null);
      if (nextTrack?.id) prewarmVirtualGuid(nextTrack.id, 1200);
    } catch {}
  }
  let upgradeJob = null;
  let upgradePoll = null;
  let upgradeStarting = false;
  let lastFinishedUpgrade = null;
  let searchRequest = 0;
  let airplayState = { outputs: [], player: {}, queue: {} };
  const pendingAirPlayVolumes = new Map();
  let airplayVolumeRevision = 0;
  let airplayOpen = false;
  let airplayDragging = false;
  let pageOpen = false;
  let pageTab = "discover"; // discover | versions | audit
  let organizerTab = "versions";
  let dirCache = [];
  let auditCache = null;
  let channelsHomeCache = null;
  let channelsHomeFetchedAt = 0;
  let channelDetail = null;
  let activeChannelRefreshFn = null; // { source, id, name, description, cover_url, tracks: [...] }
  let discoverReturnToNative = false;
  let channelDetailLoading = false;
  let channelDetailReqId = 0;
  let activeNewSongArea = "0";
  let activeArtistRegion = "1";
  let activePlaylistCat = "推荐";
  let replaceTarget = null;
  let compareState = null;
  let pendingArtistName = null;
  let lastSearchQuery = "";
  let lastSearchResults = [];
  const onlinePreviewPrefix = "fnos-preview-";
  let mountScheduled = false;

  const LS_DL_DIR = "fnos_music_dl_dir";
  const LS_DL_SUB = "fnos_music_dl_subdir";
  const LS_LOCAL_VOL = "fnos_music_local_vol";
  const VOLUME_TRIGGER = '.music-player-volume-button, button[aria-controls="now-playing-volume-panel"], button[data-fnos-volume-trigger]';
  let selectedDownloadDir = localStorage.getItem(LS_DL_DIR) || "";
  let selectedDownloadSubdir = localStorage.getItem(LS_DL_SUB) || "";
  let savedLocalVolPct = (() => {
    try {
      const raw = localStorage.getItem(LS_LOCAL_VOL);
      if (raw === null || raw === "") return null;
      const n = Number(raw);
      return Number.isFinite(n) ? Math.max(0, Math.min(100, Math.round(n))) : null;
    } catch {
      return null;
    }
  })();
  let airplayAnchorBtn = null;

  let airplaySyncOpen = false;
  let upgradeScanCache = null;

  // Monochrome thin-line SVG icons matching fnOS trim.music & Apple SF Symbols aesthetic
  const SVG_COMPASS = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>`;
  const SVG_ORGANIZE = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="4" y1="7" x2="20" y2="7"/><line x1="4" y1="17" x2="20" y2="17"/><circle cx="9" cy="7" r="2.2" fill="var(--semi-color-sidebar-bg,#171620)"/><circle cx="15" cy="17" r="2.2" fill="var(--semi-color-sidebar-bg,#171620)"/></svg>`;
  const SVG_CHEVRON = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
  const SVG_AIRPLAY = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M5.2 15.8A8 8 0 1 1 18.8 15.8" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><path d="M8.1 13.7A4.8 4.8 0 1 1 15.9 13.7" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><path d="M10.9 11.4a1.4 1.4 0 1 1 2.2 0" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><path d="M12 14.2l4.4 5.8H7.6l4.4-5.8z" fill="currentColor"/></svg>`;
  const SVG_HOMEPOD = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 6.8C5.1 8.4 4.5 10.6 4.5 13c0 4.2 3.1 7.2 7.5 7.2s7.5-3 7.5-7.2c0-2.4-.6-4.6-2-6.2C16.2 5.4 14.2 4.8 12 4.8s-4.2.6-5.5 2z"/><ellipse cx="12" cy="6.6" rx="4.2" ry="1.3"/><path d="M9.5 19.6h5"/></svg>`;
  const SVG_SPEAKER = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="3"/><circle cx="12" cy="14" r="3.5"/><line x1="12" y1="6.5" x2="12.01" y2="6.5"/></svg>`;
  const SVG_VOL_MIN = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>`;
  const SVG_LAPTOP = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="2"/><line x1="2" y1="20" x2="22" y2="20"/></svg>`;
  const SVG_TABLET = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="2" width="16" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`;
  const SVG_PHONE = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="2" width="12" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`;
  const SVG_HEADPHONES = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3zM3 19a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2v-3a2 2 0 0 0-2-2H3z"/></svg>`;
  const SVG_DISPLAY = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>`;
  const SVG_USB = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="10" cy="7" r="1"/><circle cx="4" cy="20" r="1"/><path d="M4.7 19.3 19 5"/><path d="m21 3-3 1 2 2Z"/><path d="M9.26 7.68 5 12l2 5"/><path d="m10 14 5 2 3.5-3.5"/></svg>`;
  const SVG_PLAY = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="6 4 20 12 6 20 6 4"/></svg>`;
  const SVG_PAUSE = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="8" y1="5" x2="8" y2="19"/><line x1="16" y1="5" x2="16" y2="19"/></svg>`;
  const SVG_PREV = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="19 20 9 12 19 4 19 20"/><line x1="5" y1="19" x2="5" y2="5"/></svg>`;
  const SVG_NEXT = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 4 15 12 5 20 5 4"/><line x1="19" y1="5" x2="19" y2="19"/></svg>`;
  const SVG_DOWNLOAD = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 20h14"/></svg>`;
  const SVG_REPLACE = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>`;
  const SVG_TRASH = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>`;
  const SVG_CHECK = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`;
  const SVG_FLAG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><line x1="4" y1="22" x2="4" y2="15"/></svg>`;
  const SVG_SEARCH = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>`;
  const SVG_SPARK = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>`;
  const SVG_FOLDER = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>`;
  const SVG_DISC = `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.5"/></svg>`;
  const SVG_BACK = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>`;
  const SVG_EYE_OFF = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`;
  const SVG_SHUFFLE = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg>`;
  const SVG_VERSIONS = `<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3h5v5"/><path d="M4 20L21 3"/><path d="M21 16v5h-5"/><path d="M15 15l6 6"/><path d="M4 4l5 5"/></svg>`;
  const SVG_MORE = `<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>`;
  const SVG_CLOUD_DL = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 13v7"/><polyline points="9 17 12 20 15 17"/><path d="M18 16.5a4 4 0 0 0 .6-7.9A5.5 5.5 0 0 0 8 7.5a4.5 4.5 0 0 0-1.6 8.7"/></svg>`;
  const SVG_QUEUE_NEXT = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 4 13 9 5 14 5 4"/><line x1="16" y1="6" x2="21" y2="6"/><line x1="16" y1="12" x2="21" y2="12"/><line x1="5" y1="19" x2="21" y2="19"/></svg>`;
  const SVG_QUEUE_ADD = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`;
  const SVG_HEART = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>`;

  function getDeviceIconSvg(name) {
    return /homepod/i.test(String(name || "")) ? SVG_HOMEPOD : SVG_SPEAKER;
  }

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtMs(ms) {
    const s = Math.max(0, Math.floor((ms || 0) / 1000));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function localCoverUrl(coverGuid, type = "album", w = 400) {
    if (!coverGuid) return "";
    return `/music/api/ext/local-cover?type=${encodeURIComponent(type)}&id=${encodeURIComponent(coverGuid)}&w=${w}`;
  }

  function proxyImgUrl(url) {
    if (!url) return "";
    return `/music/api/ext/img-proxy?u=${encodeURIComponent(url)}`;
  }

  function renderCoverBox({ src, cls, fallbackText = "", circle = false }) {
    const fb = fallbackText
      ? `<span class="fnos-cover-fb">${esc(fallbackText.slice(0, 1).toUpperCase())}</span>`
      : `<span class="fnos-cover-fb">${SVG_DISC}</span>`;
    if (!src) {
      return `<div class="${cls} fnos-cover-box ${circle ? "is-circle" : ""} is-empty">${fb}</div>`;
    }
    return `
      <div class="${cls} fnos-cover-box ${circle ? "is-circle" : ""}">
        <img src="${esc(src)}" alt="" loading="lazy" decoding="async"
             onerror="this.style.display='none';this.parentElement.classList.add('is-empty');" />
        ${fb}
      </div>
    `;
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || (data.ok === false && path.includes("/library/delete"))) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function toast(msg, isErr = false) {
    let el = document.getElementById("fnos-music-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "fnos-music-toast";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.className = `fnos-m-toast show ${isErr ? "err" : ""}`;
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 3400);
  }

  // ---- Semi/Settings-Grade Custom Select Dropdown (replaces native OS blue select menus) ----
  let activeSelectMenu = null;
  let activeSelectTrigger = null;

  function closeActiveSelectMenu() {
    if (activeSelectMenu) {
      activeSelectMenu.remove();
      activeSelectMenu = null;
    }
    if (activeSelectTrigger) {
      activeSelectTrigger.setAttribute("aria-expanded", "false");
      activeSelectTrigger = null;
    }
  }

  document.addEventListener("mousedown", (e) => {
    if (!activeSelectMenu) return;
    if (e.target.closest?.(".fnos-sel-menu") || e.target.closest?.(".fnos-sel-trigger")) return;
    closeActiveSelectMenu();
  }, true);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && activeSelectMenu) closeActiveSelectMenu();
  }, true);
  window.addEventListener("resize", closeActiveSelectMenu);

  function upgradeCustomSelect(selectEl, opts = {}) {
    if (!selectEl || selectEl.dataset.fnosCustomSelect) return;
    selectEl.dataset.fnosCustomSelect = "1";
    selectEl.classList.add("fnos-native-select-hidden");

    const variant = opts.variant || "form"; // "search" | "form"
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = `fnos-sel-trigger ${variant === "search" ? "in-search" : "in-form"}`;
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.title = selectEl.title || "";
    trigger.innerHTML = `<span class="fnos-sel-label"></span><span class="fnos-sel-caret">${SVG_CHEVRON}</span>`;

    const syncLabel = () => {
      const opt = selectEl.options[selectEl.selectedIndex] || selectEl.options[0];
      const lbl = trigger.querySelector(".fnos-sel-label");
      if (lbl) lbl.textContent = opt ? opt.textContent : "";
    };
    syncLabel();

    // Keep label synced when <option> list is updated asynchronously (e.g. loadDirs)
    const mo = new MutationObserver(syncLabel);
    mo.observe(selectEl, { childList: true, subtree: true });
    selectEl.addEventListener("change", syncLabel);
    selectEl._syncCustomLabel = syncLabel;

    trigger.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (activeSelectTrigger === trigger && activeSelectMenu) {
        closeActiveSelectMenu();
        return;
      }
      closeActiveSelectMenu();

      const menu = document.createElement("div");
      menu.className = "fnos-sel-menu";
      menu.setAttribute("role", "listbox");

      Array.from(selectEl.options).forEach((opt) => {
        const item = document.createElement("button");
        item.type = "button";
        const isSel = opt.value === selectEl.value;
        item.className = `fnos-sel-opt ${isSel ? "selected" : ""}`;
        item.setAttribute("role", "option");
        item.setAttribute("aria-selected", isSel ? "true" : "false");
        item.innerHTML = `<span class="fnos-sel-check">${SVG_CHECK}</span><span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(opt.textContent)}</span>`;
        item.addEventListener("click", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          selectEl.value = opt.value;
          syncLabel();
          selectEl.dispatchEvent(new Event("change", { bubbles: true }));
          closeActiveSelectMenu();
        });
        menu.appendChild(item);
      });

      document.body.appendChild(menu);
      const rect = trigger.getBoundingClientRect();
      const mw = Math.max(rect.width, variant === "search" ? 132 : 220);
      menu.style.minWidth = `${mw}px`;
      menu.style.left = `${Math.max(8, Math.min(window.innerWidth - mw - 8, rect.left))}px`;
      const mh = menu.offsetHeight || 160;
      const openUp = (window.innerHeight - rect.bottom - 10) < mh && rect.top > mh + 12;
      menu.style.top = openUp ? `${Math.max(8, rect.top - mh - 6)}px` : `${rect.bottom + 6}px`;

      trigger.setAttribute("aria-expanded", "true");
      activeSelectMenu = menu;
      activeSelectTrigger = trigger;
    });

    selectEl.parentElement?.insertBefore(trigger, selectEl.nextSibling);
  }

  // ---- Inject Styles (Scoped, Zero-Overflow, Native-Aligned) ----
  const style = document.createElement("style");
  style.textContent = `
    /* 1. Use the shared output panel from both native volume buttons. */
    #now-playing-volume-panel { display: none !important; }
    button[data-fnos-volume-trigger][data-fnos-ap-active="1"] {
      color: #fa2d48 !important;
    }
    .music-player-volume-button {
      position: relative !important;
    }
    .music-player-volume-button > svg,
    .music-player-volume-button > span {
      display: none !important;
    }
    .music-player-volume-button::before {
      content: "";
      display: block;
      width: 19px;
      height: 19px;
      background-color: currentColor;
      -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath d='M5.2 15.8A8 8 0 1 1 18.8 15.8' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M8.1 13.7A4.8 4.8 0 1 1 15.9 13.7' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M10.9 11.4a1.4 1.4 0 1 1 2.2 0' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M12 14.2l4.4 5.8H7.6l4.4-5.8z' fill='%23000'/%3E%3C/svg%3E") center / contain no-repeat;
      mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath d='M5.2 15.8A8 8 0 1 1 18.8 15.8' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M8.1 13.7A4.8 4.8 0 1 1 15.9 13.7' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M10.9 11.4a1.4 1.4 0 1 1 2.2 0' fill='none' stroke='%23000' stroke-width='1.8' stroke-linecap='round'/%3E%3Cpath d='M12 14.2l4.4 5.8H7.6l4.4-5.8z' fill='%23000'/%3E%3C/svg%3E") center / contain no-repeat;
    }
    .music-player-volume-button[data-fnos-ap-active="1"] {
      color: #fa2d48 !important;
    }
    .music-player-volume-button[data-fnos-ap-active="1"]::after {
      content: "";
      position: absolute;
      top: 7px;
      right: 7px;
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: #fa2d48;
      box-shadow: 0 0 0 1.5px rgba(24, 22, 34, 0.85);
    }

    /* 2. Inline Audio Quality Micro-Badge inside Row 2 of .music-player-readable-text (+0px horizontal width!) */
    .music-player-readable-text:has(#fnos-quality-pill) {
      display: grid !important;
      grid-template-columns: minmax(0, auto) auto;
      justify-content: start;
      column-gap: 6px;
      row-gap: 2px !important;
      align-items: center;
    }
    .music-player-readable-text:has(#fnos-quality-pill) > :nth-child(1) {
      grid-column: 1 / -1;
      min-width: 0;
    }
    .music-player-readable-text:has(#fnos-quality-pill) > :nth-child(2) {
      grid-column: 1;
      min-width: 0;
    }
    #fnos-quality-pill {
      grid-column: 2;
      display: inline-flex;
      align-items: center;
      height: 15px;
      padding: 0 5px;
      border-radius: 4px;
      border: 1px solid rgba(255, 255, 255, 0.16);
      background: rgba(255, 255, 255, 0.06);
      color: rgba(255, 255, 255, 0.72);
      font-size: 9.5px;
      font-weight: 600;
      letter-spacing: 0.2px;
      line-height: 1;
      cursor: pointer;
      white-space: nowrap;
      transition: background .15s ease, color .15s ease, border-color .15s ease;
    }
    #fnos-quality-pill:hover {
      background: rgba(255, 255, 255, 0.14);
      color: #fff;
    }
    #fnos-quality-pill.hires {
      border-color: rgba(245, 196, 81, 0.4);
      color: rgba(252, 217, 128, 0.95);
      background: rgba(245, 196, 81, 0.1);
    }
    #fnos-quality-pill.lossless {
      border-color: rgba(255, 255, 255, 0.24);
      color: rgba(255, 255, 255, 0.88);
    }

    /* 3. Clean Route Isolation when Full-Page Workspace is open */
    html.fnos-ext-page-open .music-app-sidebar + div > div:not(.music-app-topbar-shell):not(#fnos-ext-page) {
      display: none !important;
    }
    html.fnos-ext-page-open:not(.fnos-ext-discover-open) .music-app-topbar-shell {
      pointer-events: none !important;
    }
    html.fnos-ext-page-open:not(.fnos-ext-discover-open) .music-app-topbar-shell > div:not(.music-app-topbar-controls) {
      opacity: 0 !important;
      pointer-events: none !important;
    }
    html.fnos-ext-page-open:not(.fnos-ext-discover-open) .music-app-topbar-controls > div > div:first-child {
      opacity: 0 !important;
      visibility: hidden !important;
      pointer-events: none !important;
    }
    html.fnos-ext-page-open .music-app-topbar-controls > div > div:last-child {
      pointer-events: auto !important;
    }
    html.fnos-ext-page-open.fnos-ext-discover-open .music-app-topbar-shell {
      pointer-events: auto !important;
    }
    html.fnos-ext-page-open.fnos-ext-discover-open #fnos-ext-page {
      padding-top: calc(var(--music-app-toolbar-height, 64px) + 14px);
    }
    html.fnos-ext-page-open .music-app-sidebar button:not(.fnos-nav-custom) > div.pointer-events-none.absolute.inset-0 {
      opacity: 0 !important;
    }

    /* 4. Full-Page Workspace (Apple Music macOS Sequoia Design System) */
    :root {
      --am-accent: #fa2d48;
      --am-accent-hover: #ff3b56;
      --am-glass-bg: rgba(255, 255, 255, 0.065);
      --am-glass-hover: rgba(255, 255, 255, 0.115);
      --am-glass-border: rgba(255, 255, 255, 0.11);
      --am-pop-bg: rgba(34, 33, 44, 0.88);
      --am-pop-border: rgba(255, 255, 255, 0.14);
      --am-pop-shadow: inset 0 0.5px 0 rgba(255, 255, 255, 0.22), 0 22px 54px rgba(0, 0, 0, 0.55);
      --am-card-bg: rgba(255, 255, 255, 0.04);
      --am-card-border: rgba(255, 255, 255, 0.08);
      --am-row-hover: rgba(255, 255, 255, 0.06);
      --am-hairline: rgba(255, 255, 255, 0.08);
      --am-field-bg: rgba(255, 255, 255, 0.06);
      --am-field-border: rgba(255, 255, 255, 0.12);
      --am-pill-bg: rgba(255, 255, 255, 0.075);
      --am-pill-hover: rgba(255, 255, 255, 0.14);
      --am-art-shadow: 0 12px 30px rgba(0, 0, 0, 0.42), 0 0 0 0.5px rgba(255, 255, 255, 0.1);
      --am-art-shadow-hover: 0 18px 40px rgba(0, 0, 0, 0.55), 0 0 0 0.5px rgba(255, 255, 255, 0.16);
    }
    body[theme-mode="light"] {
      --am-glass-bg: rgba(255, 255, 255, 0.86);
      --am-glass-hover: rgba(255, 255, 255, 0.98);
      --am-glass-border: rgba(17, 24, 39, 0.09);
      --am-pop-bg: rgba(255, 255, 255, 0.88);
      --am-pop-border: rgba(17, 24, 39, 0.09);
      --am-pop-shadow: inset 0 0.5px 0 rgba(255, 255, 255, 0.95), 0 20px 52px rgba(15, 23, 42, 0.14), 0 2px 8px rgba(15, 23, 42, 0.05);
      --am-card-bg: rgba(255, 255, 255, 0.82);
      --am-card-border: rgba(17, 24, 39, 0.08);
      --am-row-hover: rgba(120, 120, 128, 0.08);
      --am-hairline: rgba(17, 24, 39, 0.075);
      --am-field-bg: rgba(120, 120, 128, 0.08);
      --am-field-border: rgba(17, 24, 39, 0.1);
      --am-pill-bg: rgba(120, 120, 128, 0.09);
      --am-pill-hover: rgba(120, 120, 128, 0.16);
      --am-art-shadow: 0 10px 26px rgba(15, 23, 42, 0.13), 0 0 0 0.5px rgba(17, 24, 39, 0.08);
      --am-art-shadow-hover: 0 16px 36px rgba(15, 23, 42, 0.2), 0 0 0 0.5px rgba(17, 24, 39, 0.12);
    }

    #fnos-ext-page {
      position: absolute;
      inset: 0;
      z-index: 50;
      overflow-y: auto;
      padding: 18px 40px 124px 40px;
      background:
        radial-gradient(640px circle at 12% -6%, rgba(250, 45, 72, 0.08), transparent 65%),
        radial-gradient(520px circle at 88% 8%, rgba(99, 102, 241, 0.055), transparent 60%),
        linear-gradient(180deg, #171620 0%, #111018 100%);
      color: var(--fnos-txt-0, #f3f4f6);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", sans-serif;
    }
    .fnos-pg-inner {
      max-width: 1180px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 24px;
    }
    .fnos-pg-topbar {
      display: flex;
      align-items: center;
      justify-content: flex-start;
      gap: 12px;
      min-height: 44px;
      padding-right: 116px;
      flex-wrap: wrap;
    }
    .fnos-m-tabs {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      height: 42px;
      padding: 4px;
      border-radius: 999px;
      background: var(--am-glass-bg);
      border: 1px solid var(--am-glass-border);
      backdrop-filter: blur(24px) saturate(180%);
      -webkit-backdrop-filter: blur(24px) saturate(180%);
    }
    .fnos-m-tab {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 32px;
      padding: 0 16px;
      border-radius: 999px;
      border: none;
      background: transparent;
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.62));
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      transition: background .16s ease, color .16s ease, box-shadow .16s ease;
    }
    .fnos-m-tab:hover { color: var(--fnos-txt-0, #fff); }
    .fnos-m-tab.active {
      background: rgba(255, 255, 255, 0.16);
      color: #ffffff;
      font-weight: 600;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.22);
    }
    .fnos-tab-cnt {
      padding: 1px 6px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      background: rgba(245, 158, 11, 0.22);
      color: var(--fnos-amber-txt, #fcd34d);
    }

    /* Native-Grade Home-Synced Search Pill, Settings-Style Select Menu & Directory Popover */
    .fnos-discover-bar {
      display: flex;
      align-items: center;
      gap: 10px;
      min-height: 44px;
      padding-right: 116px;
      flex-wrap: wrap;
    }
    .fnos-search-pill {
      display: flex;
      align-items: center;
      gap: 8px;
      height: 44px;
      flex: 1;
      min-width: 280px;
      max-width: 500px;
      padding: 0 6px 0 16px;
      border-radius: 44px;
      background: var(--semi-color-Floating-bg, var(--am-glass-bg));
      border: 1px solid var(--semi-color-Floating-border, var(--am-glass-border));
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.04);
      transition: background .18s ease, border-color .18s ease, box-shadow .18s ease;
    }
    body:not([theme-mode="light"]) .fnos-search-pill {
      box-shadow: none;
    }
    .fnos-search-pill:hover,
    .fnos-search-pill:focus-within {
      background: var(--semi-color-tertiary-hover, var(--am-glass-hover));
      border-color: var(--semi-color-Floating-border, var(--am-glass-border));
    }
    .fnos-search-input {
      flex: 1;
      min-width: 120px;
      background: transparent;
      border: none;
      outline: none;
      color: var(--semi-color-text-0, var(--fnos-txt-0, #fff));
      caret-color: var(--semi-color-text-0, #fff);
      font-size: 14px;
      padding: 0;
    }
    .fnos-search-input::placeholder { color: var(--semi-color-text-2, var(--fnos-txt-muted, rgba(255, 255, 255, 0.44))); }
    .fnos-native-select-hidden {
      position: absolute !important;
      width: 1px !important;
      height: 1px !important;
      opacity: 0 !important;
      pointer-events: none !important;
      overflow: hidden !important;
    }
    .fnos-src-wrap {
      position: relative;
      display: inline-flex;
      align-items: center;
      padding-left: 8px;
      border-left: 1px solid var(--am-hairline);
      flex-shrink: 0;
    }
    .fnos-sel-trigger {
      appearance: none;
      -webkit-appearance: none;
      display: inline-flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      border: 1px solid transparent;
      background: var(--semi-color-fill-0, var(--am-field-bg));
      color: var(--semi-color-text-0, var(--fnos-txt-0));
      font: inherit;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      transition: background .15s ease, border-color .15s ease;
      text-align: left;
      box-sizing: border-box;
    }
    .fnos-sel-trigger:hover { background: var(--semi-color-fill-1, var(--am-pill-hover)); }
    .fnos-sel-trigger.in-search {
      height: 30px;
      padding: 0 10px 0 12px;
      border-radius: 999px;
      font-size: 12px;
      background: var(--semi-color-fill-0, rgba(120, 120, 128, 0.08));
      color: var(--semi-color-text-1, var(--fnos-txt-1));
    }
    .fnos-sel-trigger.in-search:hover {
      background: var(--semi-color-fill-1, rgba(120, 120, 128, 0.14));
      color: var(--semi-color-text-0, var(--fnos-txt-0));
    }
    .fnos-sel-trigger.in-form {
      width: 100%;
      height: 36px;
      padding: 0 12px;
      border-radius: 10px;
      border-color: var(--am-field-border);
      font-size: 12.5px;
    }
    .fnos-sel-label {
      flex: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .fnos-sel-caret {
      display: inline-flex;
      flex-shrink: 0;
      color: var(--semi-color-text-2, var(--fnos-txt-2));
      transition: transform .16s ease;
    }
    .fnos-sel-trigger[aria-expanded="true"] .fnos-sel-caret {
      transform: rotate(180deg);
    }
    .fnos-sel-menu {
      position: fixed;
      z-index: 2147483300;
      min-width: 148px;
      max-height: 280px;
      overflow-y: auto;
      padding: 5px;
      border-radius: 14px;
      background: var(--semi-color-pop-bg, rgba(38, 37, 48, 0.96));
      border: 1px solid var(--semi-color-border, rgba(255, 255, 255, 0.12));
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.36);
      backdrop-filter: blur(28px) saturate(180%);
      -webkit-backdrop-filter: blur(28px) saturate(180%);
      display: flex;
      flex-direction: column;
      gap: 2px;
      animation: fnos-ap-in 140ms cubic-bezier(0.22, 1, 0.36, 1);
    }
    body[theme-mode="light"] .fnos-sel-menu {
      background: rgba(255, 255, 255, 0.97);
      border-color: rgba(17, 24, 39, 0.08);
      box-shadow: 0 12px 32px rgba(15, 23, 42, 0.14), 0 2px 6px rgba(15, 23, 42, 0.04);
    }
    .fnos-sel-opt {
      appearance: none;
      width: 100%;
      border: none;
      background: transparent;
      color: var(--semi-color-text-0, var(--fnos-txt-0));
      font: inherit;
      font-size: 13px;
      font-weight: 400;
      padding: 8px 10px;
      border-radius: 9px;
      display: flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      text-align: left;
      transition: background .12s ease;
    }
    .fnos-sel-opt:hover {
      background: var(--semi-color-fill-0, rgba(120, 120, 128, 0.1));
    }
    .fnos-sel-opt.selected {
      background: var(--semi-color-fill-1, rgba(120, 120, 128, 0.14));
      font-weight: 600;
    }
    .fnos-sel-check {
      width: 14px;
      height: 14px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      color: var(--semi-color-text-1, var(--fnos-txt-1));
      opacity: 0;
    }
    .fnos-sel-opt.selected .fnos-sel-check { opacity: 1; }
    .fnos-search-go {
      width: 32px;
      height: 32px;
      border-radius: 50%;
      border: none;
      background: transparent;
      color: var(--semi-color-text-2, var(--fnos-txt-2));
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      flex-shrink: 0;
      transition: background .15s ease, color .15s ease, transform .12s ease;
    }
    .fnos-search-go:hover { background: var(--semi-color-fill-1, rgba(120, 120, 128, 0.14)); color: var(--semi-color-text-0, #fff); }
    .fnos-search-go:active { transform: scale(0.95); }
    .fnos-dir-wrap { position: relative; }
    .fnos-dir-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 44px;
      padding: 0 15px;
      border-radius: 44px;
      background: var(--semi-color-Floating-bg, var(--am-glass-bg));
      border: 1px solid var(--semi-color-Floating-border, var(--am-glass-border));
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.04);
      color: var(--semi-color-text-0, var(--fnos-txt-1));
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      max-width: 220px;
      transition: background .15s ease, border-color .15s ease, color .15s ease;
    }
    body:not([theme-mode="light"]) .fnos-dir-pill { box-shadow: none; }
    .fnos-dir-pill:hover { background: var(--semi-color-tertiary-hover, var(--am-glass-hover)); color: var(--semi-color-text-0, #fff); }
    .fnos-dir-popover {
      position: absolute;
      top: 52px;
      left: 0;
      z-index: 80;
      width: 344px;
      padding: 16px;
      border-radius: 18px;
      background: var(--am-pop-bg);
      border: 1px solid var(--am-pop-border);
      box-shadow: var(--am-pop-shadow);
      backdrop-filter: blur(44px) saturate(190%);
      -webkit-backdrop-filter: blur(44px) saturate(190%);
      display: none;
      flex-direction: column;
      gap: 12px;
      animation: fnos-ap-in 160ms cubic-bezier(0.22, 1, 0.36, 1);
    }
    .fnos-dir-popover.open { display: flex; }
    .fnos-dir-pop-title {
      font-size: 13px;
      font-weight: 600;
      color: var(--fnos-txt-0, #f9fafb);
      letter-spacing: -0.01em;
    }
    .fnos-dir-pop-label {
      font-size: 11px;
      font-weight: 600;
      color: var(--fnos-txt-muted);
      margin-bottom: -6px;
    }
    .fnos-select-wrap {
      position: relative;
      display: flex;
      align-items: center;
      width: 100%;
    }
    .fnos-dir-strip {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.56));
    }

    /* Cover Boxes (Real images + graceful monochrome fallback, never browser [?]) */
    .fnos-cover-box {
      position: relative;
      overflow: hidden;
      background: linear-gradient(135deg, rgba(128,128,140,0.14), rgba(128,128,140,0.06));
      display: flex;
      align-items: center;
      justify-content: center;
      color: var(--fnos-txt-muted, rgba(255, 255, 255, 0.32));
      flex-shrink: 0;
    }
    .fnos-cover-box img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .fnos-cover-box .fnos-cover-fb {
      display: none;
      align-items: center;
      justify-content: center;
      font-weight: 700;
    }
    .fnos-cover-box.is-empty .fnos-cover-fb { display: flex; }
    .fnos-cover-box.is-circle { border-radius: 50%; }

    /* Apple Music Editorial Section Headings & Filter Pills */
    #ol-discover-shelves > section + section {
      padding-top: 24px;
      border-top: 1px solid var(--am-hairline);
    }
    .fnos-sec-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin: 0 0 16px 0;
    }
    .fnos-sec-title {
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.025em;
      color: var(--fnos-txt-0, #fff);
      margin: 0 0 14px 0;
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
    }
    .fnos-sec-head .fnos-sec-title { margin: 0; }
    .fnos-sec-sub {
      font-size: 12.5px;
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.45));
      font-weight: 500;
    }
    .fnos-sub-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .fnos-sub-pill {
      padding: 5px 13px;
      border-radius: 999px;
      border: 1px solid var(--am-glass-border);
      background: var(--am-pill-bg);
      color: var(--fnos-txt-1, rgba(255, 255, 255, 0.72));
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      transition: all .15s ease;
    }
    .fnos-sub-pill:hover { color: var(--fnos-txt-0, #fff); background: var(--am-pill-hover); }
    .fnos-sub-pill.active {
      background: var(--am-accent);
      border-color: var(--am-accent);
      color: #fff;
      font-weight: 600;
      box-shadow: 0 4px 12px rgba(250, 45, 72, 0.25);
    }

    /* Apple Music Editorial Charts (Artwork-only Shadow, Crisp Light & Dark Top-3 Rows) */
    .fnos-chart-featured-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 20px;
    }
    .fnos-chart-card {
      display: flex;
      flex-direction: column;
      gap: 10px;
      cursor: pointer;
      transition: transform .24s cubic-bezier(0.22, 1, 0.36, 1);
    }
    .fnos-chart-card:hover { transform: translateY(-4px); }
    .fnos-chart-editorial-art {
      position: relative;
      width: 100%;
      aspect-ratio: 1;
      border-radius: 14px;
      overflow: hidden;
      box-shadow: var(--am-art-shadow);
      transition: box-shadow .24s ease;
    }
    .fnos-chart-card:hover .fnos-chart-editorial-art {
      box-shadow: var(--am-art-shadow-hover);
    }
    .fnos-chart-mosaic {
      position: absolute;
      inset: 0;
      display: grid;
      grid-template-columns: 1fr 1fr;
      grid-template-rows: 1fr 1fr;
    }
    .fnos-chart-mosaic img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .fnos-chart-scrim {
      position: absolute;
      inset: 0;
      background: linear-gradient(180deg, rgba(0,0,0,0.06) 0%, rgba(0,0,0,0.18) 46%, rgba(0,0,0,0.82) 100%);
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      padding: 11px 13px 13px 13px;
    }
    .fnos-chart-badge {
      align-self: flex-start;
      padding: 2px 8px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.2);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      color: #fff;
      font-size: 9.5px;
      font-weight: 700;
      letter-spacing: 0.65px;
    }
    .fnos-chart-title-overlay {
      font-size: 16.5px;
      font-weight: 700;
      color: #fff;
      letter-spacing: -0.3px;
      line-height: 1.2;
      text-shadow: 0 2px 10px rgba(0, 0, 0, 0.45);
    }
    .fnos-chart-sub-overlay {
      font-size: 11px;
      color: rgba(255, 255, 255, 0.78);
      margin-top: 2px;
    }
    .fnos-chart-top3 {
      display: flex;
      flex-direction: column;
      gap: 4px;
      padding: 2px 2px 0 2px;
    }
    .fnos-chart-line {
      font-size: 12px;
      line-height: 1.35;
      color: var(--fnos-txt-0, rgba(255, 255, 255, 0.9));
      font-weight: 500;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-chart-line .fnos-chart-artist {
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.55));
      font-weight: 400;
    }
    .fnos-chart-line b {
      color: var(--fnos-txt-muted, rgba(255, 255, 255, 0.42));
      margin-right: 6px;
      font-variant-numeric: tabular-nums;
      font-weight: 700;
    }
    .fnos-chart-line:first-child b { color: var(--am-accent); }

    /* Apple Music Borderless Cover Grid */
    .fnos-grid-albums {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(162px, 1fr));
      gap: 22px 18px;
    }
    .fnos-album-card {
      cursor: pointer;
      display: flex;
      flex-direction: column;
      gap: 8px;
      transition: transform .22s cubic-bezier(0.22, 1, 0.36, 1);
    }
    .fnos-album-card:hover { transform: translateY(-3px); }
    .fnos-art-wrap {
      position: relative;
      width: 100%;
    }
    .fnos-pl-badge {
      position: absolute;
      top: 8px;
      right: 8px;
      z-index: 2;
      padding: 2px 8px;
      border-radius: 999px;
      background: rgba(12, 12, 18, 0.68);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      color: rgba(255, 255, 255, 0.94);
      font-size: 10.5px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
    }
    .fnos-art-actions {
      position: absolute;
      inset: 0;
      z-index: 2;
      border-radius: 12px;
      background: linear-gradient(180deg, rgba(0,0,0,0.02) 38%, rgba(0,0,0,0.62) 100%);
      opacity: 0;
      display: flex;
      align-items: flex-end;
      justify-content: flex-end;
      gap: 7px;
      padding: 10px;
      transition: opacity .16s ease;
    }
    .fnos-album-card:hover .fnos-art-actions { opacity: 1; }
    .fnos-art-circle-btn {
      width: 34px;
      height: 34px;
      border-radius: 50%;
      border: 1px solid rgba(255, 255, 255, 0.25);
      background: rgba(22, 22, 28, 0.78);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      color: #fff;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: transform .14s ease, background .14s ease;
    }
    .fnos-art-circle-btn:hover { transform: scale(1.08); background: var(--am-accent); border-color: var(--am-accent); }
    .fnos-art-circle-btn.play-accent { background: rgba(250, 45, 72, 0.94); border-color: transparent; }

    /* Live Chart / Playlist Detail Hero */
    .fnos-detail-hero {
      display: flex;
      align-items: center;
      gap: 22px;
      padding: 20px;
      border-radius: 18px;
      background: var(--am-card-bg);
      border: 1px solid var(--am-card-border);
      backdrop-filter: blur(24px);
      -webkit-backdrop-filter: blur(24px);
    }
    .fnos-detail-art {
      width: 136px;
      height: 136px;
      border-radius: 14px;
      box-shadow: var(--am-art-shadow);
    }
    .fnos-rank-num {
      width: 28px;
      text-align: center;
      font-size: 13px;
      font-weight: 700;
      color: var(--fnos-txt-muted, rgba(255, 255, 255, 0.4));
      font-variant-numeric: tabular-nums;
      flex-shrink: 0;
    }
    .fnos-rank-num.top3 { color: var(--am-accent); }
    .fnos-album-art {
      width: 100%;
      aspect-ratio: 1;
      border-radius: 12px;
      box-shadow: var(--am-art-shadow);
      transition: box-shadow .22s ease;
    }
    .fnos-album-card:hover .fnos-album-art {
      box-shadow: var(--am-art-shadow-hover);
    }
    .fnos-album-name {
      font-size: 13px;
      font-weight: 600;
      color: var(--fnos-txt-0, #f9fafb);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      line-height: 1.3;
    }
    .fnos-album-meta {
      font-size: 12px;
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.5));
      margin-top: -4px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    /* Apple Music Circular Artist Gallery */
    .fnos-grid-artists {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(152px, 1fr));
      gap: 18px 14px;
    }
    .fnos-artist-card {
      min-width: 0;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 8px;
      padding: 8px 6px;
      border-radius: 14px;
      border: none;
      background: transparent;
      color: var(--fnos-txt-0, #f3f4f6);
      cursor: pointer;
      transition: background .16s ease, transform .2s ease;
    }
    .fnos-artist-card:hover {
      background: var(--am-row-hover);
      transform: translateY(-2px);
    }
    .fnos-artist-ava {
      width: 100%;
      aspect-ratio: 1;
      font-size: 20px;
      box-shadow: var(--am-art-shadow);
    }
    .fnos-global-chart {
      font: inherit;
      font-size: 13px;
      font-weight: 600;
      line-height: 1.35;
      letter-spacing: normal;
    }
    .fnos-global-chart-meta { margin-top: -3px; }
    .fnos-nav-upgrade {
      color: #fcd34d;
      flex-shrink: 0;
      font-size: 10px;
      font-variant-numeric: tabular-nums;
      margin-inline-start: 3px;
    }
    .fnos-artist-name {
      font-size: 13px;
      font-weight: 600;
      max-width: 100%;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-artist-cnt {
      font-size: 11.5px;
      color: var(--fnos-txt-2, rgba(255, 255, 255, 0.45));
      margin-top: -4px;
    }

    /* Mood Chips & Apple Music Hairline Track Rows / Pill Controls */
    .fnos-grid-tracks {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
      gap: 10px;
    }
    .fnos-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 14px;
      border-radius: 999px;
      background: var(--am-pill-bg);
      border: 1px solid var(--am-glass-border);
      color: var(--fnos-txt-1, rgba(255, 255, 255, 0.85));
      font-size: 12.5px;
      cursor: pointer;
      transition: all .15s ease;
    }
    .fnos-chip:hover {
      background: rgba(250, 45, 72, 0.14);
      border-color: rgba(250, 45, 72, 0.45);
      color: var(--fnos-txt-0, #fff);
    }

    .fnos-m-card {
      background: var(--am-card-bg);
      border: 1px solid var(--am-card-border);
      border-radius: 16px;
      padding: 16px 18px;
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
    }
    .fnos-m-card.replace-banner {
      background: rgba(245, 158, 11, 0.1);
      border-color: rgba(245, 158, 11, 0.35);
    }
    .fnos-m-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
    .fnos-m-btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 5px;
      height: 31px; padding: 0 13px; border-radius: 999px;
      border: 1px solid var(--am-glass-border);
      background: var(--am-pill-bg); color: var(--fnos-txt-0, #f3f4f6);
      font-size: 12px; font-weight: 500; cursor: pointer; white-space: nowrap;
      transition: background .15s ease, border-color .15s ease, transform .12s ease;
    }
    .fnos-m-btn:hover { background: var(--am-pill-hover); }
    .fnos-m-btn:active { transform: scale(0.97); }
    .fnos-m-btn.primary { background: var(--am-accent); border-color: var(--am-accent); color: #fff; font-weight: 600; }
    .fnos-m-btn.primary:hover { background: var(--am-accent-hover); }
    .fnos-m-btn.amber { background: rgba(245, 158, 11, 0.16); border-color: rgba(245, 158, 11, 0.42); color: var(--fnos-amber-txt, #fcd34d); font-weight: 600; }
    .fnos-m-btn.green { background: rgba(16, 185, 129, 0.14); border-color: rgba(16, 185, 129, 0.38); color: var(--fnos-green-txt, #34d399); font-weight: 600; }
    .fnos-m-btn.danger { background: rgba(239, 68, 68, 0.14); border-color: rgba(239, 68, 68, 0.36); color: var(--fnos-red-txt, #fca5a5); }
    .fnos-m-btn.ghost { background: transparent; border-color: transparent; color: var(--fnos-txt-2, rgba(255,255,255,0.65)); }
    .fnos-m-btn.ghost:hover { background: var(--am-row-hover); color: var(--fnos-txt-0, #fff); }
    .fnos-m-btn:disabled { opacity: 0.45; cursor: not-allowed; }
    .fnos-m-input, .fnos-m-select {
      -webkit-appearance: none;
      appearance: none;
      height: 36px;
      background: var(--am-field-bg);
      border: 1px solid var(--am-field-border);
      border-radius: 10px;
      color: var(--fnos-txt-0, #f9fafb);
      padding: 0 12px;
      font-size: 12.5px;
      outline: none;
      box-sizing: border-box;
      transition: border-color .15s ease, box-shadow .15s ease, background .15s ease;
    }
    .fnos-select-wrap .fnos-m-select { padding-right: 30px; cursor: pointer; }
    .fnos-m-input:focus, .fnos-m-select:focus {
      border-color: rgba(250, 45, 72, 0.65);
      box-shadow: 0 0 0 3px rgba(250, 45, 72, 0.14);
    }
    .fnos-m-track {
      display: flex; align-items: center; gap: 12px;
      padding: 9px 12px; border-radius: 10px;
      background: transparent;
      border: 1px solid transparent;
      border-bottom-color: var(--am-hairline);
      transition: background .14s ease, border-color .14s ease;
    }
    .fnos-m-track:hover {
      background: var(--am-row-hover);
      border-color: transparent;
    }
    .fnos-result-actions {
      display: flex;
      justify-content: flex-end;
      flex-wrap: wrap;
      gap: 6px;
    }
    .fnos-m-track.orig-best {
      background: rgba(16, 185, 129, 0.08);
      border-color: rgba(16, 185, 129, 0.34);
    }
    .fnos-m-cover {
      width: 46px; height: 46px; border-radius: 8px;
      box-shadow: 0 3px 10px rgba(0, 0, 0, 0.16);
    }
    .fnos-m-tag {
      display: inline-block; padding: 2px 7px; border-radius: 6px;
      font-size: 10.5px; font-weight: 600; margin-right: 4px;
      background: var(--am-pill-bg); color: var(--fnos-txt-1, #d1d5db);
    }
    .fnos-m-tag.flac { background: rgba(16, 185, 129, 0.16); color: var(--fnos-green-txt, #34d399); }
    .fnos-m-tag.hires { background: rgba(245, 158, 11, 0.16); color: var(--fnos-amber-txt, #fbbf24); }
    .fnos-m-tag.warn { background: rgba(239, 68, 68, 0.14); color: var(--fnos-red-txt, #fca5a5); }
    .fnos-m-tag.orig { background: rgba(16, 185, 129, 0.2); color: var(--fnos-green-bright, #6ee7b7); border: 1px solid rgba(16,185,129,0.38); }

    .fnos-compare-grid {
      display: grid;
      grid-template-columns: 300px 1fr;
      gap: 20px;
      align-items: start;
    }

    .fnos-m-tag.info { background: rgba(56, 189, 248, 0.14); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.28); }

    /* Apple Design AirPlay Popover (macOS Sequoia / Apple Music HIG) */
    @keyframes fnos-ap-in {
      from { opacity: 0; transform: translateY(6px) scale(0.97); }
      to { opacity: 1; transform: translateY(0) scale(1); }
    }
    .fnos-ap-pop {
      position: fixed;
      z-index: 2147483200;
      width: 304px;
      padding: 10px;
      border-radius: 20px;
      background: rgba(34, 32, 44, 0.78);
      border: 1px solid rgba(255, 255, 255, 0.16);
      backdrop-filter: blur(44px) saturate(190%);
      -webkit-backdrop-filter: blur(44px) saturate(190%);
      box-shadow: inset 0 0.5px 0 rgba(255, 255, 255, 0.24), 0 24px 60px rgba(0, 0, 0, 0.56);
      color: #f3f4f6;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
      display: flex;
      flex-direction: column;
      gap: 4px;
      animation: fnos-ap-in 160ms cubic-bezier(0.22, 1, 0.36, 1);
      transform-origin: bottom right;
      max-height: calc(100dvh - 24px);
      overflow-y: auto;
      overscroll-behavior: contain;
    }
    .fnos-ap-group-card {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 6px 8px 8px 8px;
    }
    .fnos-ap-group-art {
      width: 40px;
      height: 40px;
      border-radius: 9px;
      background: rgba(255, 255, 255, 0.08);
      border: 0.5px solid rgba(255, 255, 255, 0.14);
      color: rgba(255, 255, 255, 0.78);
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      flex-shrink: 0;
    }
    .fnos-ap-group-art img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .fnos-ap-group-meta {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 1.5px;
    }
    .fnos-ap-group-dev {
      font-size: 10.5px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.45px;
      color: rgba(255, 255, 255, 0.48);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-ap-group-status {
      font-size: 13.5px;
      font-weight: 600;
      color: #f9fafb;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      line-height: 1.25;
    }
    .fnos-ap-group-sub {
      font-size: 11.5px;
      font-weight: 400;
      color: rgba(255, 255, 255, 0.54);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      line-height: 1.2;
    }
    .fnos-ap-divider {
      height: 1px;
      background: rgba(255, 255, 255, 0.09);
      margin: 2px 6px 4px 6px;
    }
    .fnos-ap-row {
      display: flex;
      flex-direction: column;
      gap: 8px;
      padding: 8px 10px;
      border-radius: 12px;
      background: transparent;
      transition: background .14s ease;
    }
    .fnos-ap-row:hover { background: rgba(255, 255, 255, 0.065); }
    .fnos-ap-row.selected { background: rgba(255, 255, 255, 0.085); }
    .fnos-ap-row.locked .fnos-ap-main { cursor: default; }
    .fnos-ap-main {
      width: 100%;
      appearance: none;
      border: 0;
      background: none;
      color: inherit;
      font: inherit;
      text-align: left;
      display: flex;
      align-items: center;
      gap: 10px;
      cursor: pointer;
      user-select: none;
    }
    .fnos-ap-ico {
      width: 24px;
      height: 24px;
      border-radius: 6px;
      background: transparent;
      color: rgba(255, 255, 255, 0.58);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      transition: color .14s ease;
    }
    .fnos-ap-row.selected .fnos-ap-ico {
      background: transparent;
      color: #ffffff;
    }
    .fnos-ap-name {
      flex: 1;
      min-width: 0;
      font-size: 13px;
      font-weight: 500;
      color: #f9fafb;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-ap-check {
      width: 20px;
      height: 20px;
      border-radius: 50%;
      border: 1.5px solid rgba(255, 255, 255, 0.26);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      transition: all .14s ease;
      color: transparent;
    }
    .fnos-ap-row.selected .fnos-ap-check {
      background: #fa2d48;
      border-color: #fa2d48;
      color: #fff;
    }
    .fnos-ap-row.locked .fnos-ap-check {
      background: rgba(255, 255, 255, 0.2);
      border-color: transparent;
      color: rgba(255, 255, 255, 0.85);
      opacity: 0.72;
    }
    .fnos-ap-vol-wrap {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 2px 2px 2px 34px;
    }
    .fnos-ap-vol-ico {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: rgba(255, 255, 255, 0.45);
      flex-shrink: 0;
    }
    .fnos-ap-vol {
      -webkit-appearance: none;
      appearance: none;
      flex: 1;
      height: 5px;
      border-radius: 999px;
      outline: none;
      cursor: pointer;
      background: linear-gradient(to right, rgba(255, 255, 255, 0.92) 0%, rgba(255, 255, 255, 0.92) var(--val, 50%), rgba(255, 255, 255, 0.18) var(--val, 50%), rgba(255, 255, 255, 0.18) 100%);
    }
    .fnos-ap-vol::-webkit-slider-thumb {
      -webkit-appearance: none;
      appearance: none;
      width: 15px;
      height: 15px;
      border-radius: 50%;
      background: #ffffff;
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.45), 0 0 0 0.5px rgba(0, 0, 0, 0.12);
      cursor: pointer;
      transition: transform .12s ease;
    }
    .fnos-ap-vol::-webkit-slider-thumb:hover,
    .fnos-ap-vol:active::-webkit-slider-thumb {
      transform: scale(1.12);
    }
    .fnos-ap-vol::-moz-range-thumb {
      width: 15px;
      height: 15px;
      border: none;
      border-radius: 50%;
      background: #ffffff;
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.45), 0 0 0 0.5px rgba(0, 0, 0, 0.12);
      cursor: pointer;
      transition: transform .12s ease;
    }
    .fnos-ap-vol-pct {
      width: 32px;
      text-align: right;
      font-size: 11px;
      color: rgba(255, 255, 255, 0.52);
      font-variant-numeric: tabular-nums;
      flex-shrink: 0;
    }
    .fnos-ap-sync-bar {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      padding: 6px 10px 4px 10px;
      margin-top: 2px;
      border-top: 1px solid rgba(255, 255, 255, 0.08);
      font-size: 11px;
      color: rgba(255, 255, 255, 0.56);
    }
    .fnos-ap-sync-btn {
      background: rgba(255, 255, 255, 0.08);
      border: none;
      border-radius: 999px;
      color: rgba(255, 255, 255, 0.82);
      font-size: 10.5px;
      font-weight: 500;
      padding: 3px 9px;
      cursor: pointer;
    }
    .fnos-ap-sync-btn:hover { background: rgba(255, 255, 255, 0.14); color: #fff; }
    .fnos-ap-sync-panel {
      display: flex;
      flex-direction: column;
      gap: 8px;
      padding: 8px 10px;
      border-radius: 12px;
      background: rgba(255, 255, 255, 0.04);
    }
    .fnos-ap-sync-row {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .fnos-ap-sync-hdr {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 11px;
      color: rgba(255, 255, 255, 0.72);
    }
    .fnos-ap-sync-ctrl {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .fnos-ap-step {
      background: rgba(255, 255, 255, 0.08);
      border: none;
      border-radius: 6px;
      color: rgba(255, 255, 255, 0.82);
      font-size: 10.5px;
      padding: 2px 6px;
      cursor: pointer;
    }
    .fnos-ap-step:hover { background: rgba(255, 255, 255, 0.16); color: #fff; }
    .fnos-m-toast {
      position: fixed; top: 18px; left: 50%; transform: translateX(-50%) translateY(-14px);
      opacity: 0; pointer-events: none; z-index: 2147483600; padding: 9px 16px; border-radius: 999px;
      background: rgba(20, 22, 32, 0.94); border: 1px solid rgba(52, 211, 153, 0.5);
      color: #ecfdf5; font-size: 13px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4); transition: all .2s ease;
    }
    .fnos-m-toast.err { border-color: rgba(248, 113, 113, 0.7); color: #fef2f2; }
    .fnos-m-toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

    /* Native Online Playlist Row Download & Batch Toolbar */
    .fnos-pl-size-cell {
      position: relative;
      display: flex !important;
      align-items: center;
      overflow: visible !important;
    }
    .fnos-pl-size-cell.fnos-pl-blank {
      font-size: 0 !important;
      color: transparent !important;
    }
    .fnos-pl-dl-btn {
      display: inline-flex; align-items: center; gap: 4px;
      height: 24px; padding: 0 9px; border-radius: 999px;
      font-size: 11px; font-weight: 600; line-height: 1; white-space: nowrap;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: rgba(255, 255, 255, 0.08);
      color: rgba(255, 255, 255, 0.9);
      cursor: pointer; transition: all .16s ease;
    }
    .fnos-pl-dl-btn svg { width: 12px; height: 12px; flex-shrink: 0; }
    .fnos-pl-dl-btn:hover:not(:disabled):not(.is-done) {
      background: rgba(250, 35, 59, 0.18);
      border-color: rgba(250, 35, 59, 0.45);
      color: #ff7a88;
    }
    .fnos-menu-add-lib.is-disabled,
    .fnos-menu-similar.is-disabled {
      opacity: 0.5;
      pointer-events: none;
    }
    .fnos-sim-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 18px;
      font-family: inherit;
      color: var(--semi-color-text-0, inherit);
      border-bottom: 1px solid var(--semi-color-border, rgba(255, 255, 255, 0.08));
      flex-wrap: wrap;
    }
    .fnos-sim-tabs {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .fnos-sim-tab {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 30px;
      padding: 0 12px;
      border-radius: 999px;
      border: 1px solid var(--semi-color-border, rgba(255, 255, 255, 0.14));
      background: transparent;
      color: var(--semi-color-text-1, inherit);
      font-family: inherit;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
    }
    .fnos-sim-tab.active {
      background: rgba(250, 45, 72, 0.14);
      border-color: rgba(250, 45, 72, 0.42);
      color: #ff6b81;
    }
    body[theme-mode="light"] .fnos-sim-tab.active {
      background: rgba(250, 45, 72, 0.09);
      color: #d60027;
    }
    .fnos-sim-tab:disabled {
      opacity: 0.55;
      cursor: wait;
    }
    .fnos-sim-summary {
      margin: 0 0 10px;
      padding: 8px 12px;
      border-radius: 10px;
      font-family: inherit;
      font-size: 12.5px;
      color: var(--semi-color-text-1, rgba(255, 255, 255, 0.85));
      background: rgba(250, 45, 72, 0.1);
      border: 1px solid rgba(250, 45, 72, 0.2);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    body[theme-mode="light"] .fnos-sim-summary {
      color: #881337;
      background: rgba(250, 45, 72, 0.06);
      border-color: rgba(250, 45, 72, 0.16);
    }
    .fnos-sim-reason {
      display: inline-flex;
      align-items: center;
      max-width: 100%;
      padding: 1px 7px;
      border-radius: 999px;
      font-family: inherit;
      font-size: 11px;
      color: var(--semi-color-text-2, rgba(255, 255, 255, 0.68));
      background: var(--semi-color-fill-0, rgba(255, 255, 255, 0.08));
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      vertical-align: middle;
    }
    .fnos-pl-dl-btn.is-done {
      background: rgba(52, 211, 153, 0.14);
      border-color: rgba(52, 211, 153, 0.34);
      color: #6ee7b7;
      cursor: default;
    }
    .fnos-pl-dl-btn:disabled { opacity: 0.72; cursor: wait; }
    .fnos-pl-dl-all-btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      height: 44px; padding: 0 18px; border-radius: 44px; box-sizing: border-box; flex-shrink: 0;
      font-size: 13px; font-weight: 600; line-height: 1; white-space: nowrap;
      border: 1px solid rgba(250, 35, 59, 0.38);
      background: rgba(250, 35, 59, 0.16);
      color: #ff8a96; cursor: pointer; transition: all .16s ease;
    }
    .fnos-pl-dl-all-btn svg { width: 14px; height: 14px; flex-shrink: 0; }
    .fnos-pl-dl-all-btn:hover:not(:disabled) {
      background: rgba(250, 35, 59, 0.28);
      border-color: rgba(250, 35, 59, 0.6);
      color: #fff;
    }
    .fnos-pl-dl-all-btn:disabled { opacity: 0.75; cursor: wait; }

    /* Native Track Table Version Switcher Column & Picker Popover */
    .fnos-ver-col-hdr {
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-ver-cell {
      position: relative;
      z-index: 10;
      display: flex;
      align-items: center;
      min-width: 0;
    }
    .fnos-ver-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      height: 24px;
      max-width: 100%;
      padding: 0 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      line-height: 1;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: rgba(255, 255, 255, 0.07);
      color: rgba(255, 255, 255, 0.86);
      cursor: pointer;
      transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
    }
    .fnos-ver-btn svg { width: 11px; height: 11px; flex-shrink: 0; }
    .fnos-ver-btn span { overflow: hidden; text-overflow: ellipsis; }
    .fnos-ver-btn:hover {
      background: rgba(250, 45, 72, 0.18);
      border-color: rgba(250, 45, 72, 0.45);
      color: #ff8a96;
    }
    .fnos-ver-btn.has-custom {
      background: rgba(250, 45, 72, 0.15);
      border-color: rgba(250, 45, 72, 0.42);
      color: #ff8a96;
    }
    .fnos-ver-backdrop {
      position: fixed;
      inset: 0;
      z-index: 9998;
      background: rgba(0, 0, 0, 0.42);
      backdrop-filter: blur(6px);
      -webkit-backdrop-filter: blur(6px);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .fnos-ver-modal {
      width: min(580px, 100%);
      max-height: min(640px, 84vh);
      display: flex;
      flex-direction: column;
      border-radius: 18px;
      background: rgba(30, 29, 40, 0.94);
      border: 1px solid rgba(255, 255, 255, 0.14);
      box-shadow: 0 28px 70px rgba(0, 0, 0, 0.62), inset 0 0.5px 0 rgba(255, 255, 255, 0.18);
      backdrop-filter: blur(36px) saturate(180%);
      -webkit-backdrop-filter: blur(36px) saturate(180%);
      color: #f3f4f6;
      overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", sans-serif;
    }
    .fnos-ver-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      padding: 16px 18px 12px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    }
    .fnos-ver-title {
      font-size: 16px;
      font-weight: 700;
      line-height: 1.3;
      color: #ffffff;
    }
    .fnos-ver-sub {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.55);
      margin-top: 3px;
    }
    .fnos-ver-close {
      appearance: none;
      width: 28px;
      height: 28px;
      border-radius: 50%;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.07);
      color: rgba(255, 255, 255, 0.8);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 15px;
      flex-shrink: 0;
    }
    .fnos-ver-close:hover { background: rgba(255, 255, 255, 0.15); color: #fff; }
    .fnos-ver-qbar {
      display: flex;
      gap: 8px;
      padding: 10px 18px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    }
    .fnos-ver-qinput {
      flex: 1;
      height: 34px;
      padding: 0 12px;
      border-radius: 999px;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.06);
      color: #ffffff;
      font-size: 13px;
      outline: none;
    }
    .fnos-ver-qinput:focus { border-color: rgba(250, 45, 72, 0.65); }
    .fnos-ver-body {
      flex: 1;
      overflow-y: auto;
      padding: 12px 16px 16px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .fnos-ver-item {
      display: flex;
      align-items: center;
      gap: 11px;
      padding: 9px 11px;
      border-radius: 12px;
      background: rgba(255, 255, 255, 0.045);
      border: 1px solid rgba(255, 255, 255, 0.08);
      transition: background 0.14s ease, border-color 0.14s ease;
    }
    .fnos-ver-item:hover {
      background: rgba(255, 255, 255, 0.08);
      border-color: rgba(255, 255, 255, 0.15);
    }
    .fnos-ver-item-meta {
      flex: 1;
      min-width: 0;
    }
    .fnos-ver-item-name {
      font-size: 13px;
      font-weight: 600;
      color: #fff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-ver-item-sub {
      font-size: 11.5px;
      color: rgba(255, 255, 255, 0.56);
      margin-top: 2px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-ver-item-tags {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      margin-top: 5px;
    }
    .fnos-ver-item-acts {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }

    /* Apple Music Animated Shimmer Skeletons (Zero Ugly Text Boxes) */
    @keyframes fnos-shimmer {
      0% { background-position: -220% 0; }
      100% { background-position: 220% 0; }
    }
    .fnos-skel {
      border-radius: 10px;
      background: linear-gradient(90deg, rgba(255,255,255,0.04) 25%, rgba(255,255,255,0.1) 50%, rgba(255,255,255,0.04) 75%);
      background-size: 220% 100%;
      animation: fnos-shimmer 1.45s cubic-bezier(0.4, 0, 0.2, 1) infinite;
    }
    .fnos-skel-hero {
      display: flex; align-items: center; gap: 20px; padding: 18px;
      border-radius: 18px; background: rgba(255,255,255,0.03);
      border: 1px solid rgba(255,255,255,0.06);
    }
    .fnos-skel-row {
      display: flex; align-items: center; gap: 12px; padding: 9px 12px;
      border-radius: 12px; background: rgba(255,255,255,0.025);
    }
    .fnos-err-pill {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 16px 20px; border-radius: 16px;
      background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.08);
    }
    .fnos-detail-art.is-circle { border-radius: 50%; }

    /* Apple WebKit Liquid Glass Fallback for Safari (macOS & iOS) */
    @supports (-webkit-backdrop-filter: blur(1px)) {
      .music-player-glass,
      .music-app-sidebar,
      .fnos-search-pill,
      .fnos-dir-pill,
      .fnos-m-tabs,
      .fnos-ap-pop {
        -webkit-backdrop-filter: blur(28px) saturate(185%) !important;
        backdrop-filter: blur(28px) saturate(185%) !important;
        box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.2), 0 10px 32px rgba(0, 0, 0, 0.38) !important;
      }
      body:not([theme-mode="light"]) .music-player-glass {
        background: rgba(30, 28, 42, 0.62) !important;
        border-color: rgba(255, 255, 255, 0.18) !important;
      }
      body[theme-mode="light"] .music-player-glass {
        background: rgba(255, 255, 255, 0.74) !important;
        border-color: rgba(255, 255, 255, 0.92) !important;
        box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.96), 0 10px 28px rgba(15, 23, 42, 0.12) !important;
      }
      body[theme-mode="light"] .music-app-sidebar,
      body[theme-mode="light"] .fnos-search-pill,
      body[theme-mode="light"] .fnos-dir-pill,
      body[theme-mode="light"] .fnos-m-tabs,
      body[theme-mode="light"] .fnos-ap-pop {
        box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.92), 0 10px 28px rgba(15, 23, 42, 0.08) !important;
      }
    }

    @media (max-width: 960px) {
      .fnos-chart-featured-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
      .fnos-compare-grid { grid-template-columns: 1fr; }
    }
    @media (max-width: 767px) {
      /* Compact native sidebar & topbar on iPhone so mainPane gets maximum width */
      .music-app-sidebar {
        width: 48px !important;
        margin: 8px 0 8px 8px !important;
        border-radius: 16px !important;
      }
      .music-app-sidebar > div {
        padding-left: 4px !important;
        padding-right: 4px !important;
      }
      .music-app-topbar-controls > div {
        padding-left: 10px !important;
        padding-right: 10px !important;
        gap: 6px !important;
      }

      /* Mobile Player Bar: override hardcoded inline 576px/200px/320px/208px widths! */
      div.pointer-events-none.absolute.inset-x-0.bottom-0:has(.music-player-glass) {
        padding: 0 8px 10px 8px !important;
      }
      div.pointer-events-auto.max-w-screen-md:has(.music-player-glass) {
        max-width: 100% !important;
        width: 100% !important;
      }
      .music-player-glass {
        width: 100% !important;
        min-width: 0 !important;
        max-width: 100% !important;
        height: 60px !important;
        padding: 0 8px !important;
        gap: 6px !important;
        justify-content: space-between !important;
        border-radius: 32px !important;
      }
      .music-player-glass > div.h-12.shrink-0 {
        width: auto !important;
        height: 40px !important;
        gap: 0 !important;
      }
      .music-player-glass > div.h-12.shrink-0 > button {
        width: 34px !important;
        height: 34px !important;
      }
      .music-player-glass > div.h-12.shrink-0 > button:first-child {
        display: none !important;
      }
      .music-player-glass > div:has(.music-player-track-entry) {
        width: auto !important;
        flex: 1 1 0% !important;
        min-width: 0 !important;
      }
      .music-player-glass .music-player-track-entry,
      .music-player-glass .music-player-readable-text {
        max-width: 100% !important;
        width: 100% !important;
        min-width: 0 !important;
      }
      .music-player-glass > div.h-10.shrink-0 {
        width: auto !important;
        min-width: 0 !important;
        gap: 0 !important;
      }
      .music-player-glass > div.h-10.shrink-0 > div:first-child > div:nth-child(1),
      .music-player-glass > div.h-10.shrink-0 > div:first-child > div:nth-child(3) {
        display: none !important;
      }
      .music-player-glass > div.h-10.shrink-0 button {
        width: 34px !important;
        height: 34px !important;
      }
      .music-player-glass > div.h-10.shrink-0 > div.relative.h-10.w-10.shrink-0 {
        width: 34px !important;
        height: 34px !important;
      }
      #fnos-quality-pill { display: none !important; }
      .fnos-ap-pop {
        left: 12px !important;
        right: 12px !important;
        width: auto !important;
      }

      /* Mobile Discover & Organizer Pages */
      #fnos-ext-page {
        padding: 12px 10px 92px 10px;
        overflow-x: hidden;
      }
      .fnos-pg-inner { gap: 18px; }
      .fnos-pg-topbar, .fnos-discover-bar {
        padding-right: 0;
        gap: 6px;
      }
      .fnos-discover-bar { flex-wrap: nowrap; }
      .fnos-search-pill {
        min-width: 0;
        max-width: 100%;
        height: 38px;
        padding: 0 4px 0 11px;
      }
      .fnos-search-input { font-size: 13px; min-width: 60px; }
      .fnos-search-go { width: 30px; height: 30px; }
      .fnos-src-wrap, .fnos-src-inline { display: none; }
      .fnos-dir-pill {
        height: 38px;
        padding: 0 9px;
        max-width: 88px;
        font-size: 11px;
      }
      .fnos-dir-popover {
        left: auto;
        right: 0;
        width: min(280px, calc(100vw - 24px));
      }
      .fnos-chart-featured-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 10px;
      }
      .fnos-chart-title-overlay { font-size: 13.5px; }
      .fnos-chart-line { font-size: 11px; }
      .fnos-grid-albums {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 12px 10px;
      }
      .fnos-grid-artists {
        grid-template-columns: repeat(3, minmax(0, 1fr));
        gap: 10px 6px;
      }
      .fnos-detail-hero {
        flex-direction: row;
        align-items: center;
        gap: 12px;
        padding: 12px;
      }
      .fnos-detail-art { width: 72px; height: 72px; }
      .fnos-m-track { flex-wrap: wrap; gap: 8px; }
      .fnos-result-actions { flex-basis: 100%; }
      .fnos-sec-title { font-size: 15.5px; }
      .fnos-m-tabs { height: 38px; }
      .fnos-m-tab { height: 30px; padding: 0 10px; font-size: 12px; }
    }

    /* Apple Music style jump link on native local artist detail page */
    .fnos-artist-apple-wrap {
      margin-top: 12px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .fnos-artist-apple-link {
      appearance: none;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px 6px 10px;
      border-radius: 999px;
      border: 1px solid rgba(250, 45, 72, 0.28);
      background: rgba(250, 45, 72, 0.1);
      color: #ff5270;
      font-size: 12.5px;
      font-weight: 600;
      line-height: 1.25;
      letter-spacing: -0.01em;
      cursor: pointer;
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease, transform 0.14s ease;
    }
    .fnos-artist-apple-link:hover {
      background: rgba(250, 45, 72, 0.18);
      border-color: rgba(250, 45, 72, 0.5);
      color: #ff748c;
      transform: translateY(-0.5px);
    }
    .fnos-artist-apple-link:active {
      transform: translateY(0);
    }

    /* Apple Music Artist / Playlist Detail View */
    .fnos-am-back {
      appearance: none;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 4px 10px 4px 6px;
      border-radius: 999px;
      border: none;
      background: transparent;
      color: rgba(255, 255, 255, 0.68);
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      width: fit-content;
      transition: background 0.14s ease, color 0.14s ease;
    }
    .fnos-am-back:hover {
      background: rgba(255, 255, 255, 0.08);
      color: #fff;
    }
    .fnos-am-hero {
      display: flex;
      align-items: center;
      gap: 26px;
      padding: 6px 2px 10px;
    }
    .fnos-am-art {
      width: 168px;
      height: 168px;
      border-radius: 14px;
      object-fit: cover;
      flex-shrink: 0;
      box-shadow: 0 18px 42px rgba(0, 0, 0, 0.48), 0 0 0 1px rgba(255, 255, 255, 0.08);
      background: rgba(255, 255, 255, 0.05);
    }
    .fnos-am-art.circle {
      border-radius: 50%;
    }
    .fnos-am-hero-body {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .fnos-am-title {
      font-size: 34px;
      font-weight: 700;
      line-height: 1.15;
      letter-spacing: -0.025em;
      color: #fff;
      overflow-wrap: anywhere;
    }
    .fnos-am-sub {
      font-size: 13px;
      color: rgba(255, 255, 255, 0.52);
      line-height: 1.4;
    }
    .fnos-am-actions {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 10px;
      position: relative;
    }
    .fnos-am-play-btn {
      appearance: none;
      height: 36px;
      padding: 0 22px;
      border-radius: 999px;
      border: none;
      background: #fa2d48;
      color: #fff;
      font-size: 13.5px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      cursor: pointer;
      box-shadow: 0 6px 18px rgba(250, 45, 72, 0.28);
      transition: background 0.14s ease, transform 0.12s ease;
    }
    .fnos-am-play-btn:hover { background: #ff3b56; }
    .fnos-am-play-btn:active { transform: scale(0.98); }
    .fnos-am-sec-btn {
      appearance: none;
      height: 36px;
      padding: 0 18px;
      border-radius: 999px;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.08);
      color: #fff;
      font-size: 13.5px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      cursor: pointer;
      transition: background 0.14s ease, border-color 0.14s ease, transform 0.12s ease;
    }
    .fnos-am-sec-btn:hover {
      background: rgba(255, 255, 255, 0.14);
      border-color: rgba(255, 255, 255, 0.2);
    }
    .fnos-am-sec-btn:active { transform: scale(0.98); }
    .fnos-am-icon-pill {
      appearance: none;
      width: 36px;
      height: 36px;
      border-radius: 50%;
      border: 1px solid rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.08);
      color: rgba(255, 255, 255, 0.88);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: background 0.14s ease;
    }
    .fnos-am-icon-pill:hover { background: rgba(255, 255, 255, 0.15); color: #fff; }
    .fnos-am-sec-hdr {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      padding: 8px 4px 4px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    }
    .fnos-am-sec-hdr h3 {
      margin: 0;
      font-size: 16px;
      font-weight: 700;
      color: #fff;
      letter-spacing: -0.01em;
    }
    .fnos-am-sec-hdr span {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.42);
    }
    .fnos-am-list {
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .fnos-am-row {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 7px 10px;
      border-radius: 10px;
      cursor: pointer;
      transition: background 0.12s ease;
      position: relative;
      user-select: none;
    }
    .fnos-am-row:hover {
      background: rgba(255, 255, 255, 0.065);
    }
    .fnos-am-row.playing {
      background: rgba(250, 45, 72, 0.11);
    }
    .fnos-am-rank {
      min-width: 28px;
      text-align: center;
      font-size: 12.5px;
      font-variant-numeric: tabular-nums;
      color: rgba(255, 255, 255, 0.42);
      flex-shrink: 0;
    }
    .fnos-am-pager {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      margin-top: 8px;
      padding: 14px 4px 4px;
      border-top: 1px solid rgba(255, 255, 255, 0.06);
    }
    .fnos-am-pager-info {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.48);
      font-variant-numeric: tabular-nums;
    }
    .fnos-am-pager-btns {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }
    .fnos-am-page-btn {
      appearance: none;
      height: 30px;
      min-width: 30px;
      padding: 0 11px;
      border-radius: 999px;
      border: 1px solid rgba(255, 255, 255, 0.1);
      background: rgba(255, 255, 255, 0.06);
      color: rgba(255, 255, 255, 0.84);
      font-size: 12.5px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease, transform 0.1s ease;
    }
    .fnos-am-page-btn:hover:not(:disabled) {
      background: rgba(255, 255, 255, 0.13);
      color: #fff;
    }
    .fnos-am-page-btn:active:not(:disabled) {
      transform: scale(0.96);
    }
    .fnos-am-page-btn.active {
      background: #fa2d48;
      border-color: #fa2d48;
      color: #fff;
      font-weight: 600;
    }
    .fnos-am-page-btn:disabled {
      opacity: 0.36;
      cursor: not-allowed;
    }
    .fnos-am-page-ellipsis {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.35);
      padding: 0 3px;
      user-select: none;
    }
    .fnos-am-row.playing .fnos-am-rank {
      color: #fa2d48;
      font-weight: 700;
    }
    .fnos-am-thumb {
      position: relative;
      width: 44px;
      height: 44px;
      border-radius: 8px;
      overflow: hidden;
      flex-shrink: 0;
      background: rgba(255, 255, 255, 0.06);
    }
    .fnos-am-thumb img, .fnos-am-thumb .fnos-m-cover {
      width: 44px;
      height: 44px;
      border-radius: 8px;
      display: block;
      object-fit: cover;
    }
    .fnos-am-thumb-play {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: rgba(0, 0, 0, 0.46);
      color: #fff;
      opacity: 0;
      transition: opacity 0.12s ease;
    }
    .fnos-am-row:hover .fnos-am-thumb-play,
    .fnos-am-row.playing .fnos-am-thumb-play {
      opacity: 1;
    }
    .fnos-am-info {
      flex: 1;
      min-width: 0;
    }
    .fnos-am-name {
      font-size: 14px;
      font-weight: 500;
      color: rgba(255, 255, 255, 0.94);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-am-row.playing .fnos-am-name {
      color: #ff4d6a;
      font-weight: 600;
    }
    .fnos-am-meta {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.48);
      margin-top: 2px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .fnos-am-dur {
      font-size: 12px;
      color: rgba(255, 255, 255, 0.4);
      font-variant-numeric: tabular-nums;
      flex-shrink: 0;
      min-width: 38px;
      text-align: right;
    }
    .fnos-am-row-actions {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-shrink: 0;
    }
    .fnos-am-icon-btn {
      appearance: none;
      width: 30px;
      height: 30px;
      border-radius: 50%;
      border: none;
      background: transparent;
      color: rgba(255, 255, 255, 0.56);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: background 0.12s ease, color 0.12s ease;
    }
    .fnos-am-icon-btn:hover {
      background: rgba(255, 255, 255, 0.1);
      color: #fff;
    }
    .fnos-am-icon-btn.in-lib {
      color: rgba(52, 211, 153, 0.72);
    }
    .fnos-am-icon-btn:disabled {
      opacity: 0.45;
      cursor: default;
    }
    .fnos-am-menu {
      position: fixed;
      z-index: 2147483000;
      min-width: 196px;
      padding: 6px;
      border-radius: 13px;
      background: rgba(34, 33, 44, 0.94);
      backdrop-filter: blur(28px) saturate(180%);
      -webkit-backdrop-filter: blur(28px) saturate(180%);
      border: 1px solid rgba(255, 255, 255, 0.14);
      box-shadow: 0 18px 46px rgba(0, 0, 0, 0.55);
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .fnos-am-menu-item {
      appearance: none;
      width: 100%;
      border: none;
      background: transparent;
      color: rgba(255, 255, 255, 0.9);
      font: inherit;
      font-size: 13px;
      font-weight: 500;
      text-align: left;
      padding: 8px 10px;
      border-radius: 8px;
      display: flex;
      align-items: center;
      gap: 9px;
      cursor: pointer;
      transition: background 0.12s ease;
    }
    .fnos-am-menu-item:hover {
      background: rgba(255, 255, 255, 0.1);
    }
    @media (max-width: 700px) {
      .fnos-am-hero {
        gap: 16px;
      }
      .fnos-am-art {
        width: 104px;
        height: 104px;
      }
      .fnos-am-title {
        font-size: 23px;
      }
      .fnos-am-dur {
        display: none;
      }
    }

    /* Light-mode adaptation & WebKit Liquid Glass polish */
    [data-liquid-glass] {
      transform: translateZ(0);
    }
    :root {
      --fnos-txt-0: #f3f4f6;
      --fnos-txt-1: #d1d5db;
      --fnos-txt-2: #9ca3af;
      --fnos-txt-muted: rgba(255, 255, 255, 0.52);
      --fnos-border-soft: rgba(255, 255, 255, 0.08);
      --fnos-amber-txt: #fcd34d;
      --fnos-green-txt: #34d399;
      --fnos-green-bright: #6ee7b7;
      --fnos-red-txt: #fca5a5;
    }
    body[theme-mode="light"] {
      --fnos-txt-0: #111827;
      --fnos-txt-1: #374151;
      --fnos-txt-2: #6b7280;
      --fnos-txt-muted: rgba(17, 24, 39, 0.54);
      --fnos-border-soft: rgba(17, 24, 39, 0.1);
      --fnos-amber-txt: #b45309;
      --fnos-green-txt: #047857;
      --fnos-green-bright: #059669;
      --fnos-red-txt: #dc2626;
    }

    /* Official Home sections & scroll arrows in Light Mode */
    body[theme-mode="light"] h2.text-white {
      color: var(--semi-color-text-0, #121214) !important;
    }
    body[theme-mode="light"] button.bg-white\/15.text-white\/80 {
      background: rgba(18, 18, 20, 0.08) !important;
      color: rgba(18, 18, 20, 0.72) !important;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12) !important;
    }
    body[theme-mode="light"] button.bg-white\/15.text-white\/80:hover {
      background: rgba(18, 18, 20, 0.14) !important;
      color: #121214 !important;
    }

    /* Official Now Playing / Lyrics Overlay in Light Mode */
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="player"] {
      background: #f5f4f9 !important;
      --semi-color-white-1: rgba(18, 18, 20, 0.06);
      --semi-color-white-2: rgba(18, 18, 20, 0.12);
      --semi-color-white-5: rgba(18, 18, 20, 0.45);
      --semi-color-white-6: rgba(18, 18, 20, 0.66);
      --semi-color-white-8: rgba(18, 18, 20, 0.88);
      --semi-color-white: #121214;
      --semi-color-progress-bar-bg: rgba(18, 18, 20, 0.12);
    }
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="player"] .bg-\[\#0a080f\] {
      background: linear-gradient(160deg, #ffffff 0%, #f4f3f9 52%, #eae8f3 100%) !important;
    }
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="player"] .music-player-now-playing-ambient-stack {
      opacity: 0.32 !important;
      filter: saturate(1.2) brightness(1.38) !important;
    }
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="player"] .music-player-now-playing-ambient-base {
      background-image:
        radial-gradient(150% 126% at 6% 4%, var(--music-player-ambient-primary, #e2dfef) 0%, transparent 72%),
        radial-gradient(148% 122% at 94% 8%, var(--music-player-ambient-secondary, #dad6eb) 0%, transparent 74%),
        linear-gradient(132deg, rgba(255, 255, 255, 0.86) 0%, #f5f4f9 48%, rgba(255, 255, 255, 0.84) 100%) !important;
    }
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="player"] [style*="rgba(0, 0, 0, 0.4)"] {
      background: rgba(255, 255, 255, 0.68) !important;
    }
    body[theme-mode="light"] [data-now-playing-shell][data-now-playing-presentation="cinema"] {
      --semi-color-text-0: #ffffff;
      --semi-color-text-1: rgba(255, 255, 255, 0.84);
      --semi-color-text-2: rgba(255, 255, 255, 0.64);
      --semi-color-white-1: rgba(255, 255, 255, 0.12);
      --semi-color-white-2: rgba(255, 255, 255, 0.22);
      --semi-color-white-6: rgba(255, 255, 255, 0.72);
      --semi-color-white-8: rgba(255, 255, 255, 0.9);
      --semi-color-white: #ffffff;
    }

    /* Extension Pages (#fnos-ext-page: Discover, Organize, Compare) & AirPlay Popover */
    body[theme-mode="light"] #fnos-ext-page {
      background:
        radial-gradient(640px circle at 12% -6%, rgba(250, 45, 72, 0.045), transparent 65%),
        radial-gradient(520px circle at 88% 8%, rgba(99, 102, 241, 0.035), transparent 60%),
        linear-gradient(180deg, #ffffff 0%, #f6f6f9 100%);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-m-tab.active {
      background: #ffffff;
      color: #1d1d1f;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.09), 0 0 0 0.5px rgba(0, 0, 0, 0.06);
    }
    body[theme-mode="light"] .fnos-tab-cnt {
      background: rgba(245, 158, 11, 0.16);
      color: #b45309;
    }
    body[theme-mode="light"] .fnos-ap-pop,
    body[theme-mode="light"] .fnos-am-menu,
    body[theme-mode="light"] .fnos-err-pill {
      background: var(--am-pop-bg);
      border-color: var(--am-pop-border);
      color: #1d1d1f;
      box-shadow: var(--am-pop-shadow);
    }
    body[theme-mode="light"] .fnos-m-card {
      box-shadow: 0 4px 18px rgba(15, 23, 42, 0.045);
    }
    body[theme-mode="light"] .fnos-am-row:hover,
    body[theme-mode="light"] .fnos-ap-row:hover,
    body[theme-mode="light"] .fnos-ap-row.selected {
      background: rgba(120, 120, 128, 0.08);
    }
    body[theme-mode="light"] .fnos-am-title,
    body[theme-mode="light"] .fnos-sec-title,
    body[theme-mode="light"] .fnos-am-name,
    body[theme-mode="light"] .fnos-album-name,
    body[theme-mode="light"] .fnos-artist-name,
    body[theme-mode="light"] .fnos-am-sec-hdr h3,
    body[theme-mode="light"] .fnos-pg-title,
    body[theme-mode="light"] .fnos-ap-group-status,
    body[theme-mode="light"] .fnos-ap-name,
    body[theme-mode="light"] .fnos-ap-dev-name {
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-sub,
    body[theme-mode="light"] .fnos-am-meta,
    body[theme-mode="light"] .fnos-am-dur,
    body[theme-mode="light"] .fnos-am-rank,
    body[theme-mode="light"] .fnos-ap-group-dev,
    body[theme-mode="light"] .fnos-ap-group-sub,
    body[theme-mode="light"] .fnos-ap-vol-ico,
    body[theme-mode="light"] .fnos-ap-vol-pct,
    body[theme-mode="light"] .fnos-ap-sync-row,
    body[theme-mode="light"] .fnos-am-sec-hdr span,
    body[theme-mode="light"] .fnos-am-back {
      color: rgba(29, 29, 31, 0.58);
    }
    body[theme-mode="light"] .fnos-am-back:hover {
      background: rgba(120, 120, 128, 0.1);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-sec-hdr {
      border-bottom-color: rgba(17, 24, 39, 0.08);
    }
    body[theme-mode="light"] .fnos-am-pager {
      border-top-color: rgba(17, 24, 39, 0.08);
    }
    body[theme-mode="light"] .fnos-am-pager-info,
    body[theme-mode="light"] .fnos-am-page-ellipsis {
      color: rgba(29, 29, 31, 0.55);
    }
    body[theme-mode="light"] .fnos-am-page-btn {
      background: rgba(120, 120, 128, 0.08);
      border-color: rgba(17, 24, 39, 0.09);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-page-btn:hover:not(:disabled) {
      background: rgba(120, 120, 128, 0.16);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-page-btn.active {
      background: #fa2d48;
      border-color: #fa2d48;
      color: #fff;
    }
    body[theme-mode="light"] .fnos-ap-divider,
    body[theme-mode="light"] .fnos-ap-sync-hdr {
      border-color: rgba(17, 24, 39, 0.09);
      background-color: transparent;
    }
    body[theme-mode="light"] .fnos-ap-divider {
      background: rgba(17, 24, 39, 0.09);
    }
    body[theme-mode="light"] .fnos-ap-ico {
      color: rgba(29, 29, 31, 0.55);
    }
    body[theme-mode="light"] .fnos-ap-row.selected .fnos-ap-ico {
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ap-check {
      border-color: rgba(29, 29, 31, 0.25);
    }
    body[theme-mode="light"] .fnos-ap-row.locked .fnos-ap-check {
      background: rgba(29, 29, 31, 0.14);
      color: rgba(29, 29, 31, 0.72);
    }
    body[theme-mode="light"] .fnos-ap-vol {
      background: linear-gradient(to right, #1d1d1f 0%, #1d1d1f var(--val, 50%), rgba(29, 29, 31, 0.14) var(--val, 50%), rgba(29, 29, 31, 0.14) 100%);
    }
    body[theme-mode="light"] .fnos-ap-group-art,
    body[theme-mode="light"] .fnos-ap-sync-btn,
    body[theme-mode="light"] .fnos-ap-step {
      background: rgba(120, 120, 128, 0.08);
      border-color: rgba(17, 24, 39, 0.09);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ap-sync-panel {
      background: rgba(120, 120, 128, 0.05);
    }
    body[theme-mode="light"] .fnos-skel {
      background: linear-gradient(90deg, rgba(17,24,39,0.04) 25%, rgba(17,24,39,0.08) 50%, rgba(17,24,39,0.04) 75%);
    }
    body[theme-mode="light"] .fnos-skel-hero,
    body[theme-mode="light"] .fnos-skel-row {
      background: rgba(17, 24, 39, 0.03);
      border-color: rgba(17, 24, 39, 0.06);
    }
    body[theme-mode="light"] .fnos-am-sec-btn,
    body[theme-mode="light"] .fnos-am-icon-pill,
    body[theme-mode="light"] .fnos-am-icon-btn,
    body[theme-mode="light"] .fnos-pl-dl-btn {
      background: rgba(120, 120, 128, 0.08);
      border-color: rgba(17, 24, 39, 0.08);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-sec-btn:hover,
    body[theme-mode="light"] .fnos-am-icon-pill:hover,
    body[theme-mode="light"] .fnos-am-icon-btn:hover {
      background: rgba(120, 120, 128, 0.15);
    }
    body[theme-mode="light"] .fnos-am-icon-btn {
      background: transparent;
      border-color: transparent;
      color: rgba(29, 29, 31, 0.56);
    }
    body[theme-mode="light"] .fnos-am-icon-btn.in-lib {
      color: #047857;
    }
    body[theme-mode="light"] .fnos-am-menu-item {
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-am-menu-item:hover {
      background: rgba(120, 120, 128, 0.1);
    }
    body[theme-mode="light"] .fnos-am-play-btn {
      background: #fa2d48;
      border-color: #fa2d48;
      color: #ffffff;
    }
    body[theme-mode="light"] .fnos-pl-dl-all-btn {
      background: rgba(250, 45, 72, 0.09);
      border-color: rgba(250, 45, 72, 0.32);
      color: #e11d48;
    }
    body[theme-mode="light"] .fnos-ver-btn {
      background: rgba(120, 120, 128, 0.08);
      border-color: rgba(17, 24, 39, 0.1);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ver-btn:hover,
    body[theme-mode="light"] .fnos-ver-btn.has-custom {
      background: rgba(250, 45, 72, 0.1);
      border-color: rgba(250, 45, 72, 0.36);
      color: #d60027;
    }
    body[theme-mode="light"] .fnos-ver-backdrop {
      background: rgba(15, 23, 42, 0.24);
    }
    body[theme-mode="light"] .fnos-ver-modal {
      background: rgba(255, 255, 255, 0.94);
      border-color: rgba(17, 24, 39, 0.1);
      color: #1d1d1f;
      box-shadow: 0 24px 64px rgba(15, 23, 42, 0.2), inset 0 0.5px 0 rgba(255, 255, 255, 0.95);
    }
    body[theme-mode="light"] .fnos-ver-head,
    body[theme-mode="light"] .fnos-ver-qbar {
      border-color: rgba(17, 24, 39, 0.08);
    }
    body[theme-mode="light"] .fnos-ver-title,
    body[theme-mode="light"] .fnos-ver-item-name {
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ver-sub,
    body[theme-mode="light"] .fnos-ver-item-sub {
      color: rgba(29, 29, 31, 0.58);
    }
    body[theme-mode="light"] .fnos-ver-close {
      background: rgba(120, 120, 128, 0.09);
      border-color: rgba(17, 24, 39, 0.09);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ver-close:hover {
      background: rgba(120, 120, 128, 0.16);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ver-qinput {
      background: rgba(120, 120, 128, 0.08);
      border-color: rgba(17, 24, 39, 0.1);
      color: #1d1d1f;
    }
    body[theme-mode="light"] .fnos-ver-item {
      background: rgba(120, 120, 128, 0.05);
      border-color: rgba(17, 24, 39, 0.08);
    }
    body[theme-mode="light"] .fnos-ver-item:hover {
      background: rgba(120, 120, 128, 0.1);
      border-color: rgba(17, 24, 39, 0.13);
    }
    body[theme-mode="light"] .fnos-pl-dl-all-btn:hover:not(:disabled) {
      background: #fa2d48;
      border-color: #fa2d48;
      color: #ffffff;
    }
    body[theme-mode="light"] .fnos-chip.active {
      background: rgba(250, 45, 72, 0.12);
      border-color: rgba(250, 45, 72, 0.38);
      color: #e11d48;
    }
    body[theme-mode="light"] .fnos-m-tag.info {
      background: rgba(2, 132, 199, 0.11);
      color: #0369a1;
      border-color: rgba(2, 132, 199, 0.25);
    }
    body[theme-mode="light"] .fnos-m-toast {
      background: rgba(255, 255, 255, 0.96);
      color: #065f46;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12);
    }
    body[theme-mode="light"] .fnos-m-toast.err {
      color: #b91c1c;
    }
    body[theme-mode="light"] #fnos-quality-pill {
      color: #374151;
      border-color: rgba(17, 24, 39, 0.16);
      background: rgba(17, 24, 39, 0.05);
    }
    body[theme-mode="light"] #fnos-quality-pill:hover {
      background: rgba(17, 24, 39, 0.1);
      color: #111827;
    }
    body[theme-mode="light"] #fnos-quality-pill.hires {
      border-color: rgba(180, 83, 9, 0.38);
      color: #b45309;
      background: rgba(245, 158, 11, 0.12);
    }
    body[theme-mode="light"] #fnos-quality-pill.lossless {
      border-color: rgba(17, 24, 39, 0.2);
      color: #1f2937;
    }
  `;
  document.head.appendChild(style);

  // ---- Track Interception & AirPlay Relay ----
  function extractGuidFromUrl(url) {
    if (!url) return null;
    const raw = String(url);
    const m1 = raw.match(/\/track\/stream\?[^#]*\bguid=([^&]+)/);
    if (m1) return decodeURIComponent(m1[1]);
    const m2 = raw.match(/\/track\/hls\/([^/]+)\//);
    if (m2) return decodeURIComponent(m2[1]);
    const m3 = raw.match(/\/api\/stream\/(?:unified|hls)\?[^#]*\bfileId=([^&]+)/);
    if (m3) return decodeURIComponent(m3[1]);
    return null;
  }

  function formatQualityText(info) {
    if (!info) return null;
    const srKhz = info.sr ? (info.sr / 1000).toFixed(info.sr % 1000 === 0 ? 0 : 1) : "";
    if (info.hires) return { text: `Hi-Res ${info.bd || 24}/${srKhz}`, cls: "hires" };
    if (info.lossless) return { text: `${(info.suffix || "FLAC").toUpperCase()} ${info.bd || 16}/${srKhz}`, cls: "lossless" };
    return { text: `${(info.suffix || "").toUpperCase()} ${info.br ? Math.round(info.br / 1000) + "k" : ""}`.trim(), cls: "lossy" };
  }

  function updateQualityPill() {
    const pill = document.getElementById("fnos-quality-pill");
    if (!pill) return;
    const info = currentGuid ? qualityMap[currentGuid] : null;
    const fmt = formatQualityText(info);
    if (!fmt) {
      pill.style.display = "none";
      return;
    }
    pill.style.display = "inline-flex";
    pill.className = fmt.cls;
    pill.textContent = fmt.text;
    pill.title = `${fmt.text} · 点击进入原版比对与相似音乐`;
  }

  function getTrimPlayerStore() {
    const player = document.querySelector(".music-player-glass") || document.querySelector(VOLUME_TRIGGER);
    if (!player) return null;
    const key = Object.getOwnPropertyNames(player).find((name) => name.startsWith("__reactFiber$"));
    const fiber = key ? player[key] : null;
    for (let node = fiber; node; node = node.return) {
      // The native PlayerProvider supplies the live store as its context value.
      for (const props of [node.memoizedProps, node.pendingProps, node.alternate?.memoizedProps]) {
        const store = props?.value;
        if (typeof store?.getState === "function" && typeof store.getState()?.addAndPlayTrack === "function") {
          return store;
        }
      }
    }
    return null;
  }

  function getMacAudioState() {
    const a = window.__fnosMacAudio;
    return (a && a.ok && typeof a === "object") ? a : null;
  }

  function getMacDefaultOutput() {
    const a = getMacAudioState();
    return a?.defaultOutput && typeof a.defaultOutput === "object" ? a.defaultOutput : null;
  }

  function getMacTransportIconSvg(transport, name) {
    const t = String(transport || "");
    const n = String(name || "");
    if (t === "bluetooth" || /bose|airpods|headphone|beats|sony|qc|jabra/i.test(n)) return SVG_HEADPHONES;
    if (t === "display") return SVG_DISPLAY;
    if (t === "usb") return SVG_USB;
    return SVG_LAPTOP;
  }

  // The bridge owns route selection. Never raise digital gain when hardware changes.
  let routeKey = "", requestedLevel = null, pendingUnmute = null;
  const muteMemory = new Map();
  function route() {
    const dev = getMacDefaultOutput();
    const hardware = Boolean(dev?.canSetVolume && Number.isFinite(dev.volume) && window.webkit?.messageHandlers?.fnosMacAudio);
    const key = (hardware ? "hw:" : "sw:") + (dev?.uid || "browser");
    return {dev, hardware, key};
  }
  function getLocalVolumePct() {
    const {dev, hardware, key} = route();
    const state = getTrimPlayerStore()?.getState();
    if (requestedLevel?.key === key && Date.now() - requestedLevel.at < 350) return requestedLevel.level;
    if (state?.isMuted || dev?.isMuted || state?.volume === 0) return 0;
    if (hardware) return dev.volume;
    return Math.round((state?.volume ?? currentAudioEl?.volume ?? 0.35) * 100);
  }
  function setLocalVolumePct(pct) {
    const level = Math.max(0, Math.min(100, Math.round(Number(pct))));
    if (!Number.isFinite(level) || routingAirPlay) return;
    const outputs = getExternalAirPlayOutputs().filter(o => o.selected);
    const bridge = outputs.find(o => o.is_mac_bridge);
    if (bridge) return queueAirPlayVolume(bridge, level);
    if (outputs.length) return;
    const {dev, hardware, key} = route();
    const state = getTrimPlayerStore()?.getState();
    if (hardware) {
      if ((state?.isMuted || state?.volume === 0) && level > 0) {
        // Do not unmute the software player before CoreAudio confirms the change.
        pendingUnmute = {key,level,until:Date.now()+1500};
      }
      requestedLevel = {key, level, at:Date.now()};
      window.webkit.messageHandlers.fnosMacAudio.postMessage({cmd:"setVolume", volume:level, uid:dev.uid});
      return;
    }
    try { localStorage.setItem(LS_LOCAL_VOL + ":" + key, String(level)); } catch {}
    if (typeof state?.setVolume === "function") state.setVolume(level / 100);
    else if (currentAudioEl) currentAudioEl.volume = level / 100;
  }
  function restoreLocalVolume() {
    const {dev, hardware, key} = route();
    if (key === routeKey || (!dev && window.webkit?.messageHandlers?.fnosMacAudio)) return;
    const state = getTrimPlayerStore()?.getState();
    if (!state && !currentAudioEl) return;
    routeKey = key;
    requestedLevel = null;
    if (hardware) return;
    let saved;
    try { saved = localStorage.getItem(LS_LOCAL_VOL + ":" + key); } catch {}
    const level = saved != null && Number.isFinite(+saved) ? Math.min(100, Math.max(0,+saved))
      : Math.min(dev ? 30 : 100, savedLocalVolPct ?? 100, Math.round((state?.volume ?? currentAudioEl?.volume ?? .3)*100));
    if (state?.isMuted) {
      if (state.setVolume && state.volume > level/100) state.setVolume(0);
      return;
    }
    if (state?.setVolume) state.setVolume(level / 100);
    else if (currentAudioEl) currentAudioEl.volume = level / 100;
  }
  function routeVolume(cmd, value) {
    if (routingAirPlay) return;
    const selected = getExternalAirPlayOutputs().filter(o => o.selected);
    const apply = (o,v) => {
      if (!Number.isFinite(v)) return;
      if (o) queueAirPlayVolume(o,Math.max(0,Math.min(100,Math.round(v))));
      else if (!selected.length) setLocalVolumePct(v);
    };
    if (cmd === "setVolume") return setLocalVolumePct(value);
    if (cmd === "setOutputVolume" || cmd === "setGroupVolumes") {
      for (const u of cmd === "setOutputVolume" ? [value] : (value || [])) {
        const o = selected.find(x => String(x.id) === String(u.id));
        if (o || u.kind === "local") apply(o,u.volume);
      }
      return;
    }
    const targets = selected.length ? selected : [null];
    const levels = targets.map(o => o ? Number(o.volume) : getLocalVolumePct());
    const ids = targets.map(o => o ? "out:" + o.id : route().key);
    if (cmd === "volUp" || cmd === "volDown") {
      targets.forEach((o,i) => apply(o,levels[i] + (cmd === "volUp" ? 5 : -5)));
      return;
    }
    if (levels.some(v => v > 0)) {
      muteMemory.clear();
      targets.forEach((o,i) => {muteMemory.set(ids[i], levels[i]); apply(o,0);});
    } else {
      targets.forEach((o,i) => apply(o,muteMemory.get(ids[i]) ?? (targets.length === 1 ? 20 : 0)));
      muteMemory.clear();
    }
  }
  window.__fnosBridge = Object.freeze({
    version: 1, store: getTrimPlayerStore, volume: routeVolume, localVolume: getLocalVolumePct,
    outputs: getExternalAirPlayOutputs, refresh: refreshAirPlayState,
    cancelPreview: () => ++playbackIntent,
    pause: () => { if (relayEnabled) { desiredPausedAt = Date.now(); ++relayRequest; return sendAirPlayPause(); } }
  });

  function getStreamStartOffsetSec(el) {
    try {
      const src = el?.currentSrc || el?.src || "";
      if (!src || src.startsWith("blob:")) return 0;
      const u = new URL(src, window.location.origin);
      const s = parseFloat(u.searchParams.get("start") || "0");
      return Number.isFinite(s) && s > 0 ? s : 0;
    } catch {
      return 0;
    }
  }

  function getEffectivePositionMs(el) {
    if (!el) return 0;
    const baseSec = getStreamStartOffsetSec(el);
    return Math.max(0, Math.floor((baseSec + (el.currentTime || 0)) * 1000));
  }

  function extractCleanMarqueeText(el) {
    if (!el) return "";
    let txt = "";
    const clone = el.cloneNode(true);
    clone.querySelector?.("#fnos-quality-pill")?.remove();
    const walker = document.createTreeWalker(clone, NodeFilter.SHOW_TEXT);
    const firstNonEmpty = [];
    let node;
    while ((node = walker.nextNode())) {
      const t = (node.textContent || "").trim();
      if (t) firstNonEmpty.push(t);
    }
    if (firstNonEmpty.length >= 2 && firstNonEmpty[0] === firstNonEmpty[1]) {
      txt = firstNonEmpty[0];
    } else if (firstNonEmpty.length >= 1) {
      // Marquee duplicates the visible text in a sibling wrapper; take first segment when repeated
      txt = firstNonEmpty.join("");
      const half = Math.floor(txt.length / 2);
      if (txt.length >= 2 && txt.length % 2 === 0 && txt.slice(0, half) === txt.slice(half)) {
        txt = txt.slice(0, half);
      } else if (clone.children?.length > 1) {
        const c0 = (clone.children[0]?.textContent || "").trim();
        if (c0) txt = c0;
      }
    }
    txt = txt.trim();
    const half = Math.floor(txt.length / 2);
    if (txt.length >= 2 && txt.length % 2 === 0 && txt.slice(0, half) === txt.slice(half)) {
      txt = txt.slice(0, half);
    }
    return txt;
  }

  function getCurrentTrackDisplay() {
    const store = getTrimPlayerStore();
    const st = store?.getState?.();
    const textCol = document.querySelector(".music-player-glass .music-player-readable-text");
    const domTitle = extractCleanMarqueeText(textCol?.children?.[0]);
    const domArtist = extractCleanMarqueeText(textCol?.children?.[1]);
    const domCover = document.querySelector(".music-player-glass .music-player-track-entry img")?.getAttribute("src") || "";

    const playing = relayEnabled
      ? Boolean(airplayState.player?.state === "play")
      : Boolean(currentAudioEl ? (!currentAudioEl.paused && !currentAudioEl.ended) : st?.isPlaying);

    const apNp = relayEnabled && airplayState.nowPlaying?.guid === currentGuid ? airplayState.nowPlaying : null;
    const title = st?.currentTrack?.title || apNp?.title || domTitle || "";
    const artist = st?.currentTrack?.artist || apNp?.artist || domArtist || "";
    const cover = st?.currentTrack?.coverUrl || domCover || apNp?.cover_url || "";
    return { playing, title, artist, cover };
  }

  function resolveActiveTrackGuid() {
    const storeGuid = String(getTrimPlayerStore()?.getState()?.currentTrack?.id || "").trim();
    const elGuid = currentAudioEl ? extractGuidFromUrl(currentAudioEl.currentSrc || currentAudioEl.src || "") : null;
    return elGuid || storeGuid || currentGuid || "";
  }

  function isBrowserPlaybackActive(expectedGuid = "") {
    const st = getTrimPlayerStore()?.getState?.();
    const storeGuid = String(st?.currentTrack?.id || "").trim();
    const elPlaying = Boolean(currentAudioEl && !currentAudioEl.paused && !currentAudioEl.ended);
    const elGuid = currentAudioEl ? (extractGuidFromUrl(currentAudioEl.currentSrc || currentAudioEl.src || "") || storeGuid || currentGuid) : "";
    if (elPlaying && (!expectedGuid || !elGuid || elGuid === expectedGuid)) return true;
    if (st?.isPlaying && (!expectedGuid || !storeGuid || storeGuid === expectedGuid)) return true;
    return false;
  }

  function isBrowserProgressing(expectedGuid = "") {
    const st = getTrimPlayerStore()?.getState?.();
    const storeGuid = String(st?.currentTrack?.id || "").trim();
    const elPlaying = Boolean(currentAudioEl && !currentAudioEl.paused && !currentAudioEl.ended);
    const elGuid = currentAudioEl ? (extractGuidFromUrl(currentAudioEl.currentSrc || currentAudioEl.src || "") || storeGuid || currentGuid) : "";
    if (elPlaying && (!expectedGuid || !elGuid || elGuid === expectedGuid)) return true;
    if (st?.isPlaying && !st?.isPlaybackBuffering && Number(st?.currentTime || 0) > 0.25 && (!expectedGuid || !storeGuid || storeGuid === expectedGuid)) {
      return true;
    }
    return false;
  }

  function sendAirPlayPause(updateState = true, opts = {}) {
    if (!opts.force && Date.now() - lastPauseSentAt < 250) return Promise.resolve();
    lastPauseSentAt = Date.now();
    const media = currentAudioEl;
    const position = media?.currentTime;
    const track = lastRelayedGuid;
    const requestAt = lastPauseSentAt;
    if (updateState && airplayState.player) airplayState.player.state = "pause";
    return api("/music/api/ext/airplay/cmd", { method: "POST", body: JSON.stringify({ cmd: "pause" }) })
      .then((r) => {
        if (!r?.player || lastPauseSentAt !== requestAt || isBrowserPlaybackActive()) return;
        airplayState.player = r.player;
        const ms = Number(r.player.item_progress_ms);
        const st = getTrimPlayerStore()?.getState?.();
        const intent = pausedMediaTrack;
        if (!intent || !relayEnabled || routingAirPlay ||
            !media || media !== currentAudioEl || !media.paused || media.seeking || pendingPausedSeek ||
            !st || st.isPlaying || st.playbackRequestToken !== intent.token ||
            track !== intent.id || track !== lastRelayedGuid || st.currentTrack?.id !== track ||
            r.player.state !== "pause" || !Number.isFinite(ms) || ms < 0 ||
            Math.abs(media.currentTime - position) > .25) return;
        syncPausedMedia(media, ms, st);
      })
      .catch(() => {});
  }

  function syncPausedMedia(media, ms, st) {
        const target = ms / 1000 - getStreamStartOffsetSec(media);
        if (target < 0 || Math.abs(target - media.currentTime) < .25) return;
        const correction = {target};
        isCalibratingSeek = correction;
        try { media.currentTime = target; st.setCurrentTime?.(ms / 1000); }
        finally { setTimeout(() => { if (isCalibratingSeek === correction) isCalibratingSeek = false; }, 1500); }
  }

  let stopSubscription;
  // A hidden WebView can defer React's media effect past a pause or a late play().
  let pausedMediaTrack = null;
  function enforceMediaPause() {
    const intent = pausedMediaTrack;
    const el = currentAudioEl;
    if (!intent || !el || el.paused || el.ended) return;
    const live = getTrimPlayerStore()?.getState?.();
    if (!live || live.isPlaying || live.playbackRequestToken !== intent.token ||
        String(live.currentTrack?.id || "").trim() !== intent.id) return;
    const sourceId = extractGuidFromUrl(el.currentSrc || el.src || "");
    if (sourceId && sourceId !== intent.id) return;
    origPause.call(el);
  }

  function ensureTrimStoreSubscription() {
    const store = getTrimPlayerStore();
    if (!store || store === boundTrimStore || typeof store.subscribe !== "function") return;
    stopSubscription?.();
    boundTrimStore = store;
    const initSt = store.getState?.() || {};
    prevStoreSnapshot = {
      isPlaying: Boolean(initSt.isPlaying),
      trackId: String(initSt.currentTrack?.id || "").trim(),
      currentTime: Number(initSt.currentTime || 0),
    };
    stopSubscription = store.subscribe((state, prevState) => {
      const prev = prevState || prevStoreSnapshot || {};
      const prevTrackId = String(prev?.currentTrack?.id || prev?.trackId || "").trim();
      const nextTrackId = String(state?.currentTrack?.id || "").trim();
      const nextPlaying = Boolean(state?.isPlaying);
      const prevPlaying = Boolean(prev?.isPlaying);
      prevStoreSnapshot = { isPlaying: nextPlaying, trackId: nextTrackId, currentTime: Number(state?.currentTime || 0) };

      if (nextPlaying || nextTrackId !== prevTrackId || state.playbackRequestToken !== prev.playbackRequestToken) pausedMediaTrack = null;
      if (prevPlaying && !nextPlaying && nextTrackId && nextTrackId === prevTrackId) {
        pausedMediaTrack = {id:nextTrackId, token:state.playbackRequestToken, at:Date.now(), position:currentAudioEl?.currentTime};
        enforceMediaPause();
      }
      if (nextTrackId !== prevTrackId || nextPlaying !== prevPlaying || state.playbackRequestToken !== prev.playbackRequestToken) ++playbackIntent;
      if (nextTrackId && nextTrackId !== prevTrackId) {
        currentTrackChangedAt = Date.now();
      }
      if (nextTrackId && nextTrackId !== currentGuid && nextPlaying) {
        currentGuid = nextTrackId;
        updateQualityPill();
      }
      if (nextPlaying && nextTrackId && (nextTrackId !== prevTrackId || Boolean(state?.isShuffled) !== Boolean(prev?.isShuffled))) {
        maybePrewarmNextVirtualTrack();
      }
      if (!relayEnabled) return;

      if (prevPlaying && !nextPlaying && (!nextTrackId || nextTrackId === prevTrackId)) {
        desiredPausedAt = Date.now();
        relayRequest++;
        sendAirPlayPause().then(() => refreshAirPlayState());
        return;
      }

      if (nextPlaying && nextTrackId) {
        desiredPausedAt = 0;
        const elPlayingForTrack = Boolean(
          currentAudioEl &&
          !currentAudioEl.paused &&
          !currentAudioEl.ended &&
          (extractGuidFromUrl(currentAudioEl.currentSrc || currentAudioEl.src || "") || nextTrackId) === nextTrackId
        );
        const progressingWithoutAudio = !elPlayingForTrack && !state?.isPlaybackBuffering && Number(state?.currentTime || 0) > 0.25;
        if (progressingWithoutAudio && (lastRelayedGuid !== nextTrackId || airplayState.player?.state !== "play") && relayInFlightCount === 0) {
          currentGuid = nextTrackId;
          updateQualityPill();
          relayGuidToAirPlay(nextTrackId, Math.max(0, Math.floor(Number(state.currentTime || 0) * 1000)), lastRelayedGuid !== nextTrackId);
        } else if (!elPlayingForTrack && document.hidden && nextTrackId !== lastRelayedGuid) {
          setTimeout(() => {
            const liveSt = getTrimPlayerStore()?.getState?.();
            if (
              relayEnabled &&
              document.hidden &&
              relayInFlightCount === 0 &&
              liveSt?.isPlaying &&
              String(liveSt?.currentTrack?.id || "").trim() === nextTrackId &&
              lastRelayedGuid !== nextTrackId
            ) {
              refreshAirPlayState();
            }
          }, 700);
        }
      }
    });
  }

  function resumeLocalFromHandoff(el, positionMs) {
    const target = Math.max(0, positionMs / 1000 - getStreamStartOffsetSec(el));
    if (el.seeking || Math.abs(el.currentTime - target) < 0.015) return;
    try {
      el.currentTime = target;
    } catch {}
  }

  function calibrateAudioToOwnTone(player) {
    if (!relayEnabled || !currentAudioEl || currentAudioEl.paused || currentAudioEl.ended) return;
    if (!player || player.state !== "play" || isCalibratingSeek || currentAudioEl.seeking ||
        currentAudioEl.readyState < 3 || relayInFlightCount || routingAirPlay || desiredPausedAt ||
        getTrimPlayerStore()?.getState()?.isPlaybackBuffering) return;
    if (!lastRelayedGuid || lastRelayedGuid !== currentGuid) return;
    if (pendingPausedSeek && pendingPausedSeek.guid === currentGuid) return;
    if (Date.now() - lastAirPlaySeekAt < 1800) return;
    const otMs = Number(player.item_progress_ms || 0);
    const elMs = getEffectivePositionMs(currentAudioEl);
    const dur = currentAudioEl.duration;
    if (otMs < 1500) return;
    if (elMs < 2000 && (otMs < 2500 || Date.now() - lastAirPlaySeekAt < 3000)) return;
    if (Number.isFinite(dur) && dur > 0 && dur - currentAudioEl.currentTime < 5) return;
    if (Math.abs(elMs - otMs) > 900) {
      const targetSec = Math.max(0, otMs / 1000 - getStreamStartOffsetSec(currentAudioEl));
      if (Number.isFinite(dur) && dur > 0 && dur - targetSec < 4) return;
      isCalibratingSeek = {target:targetSec};
      lastAirPlaySeekAt = Date.now();
      try {
        currentAudioEl.currentTime = Number.isFinite(dur) && dur > 0 ? Math.min(dur, targetSec) : targetSec;
      } catch {}
      setTimeout(() => { isCalibratingSeek = false; }, 1500);
    }
  }

  function isTrackSwitchPause(el) {
    if (!el || el.ended) return true;
    const st = getTrimPlayerStore()?.getState?.();
    const storeGuid = String(st?.currentTrack?.id || "").trim();
    const elGuid = extractGuidFromUrl(el.currentSrc || el.src || "") || "";
    if (st?.isPlaying && ((storeGuid && elGuid && storeGuid !== elGuid) || Date.now() - currentTrackChangedAt < 2500)) {
      return true;
    }
    if (lastEndedGuid && Date.now() - lastEndedAt < 3000 && (!elGuid || elGuid === lastEndedGuid)) {
      return true;
    }
    return false;
  }

  function bindAudioAirPlaySync(el) {
    if (!el || el.dataset.fnosApSyncBound === "1") return;
    el.dataset.fnosApSyncBound = "1";
    el.addEventListener("ended", () => {
      if (el === currentAudioEl && currentGuid) {
        lastEndedGuid = currentGuid;
        lastEndedAt = Date.now();
        if (pendingPausedSeek?.guid === currentGuid) pendingPausedSeek = null;
      }
    });
    el.addEventListener("error", () => {
      if (relayEnabled || el !== currentAudioEl) return;
      const failedGuid = String(extractGuidFromUrl(el.currentSrc || el.src || "") || currentGuid || "").trim();
      if (!failedGuid.startsWith("fnos-ch-") && !failedGuid.startsWith(onlinePreviewPrefix)) return;
      setTimeout(() => {
        const liveSt = getTrimPlayerStore()?.getState?.();
        if (
          !relayEnabled &&
          el === currentAudioEl &&
          el.error &&
          liveSt?.isPlaying &&
          String(liveSt?.currentTrack?.id || "").trim() === failedGuid
        ) {
          if (typeof liveSt.skipFailedTrack === "function") liveSt.skipFailedTrack();
          else liveSt.nextTrack?.(true);
        }
      }, 3500);
    });
    el.addEventListener("playing", () => {
      if (el !== currentAudioEl) return;
      enforceMediaPause();
      if (el.paused) return;
      localPausedDriftCount = 0;
      if (localPauseSyncTimer) { clearTimeout(localPauseSyncTimer); localPauseSyncTimer = null; }
      localStallCheck = { guid: currentGuid || "", time: el.currentTime, count: 0, recovered: false, notified: false };
      if (!relayEnabled && el.muted && !getTrimPlayerStore()?.getState()?.isMuted) {
        el.muted = false;
        restoreLocalVolume();
      }
    });
    el.addEventListener("pause", () => {
      if (el !== currentAudioEl || isTrackSwitchPause(el)) return;
      if (pausedMediaTrack && !getTrimPlayerStore()?.getState()?.isPlaying) return;
      if (relayEnabled) {
        if (document.hidden) return;
        desiredPausedAt = Date.now();
        relayRequest++;
        sendAirPlayPause(true, { force: true });
        return;
      }
      // trim.music does NOT bind audio.onpause: sync external/system pauses back to store
      if (localPauseSyncTimer) clearTimeout(localPauseSyncTimer);
      const pausedGuid = extractGuidFromUrl(el.currentSrc || el.src || "") || currentGuid || "";
      localPauseSyncTimer = setTimeout(() => {
        localPauseSyncTimer = null;
        if (relayEnabled || el !== currentAudioEl || !el.paused || el.ended) return;
        if (isTrackSwitchPause(el)) return;
        const st = getTrimPlayerStore()?.getState?.();
        const sg = String(st?.currentTrack?.id || "").trim();
        if (st?.isPlaying && (!pausedGuid || !sg || sg === pausedGuid) && typeof st.setIsPlaying === "function") {
          console.warn("[fnos-sync] Local <audio> paused externally; correcting store isPlaying -> false", pausedGuid);
          st.setIsPlaying(false);
        }
      }, 320);
    });
    el.addEventListener("seeked", () => {
      if (isCalibratingSeek && el === currentAudioEl) {
        const skip = Math.abs(el.currentTime - isCalibratingSeek.target) < 0.4;
        isCalibratingSeek = false;
        if (skip) return;
      }
      if (relayEnabled && el === currentAudioEl && lastRelayedGuid && lastRelayedGuid === currentGuid) {
        if (el.ended) return;
        const ms = getEffectivePositionMs(el);
        if (el.paused) {
          pendingPausedSeek = { guid: currentGuid, ms };
        } else {
          pendingPausedSeek = null;
          lastAirPlaySeekAt = Date.now();
          lastHandledOtEndKey = "";
          if (lastOwnTonePlayProgress && lastOwnTonePlayProgress.guid === currentGuid) {
            lastOwnTonePlayProgress.progressMs = ms;
            lastOwnTonePlayProgress.baseProgressMs = ms;
            lastOwnTonePlayProgress.startedAt = Date.now();
            lastOwnTonePlayProgress.at = Date.now();
          }
          api("/music/api/ext/airplay/cmd", { method: "POST", body: JSON.stringify({ cmd: "seek", value: ms, resume: true }) }).catch(() => {});
        }
      }
    });
  }

  async function relayGuidToAirPlay(guid, posMs = 0, force = false) {
    if (!guid || !relayEnabled) return;
    if (!force && inFlightRelay && inFlightRelay.guid === guid && Date.now() - inFlightRelay.at < 4000) return;
    if (inFlightRelay && inFlightRelay.guid === guid && Date.now() - inFlightRelay.at < 1500 && posMs < 1500 && Number(inFlightRelay.posMs || 0) < 1500) return;
    desiredPausedAt = 0;
    const request = ++relayRequest;
    relayInFlightCount++;
    inFlightRelay = { guid, at: Date.now(), posMs };
    const isEndedReplay = Boolean(
      lastEndedGuid === guid && (Date.now() - lastEndedAt < 8000 || posMs < 2000)
    );
    if (lastEndedGuid === guid) {
      lastEndedGuid = null;
      lastEndedAt = 0;
    }
    const ownToneStopped = airplayState.player?.state === "stop";
    const hasPendingSeek = !force && !isEndedReplay && guid === lastRelayedGuid && pendingPausedSeek?.guid === guid;
    const position = Math.max(0, Math.floor(hasPendingSeek ? pendingPausedSeek.ms : posMs));
    const otProgressMs = Number(airplayState.player?.item_progress_ms || 0);
    const positionMismatched = guid === lastRelayedGuid && airplayState.player?.state === "play" && position < 2000 && otProgressMs > 3500;
    const sameTrack = guid === lastRelayedGuid && !force && !isEndedReplay && !ownToneStopped && !positionMismatched;
    if (!sameTrack || hasPendingSeek) pendingPausedSeek = null;
    const stTrack = getTrimPlayerStore()?.getState()?.currentTrack;
    const startFreshRelay = () => api("/music/api/ext/airplay/play", {
      method: "POST",
      body: JSON.stringify({
        ...(guid.startsWith(onlinePreviewPrefix) ? { tid: guid.slice(onlinePreviewPrefix.length) } : { guid }),
        ...(stTrack?.title ? { title: stTrack.title } : {}),
        ...(stTrack?.artist ? { artist: stTrack.artist } : {}),
        position_ms: position,
      }),
    });
    try {
      let result;
      if (sameTrack) {
        if (hasPendingSeek) {
          lastAirPlaySeekAt = Date.now();
          result = await api("/music/api/ext/airplay/cmd", {
            method: "POST", body: JSON.stringify({ cmd: "seek", value: position, resume: true }),
          });
          if (result?.player?.state !== "play") {
            result = await api("/music/api/ext/airplay/cmd", {
              method: "POST", body: JSON.stringify({ cmd: "play" }),
            });
          }
          if (result?.player?.state === "stop") {
            result = await startFreshRelay();
          }
        } else {
          if (airplayState.player?.state === "play") return;
          lastAirPlaySeekAt = Date.now();
          result = await api("/music/api/ext/airplay/cmd", {
            method: "POST", body: JSON.stringify({ cmd: "play" }),
          });
          if (result?.player?.state === "stop") {
            result = await startFreshRelay();
          }
        }
      } else {
        lastAirPlaySeekAt = Date.now();
        result = await startFreshRelay();
      }
      if (!isBrowserPlaybackActive(guid) || request !== relayRequest || guid !== currentGuid || !relayEnabled) {
        if (!isBrowserPlaybackActive() && relayEnabled && !isTrackSwitchPause(currentAudioEl)) {
          sendAirPlayPause(true, { force: true });
        }
        return;
      }
      if (!result.ok) throw new Error(result.error || "播放组未启动");
      if (result.aborted) {
        if (result.player) airplayState.player = result.player;
        if (Array.isArray(result.outputs)) airplayState.outputs = result.outputs;
        if (lastRelayedGuid === guid) lastRelayedGuid = null;
        if (isBrowserPlaybackActive(guid) && request === relayRequest && relayEnabled) {
          setTimeout(() => refreshAirPlayState(), 900);
        }
        return;
      }
      lastRelayedGuid = guid;
      airplayState.player = result.player || {};
      const initProgMs = Number(airplayState.player?.item_progress_ms ?? position);
      const initLenMs = Number(airplayState.player?.item_length_ms || 0);
      if (!sameTrack || hasPendingSeek) {
        lastHandledOtEndKey = "";
        lastOwnTonePlayProgress = {
          guid,
          progressMs: initProgMs,
          lengthMs: initLenMs,
          baseProgressMs: initProgMs,
          startedAt: Date.now(),
          at: Date.now(),
        };
      }
      if (Array.isArray(result.outputs)) airplayState.outputs = result.outputs;
      if (result.warning) toast(result.warning, true);
      if (currentAudioEl) currentAudioEl.muted = true;
      if (!eventsReady) void refreshAirPlayState();
    } catch (error) {
      if (request !== relayRequest || guid !== currentGuid || !relayEnabled) return;
      lastRelayedGuid = null;
      relayEnabled = false;
      relayFailed = true;
      localDeviceChecked = true;
      if (currentAudioEl) currentAudioEl.muted = false;
      toast(`AirPlay 播放失败，已恢复本机：${error.message}`, true);
      updateAirPlayButton();
      if (airplayOpen && !airplayDragging) renderAirPlayModal();
    } finally {
      if (inFlightRelay?.guid === guid) inFlightRelay = null;
      relayInFlightCount = Math.max(0, relayInFlightCount - 1);
    }
  }

  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    ensureTrimStoreSubscription();
    const src = this.currentSrc || this.src || "";
    const storeTrackId = String(getTrimPlayerStore()?.getState()?.currentTrack?.id || "").trim();
    const guid = extractGuidFromUrl(src) || storeTrackId || "";
    if (guid) {
      if (guid !== lastRelayedGuid) pendingPausedSeek = null;
      currentGuid = guid;
      currentAudioEl = this;
      lastPlayInvokeAt = Date.now();
      localPausedDriftCount = 0;
      if (localPauseSyncTimer) { clearTimeout(localPauseSyncTimer); localPauseSyncTimer = null; }
      bindAudioAirPlaySync(this);
      updateQualityPill();
    }
    if (relayEnabled) {
      this.muted = true;
    } else {
      this.muted = false;
      restoreLocalVolume();
    }
    const playRet = origPlay.apply(this, args);
    Promise.resolve(playRet).then(() => {
      enforceMediaPause();
      if (this === currentAudioEl && !this.paused && !this.ended) {
        maybePrewarmNextVirtualTrack();
      }
      if (!relayEnabled || this !== currentAudioEl || this.paused || this.ended) return;
      const liveGuid = extractGuidFromUrl(this.currentSrc || this.src || "") || String(getTrimPlayerStore()?.getState()?.currentTrack?.id || "").trim() || guid || currentGuid;
      if (!liveGuid) return;
      if (liveGuid !== lastRelayedGuid) pendingPausedSeek = null;
      desiredPausedAt = 0;
      currentGuid = liveGuid;
      relayGuidToAirPlay(liveGuid, getEffectivePositionMs(this));
    }).catch(() => {
      if (relayEnabled && !isBrowserPlaybackActive()) {
        desiredPausedAt = Date.now();
        relayRequest++;
        sendAirPlayPause(true, { force: true });
      }
    });
    if (airplayOpen && !airplayDragging) {
      setTimeout(() => { if (airplayOpen && !airplayDragging) renderAirPlayModal(); }, 120);
    }
    return playRet;
  };

  const origPause = HTMLMediaElement.prototype.pause;
  HTMLMediaElement.prototype.pause = function (...args) {
    if (
      relayEnabled &&
      !document.hidden &&
      this === currentAudioEl &&
      !isTrackSwitchPause(this) &&
      (!this.paused || relayInFlightCount > 0 || airplayState.player?.state === "play")
    ) {
      desiredPausedAt = Date.now();
      relayRequest++;
      sendAirPlayPause(true, { force: true });
    }
    if (airplayOpen && !airplayDragging) {
      setTimeout(() => { if (airplayOpen && !airplayDragging) renderAirPlayModal(); }, 120);
    }
    return origPause.apply(this, args);
  };

  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === "string" ? input : input?.url || "";
    const guid = extractGuidFromUrl(url);
    if (guid && guid !== currentGuid && (!currentAudioEl || currentAudioEl.paused || currentAudioEl.ended)) {
      currentGuid = guid;
      updateQualityPill();
    }

    let pendingVguids = [];
    let pendingActionLabel = "";
    if (
      (
        url.includes("/music/api/v1/favorite-track/create") ||
        url.includes("/music/api/v1/playlist/add-track") ||
        url.includes("/music/api/v1/playlist/create")
      ) &&
      typeof init?.body === "string"
    ) {
      try {
        const parsed = JSON.parse(init.body);
        const candidates = [];
        if (parsed?.trackGUID) candidates.push(String(parsed.trackGUID).trim());
        if (Array.isArray(parsed?.trackGUIDs)) {
          for (const g of parsed.trackGUIDs) candidates.push(String(g || "").trim());
        }
        pendingVguids = candidates.filter((tg) => tg.startsWith("fnos-ch-") || tg.startsWith("fnos-preview-"));
        if (pendingVguids.length) {
          pendingActionLabel = url.includes("/favorite-track/") ? "收藏" : "歌单";
          for (const tg of pendingVguids) downloadingVguids.add(tg);
          toast(`正在下载到 NAS 并加入${pendingActionLabel}，请稍候…`);
          scheduleMount();
        }
      } catch {}
    }

    const reqPromise = origFetch.call(this, input, init);
    if (pendingVguids.length) {
      reqPromise.then((res) => res.clone().json().then((j) => {
        for (const tg of pendingVguids) downloadingVguids.delete(tg);
        if (j && j.code === 0) {
          for (const tg of pendingVguids) boundedSetAdd(downloadedVguids, tg, CACHE_VGUID_MAX);
          if (channelDetail && Array.isArray(channelDetail.tracks)) {
            let changed = false;
            for (const tr of channelDetail.tracks) {
              if (tr?.vguid && pendingVguids.includes(tr.vguid)) {
                tr.in_library = true;
                if (j.localGuid && pendingVguids.length === 1) tr.local_guid = j.localGuid;
                changed = true;
              }
            }
            if (changed) activeChannelRefreshFn?.();
          }
          toast(`已下载入库并加入${pendingActionLabel}`);
          loadQualityMap();
        }
        scheduleMount();
      }).catch(() => {
        for (const tg of pendingVguids) downloadingVguids.delete(tg);
        scheduleMount();
      })).catch(() => {
        for (const tg of pendingVguids) downloadingVguids.delete(tg);
        scheduleMount();
      });
    } else if (
      url.includes("/music/api/v1/playlist/list") &&
      !/Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || "") &&
      !(navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)
    ) {
      return reqPromise.then((res) => {
        if (!res.ok) return res;
        return res.clone().json().then((j) => {
          if (j?.code === 0 && Array.isArray(j?.data?.list)) {
            j.data.list = j.data.list.filter((item) => !String(item?.guid || "").startsWith("fnos-pl-"));
            return new Response(JSON.stringify(j), { status: res.status, statusText: res.statusText, headers: res.headers });
          }
          return res;
        }).catch(() => res);
      });
    } else if (url.includes("/music/api/v1/track/playlist-detail/list") && url.includes("fnos-pl-")) {
      reqPromise.then((res) => res.clone().json().then((j) => {
        const list = j?.data?.list;
        if (j?.code === 0 && Array.isArray(list)) {
          try {
            const u = new URL(url, window.location.origin);
            const plGuid = u.searchParams.get("playlistGUID") || "";
            const pageNum = Math.max(1, Number(u.searchParams.get("page") || "1"));
            if (plGuid) {
              if (pageNum === 1) {
                lruMapSet(playlistTracksCache, plGuid, list, CACHE_LIST_MAX);
              } else {
                const prev = lruMapGet(playlistTracksCache, plGuid) || [];
                const seen = new Set(prev.map((x) => String(x?.guid || x?.id || "")));
                const merged = [...prev];
                for (const item of list) {
                  const k = String(item?.guid || item?.id || "");
                  if (!k || !seen.has(k)) { if (k) seen.add(k); merged.push(item); }
                }
                lruMapSet(playlistTracksCache, plGuid, merged, CACHE_LIST_MAX);
              }
            }
          } catch {}
          for (const t of list) {
            if (t?.inLibrary && t?.guid) boundedSetAdd(downloadedVguids, t.guid, CACHE_VGUID_MAX);
          }
          scheduleMount();
        }
      }).catch(() => {})).catch(() => {});
    } else if (url.includes("/music/api/v1/track/artist-detail/list")) {
      reqPromise.then((res) => res.clone().json().then((j) => {
        const list = j?.data?.list;
        if (j?.code === 0 && Array.isArray(list)) {
          try {
            const u = new URL(url, window.location.origin);
            const arGuid = u.searchParams.get("artistGUID") || "";
            const pageNum = Math.max(1, Number(u.searchParams.get("page") || "1"));
            if (arGuid) {
              if (pageNum === 1) {
                lruMapSet(artistTracksCache, arGuid, list, CACHE_LIST_MAX);
              } else {
                const prev = lruMapGet(artistTracksCache, arGuid) || [];
                const seen = new Set(prev.map((x) => String(x?.guid || x?.id || "")));
                const merged = [...prev];
                for (const item of list) {
                  const k = String(item?.guid || item?.id || "");
                  if (!k || !seen.has(k)) { if (k) seen.add(k); merged.push(item); }
                }
                lruMapSet(artistTracksCache, arGuid, merged, CACHE_LIST_MAX);
              }
            }
          } catch {}
          for (const t of list) {
            if (t?.inLibrary && t?.guid) boundedSetAdd(downloadedVguids, t.guid, CACHE_VGUID_MAX);
          }
          scheduleMount();
        }
      }).catch(() => {})).catch(() => {});
    }
    return reqPromise;
  };

  async function loadQualityMap() {
    try {
      const data = await api("/music/api/ext/library/quality-map");
      qualityMap = data.map || {};
      updateQualityPill();
    } catch {}
  }

  function detectLocalDevice() {
    const ua = navigator.userAgent || "";
    const isIpad = /iPad/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    if (isIpad) return { label: "iPad", kind: "ipad", icon: SVG_TABLET };
    if (/iPhone/i.test(ua)) return { label: "iPhone", kind: "iphone", icon: SVG_PHONE };
    if (/Macintosh|Mac OS X/i.test(ua)) {
      const macDef = getMacDefaultOutput();
      const label = macDef?.name && !macDef.isBuiltIn ? String(macDef.name) : NATIVE_MAC_NAME;
      const icon = macDef ? getMacTransportIconSvg(macDef.transport, macDef.name) : SVG_LAPTOP;
      return { label, hostLabel: NATIVE_MAC_NAME, kind: "mac", icon, macDef };
    }
    return { label: "本机扬声器", kind: "other", icon: SVG_LAPTOP };
  }

  function getExternalAirPlayOutputs() {
    return (airplayState.outputs || [])
      .map((output) => relayFailed ? { ...output, selected: false } : output);
  }

  let eventsReady = false, airSequence = 0;
  async function listenForChanges() {
    let since = 0;
    while (true) {
      if (!relayEnabled && !airplayOpen) {
        eventsReady = false;
        await new Promise(resolve => setTimeout(resolve, 5000));
        continue;
      }
      try {
        const evt = await api("/music/api/ext/airplay/events?since=" + since, {signal: AbortSignal.timeout(23000)});
        eventsReady = Boolean(evt.ready);
        if (since !== evt.revision) {
          since = evt.revision;
          await refreshAirPlayState();
        }
      } catch { eventsReady = false; }
      await new Promise(resolve => setTimeout(resolve, eventsReady ? 250 : 12000));
    }
  }

  async function refreshAirPlayState(opts = {}) {
    try {
      if (routingAirPlay) return;
      const seq = ++airSequence;
      const volumeRevision = airplayVolumeRevision;
      const qs = opts.init ? "?init=1" : "";
      const state = await api(`/music/api/ext/airplay/state${qs}`, {signal: AbortSignal.timeout(8000)});
      if (seq !== airSequence || !state.ok || routingAirPlay || volumeRevision !== airplayVolumeRevision) return;
      for (const output of state.outputs || []) {
        const update = pendingAirPlayVolumes.get(output.id);
        if (update) output.volume = update.volume;
      }
      airplayState = state;
      window.dispatchEvent(new CustomEvent("fnos-air-state", {detail: state}));
      relayEnabled = getExternalAirPlayOutputs().some((output) => output.selected);
      localDeviceChecked = !relayEnabled;
      if (currentAudioEl) currentAudioEl.muted = relayEnabled;
      const otState = state.player?.state;
      if (otState === "play" && lastRelayedGuid) {
        const otProg = Number(state.player.item_progress_ms || 0);
        const otLen = Number(state.player.item_length_ms || 0);
        const sameSession = lastOwnTonePlayProgress && lastOwnTonePlayProgress.guid === lastRelayedGuid;
        lastOwnTonePlayProgress = {
          guid: lastRelayedGuid,
          progressMs: otProg,
          lengthMs: otLen,
          baseProgressMs: sameSession ? lastOwnTonePlayProgress.baseProgressMs : otProg,
          startedAt: sameSession ? lastOwnTonePlayProgress.startedAt : Date.now(),
          at: Date.now(),
        };
      }
      enforceMediaPause();
      if (relayEnabled) {
        calibrateAudioToOwnTone(airplayState.player);
        const st = getTrimPlayerStore()?.getState?.();
        const storeGuid = String(st?.currentTrack?.id || "").trim();
        const intent = pausedMediaTrack;
        if (intent && !intent.synced && otState === "pause" && !st?.isPlaying &&
            intent.id === storeGuid && intent.token === st?.playbackRequestToken &&
            storeGuid === lastRelayedGuid && currentAudioEl?.paused && !currentAudioEl.seeking &&
            !pendingPausedSeek && Date.now() - intent.at < 5000 &&
            Math.abs(currentAudioEl.currentTime - intent.position) < .25 &&
            Number.isFinite(state.player.item_progress_ms) && state.player.item_progress_ms >= 0) {
          intent.synced = true;
          syncPausedMedia(currentAudioEl, state.player.item_progress_ms, st);
        }
        const elPlaying = Boolean(currentAudioEl && !currentAudioEl.paused && !currentAudioEl.ended);
        const elGuid = elPlaying ? (extractGuidFromUrl(currentAudioEl.currentSrc || currentAudioEl.src || "") || storeGuid || currentGuid) : "";
        const transitioningTrack = Boolean(
          st?.isPlaying &&
          storeGuid &&
          storeGuid !== lastRelayedGuid &&
          (document.hidden || Date.now() - currentTrackChangedAt > 1500)
        );
        const progressing = elPlaying || Boolean(st?.isPlaying && !st?.isPlaybackBuffering && Number(st?.currentTime || 0) > 0.25 && storeGuid) || transitioningTrack;
        const activeGuid = elPlaying ? elGuid : (storeGuid || currentGuid);
        let activePosMs = elPlaying ? getEffectivePositionMs(currentAudioEl) : Math.max(0, Math.floor(Number(st?.currentTime || 0) * 1000));

        // Keep browser store / visible <audio> aligned with OwnTone when <audio> was suspended or stalled
        if (otState === "play" && lastRelayedGuid && lastRelayedGuid === activeGuid && !pendingPausedSeek && !elPlaying && st?.isPlaying) {
          const otMs = Number(state.player?.item_progress_ms || 0);
          if (otMs > 0) {
            activePosMs = otMs;
            if (!document.hidden && currentAudioEl && currentAudioEl.paused && !currentAudioEl.ended && Date.now() - lastAirPlaySeekAt > 1800) {
              resumeLocalFromHandoff(currentAudioEl, otMs);
              origPlay.call(currentAudioEl).catch(() => {});
            } else if (typeof st?.setCurrentTime === "function" && Math.abs(Number(st?.currentTime || 0) - otMs / 1000) > 1.2) {
              st.setCurrentTime(otMs / 1000);
            }
          }
        }

        if (progressing && (!desiredPausedAt || st?.isPlaying) && activeGuid && !pendingPausedSeek && relayInFlightCount === 0) {
          desiredPausedAt = 0;
          currentGuid = activeGuid;
          if (otState === "play" && Number(state.player?.item_progress_ms || 0) > 5000) {
            autoRecoverAttempts.delete(activeGuid);
          }
          const durSec = (elPlaying && Number.isFinite(currentAudioEl.duration) && currentAudioEl.duration > 0)
            ? currentAudioEl.duration
            : (Number(st?.duration || 0) || Number(st?.currentTrack?.duration || 0));
          const curSec = activePosMs / 1000;
          const otTrackMatches = Boolean(lastOwnTonePlayProgress && lastOwnTonePlayProgress.guid === activeGuid);
          const otLenMs = Number(lastOwnTonePlayProgress?.lengthMs || 0);
          const otLastProgMs = Number(lastOwnTonePlayProgress?.progressMs || 0);
          const pollLagMs = lastOwnTonePlayProgress ? Math.max(0, Date.now() - lastOwnTonePlayProgress.at) : 0;
          const knownDurMs = otLenMs > 0
            ? otLenMs
            : (Number.isFinite(durSec) && durSec > 8 ? Math.round(durSec * 1000) : 0);
          const reportedEstMs = otLastProgMs + Math.min(pollLagMs, 5000);
          const wallEstMs = lastOwnTonePlayProgress?.startedAt
            ? Number(lastOwnTonePlayProgress.baseProgressMs || 0) + (Date.now() - lastOwnTonePlayProgress.startedAt)
            : 0;
          const otNearEndByProgress = Boolean(otTrackMatches && knownDurMs > 8000 && reportedEstMs >= knownDurMs - 8000);
          const otNearEndByWallClock = Boolean(
            otTrackMatches &&
            knownDurMs > 12000 &&
            (otLenMs <= 0 ? otLastProgMs < 2000 : pollLagMs > 5000) &&
            wallEstMs >= knownDurMs - 8000
          );
          const otNearEndUnknownDur = Boolean(
            otTrackMatches &&
            knownDurMs <= 0 &&
            otLastProgMs >= 15000 &&
            wallEstMs >= 15000
          );
          const otReachedEnd = Boolean(
            otState === "stop" &&
            Date.now() - lastAirPlaySeekAt > 2500 &&
            (otNearEndByProgress || otNearEndByWallClock || otNearEndUnknownDur)
          );
          const audioAlsoNearEnd = Boolean(!document.hidden && elPlaying && Number.isFinite(durSec) && durSec > 8 && curSec > 6 && durSec - curSec <= 6);

          if (otReachedEnd) {
            const endKey = `${activeGuid}:${lastOwnTonePlayProgress?.startedAt || 0}`;
            let deferToAudio = false;
            if (audioAlsoNearEnd) {
              if (otEndWaitingKey !== endKey) {
                otEndWaitingKey = endKey;
                otEndWaitingSince = Date.now();
                deferToAudio = true;
              } else if (Date.now() - otEndWaitingSince < 4000) {
                deferToAudio = true;
              }
            }
            if (!deferToAudio) {
              otEndWaitingKey = "";
              otEndWaitingSince = 0;
              autoRecoverAttempts.delete(activeGuid);
              if (lastHandledOtEndKey !== endKey || Date.now() - lastHandledOtEndAt > 10000) {
                lastHandledOtEndKey = endKey;
                lastHandledOtEndAt = Date.now();
                lastEndedGuid = activeGuid;
                lastEndedAt = Date.now();
                pendingPausedSeek = null;
                lastOwnTonePlayProgress = null;
                if (currentAudioEl && !currentAudioEl.paused) {
                  try { currentAudioEl.pause(); } catch {}
                }
                if (typeof st?.nextTrack === "function") {
                  st.nextTrack(true);
                  const afterSt = getTrimPlayerStore()?.getState?.();
                  const nextId = String(afterSt?.currentTrack?.id || "").trim();
                  if (afterSt?.isPlaying && nextId) {
                    currentGuid = nextId;
                    updateQualityPill();
                    if (nextId === activeGuid || document.hidden) {
                      relayGuidToAirPlay(nextId, 0, true);
                    }
                  }
                }
              }
            }
          } else {
            otEndWaitingKey = "";
            otEndWaitingSince = 0;
            const np = airplayState.nowPlaying;
            const otGuid = np?.guid || (np?.tid ? onlinePreviewPrefix + np.tid : "") || "";
            const otWrongTrack = Boolean(
              otState === "play" &&
              otGuid &&
              otGuid !== activeGuid &&
              np?.local_guid !== activeGuid &&
              Date.now() - lastAirPlaySeekAt > 3000
            );
            const needsInitialSync = (lastRelayedGuid !== activeGuid || otWrongTrack) && Date.now() - lastAirPlaySeekAt > 800;
            const otStoppedMidTrack = (otState === "stop" || otState === "pause") && Date.now() - lastAirPlaySeekAt > 2500;
            if (needsInitialSync || otStoppedMidTrack) {
              const recoverKey = `${activeGuid}:${otState || "none"}:${otWrongTrack ? "mismatch" : needsInitialSync ? "init" : "rec"}`;
              if (needsInitialSync || Date.now() - lastAutoRecoverAt > 4500 || lastAutoRecoverKey !== recoverKey) {
                lastAutoRecoverKey = recoverKey;
                lastAutoRecoverAt = Date.now();
                if (otStoppedMidTrack && !needsInitialSync) {
                  const count = (autoRecoverAttempts.get(activeGuid) || 0) + 1;
                  autoRecoverAttempts.set(activeGuid, count);
                  if (count >= 3) {
                    autoRecoverAttempts.delete(activeGuid);
                    lastEndedGuid = activeGuid;
                    lastEndedAt = Date.now();
                    if (currentAudioEl && !currentAudioEl.paused) {
                      try { currentAudioEl.pause(); } catch {}
                    }
                    toast("当前曲目流中断，已自动跳至下一首", true);
                    if (typeof st?.skipFailedTrack === "function") st.skipFailedTrack();
                    else st?.nextTrack?.(true);
                  } else {
                    const forceFresh = otState !== "pause" || lastRelayedGuid !== activeGuid || otWrongTrack;
                    relayGuidToAirPlay(activeGuid, activePosMs, forceFresh);
                  }
                } else {
                  const forceFresh = needsInitialSync || otState !== "pause" || lastRelayedGuid !== activeGuid || otWrongTrack;
                  const relayPosMs = needsInitialSync && !elPlaying && storeGuid !== lastRelayedGuid ? 0 : activePosMs;
                  relayGuidToAirPlay(activeGuid, relayPosMs, forceFresh);
                }
              }
            }
          }
        } else if (
          otState === "play" &&
          desiredPausedAt > 0 &&
          Date.now() - desiredPausedAt < 15000 &&
          !st?.isPlaying &&
          !st?.isPlaybackBuffering &&
          relayInFlightCount === 0 &&
          Date.now() - lastAirPlaySeekAt > 1500 &&
          Date.now() - lastPauseSentAt > 600
        ) {
          sendAirPlayPause(true, { force: true });
        }
      }
      updateAirPlayButton();
      if (airplayOpen && !airplayDragging && !document.getElementById("fnos-airplay-pop")?.contains(document.activeElement)) renderAirPlayModal();
    } catch {}
  }

  function updateAirPlayButton() {
    const extSel = getExternalAirPlayOutputs().filter((o) => o.selected).length;
    document.querySelectorAll(VOLUME_TRIGGER).forEach((btn) => {
      btn.dataset.fnosVolumeTrigger = "1";
      btn.dataset.fnosApActive = extSel > 0 ? "1" : "0";
      btn.setAttribute("aria-label", "隔空播放与音量");
      btn.setAttribute("title", "隔空播放与音量");
      btn.setAttribute("aria-controls", "fnos-airplay-pop");
      btn.setAttribute("aria-expanded", String(airplayOpen && airplayAnchorBtn === btn));
    });
  }

  // ---- Native Sidebar & Player Bar Integration ----
  function findMainNavGroup() {
    const groups = Array.from(document.querySelectorAll("div.flex.flex-col.px-3"));
    return groups.find((g) => {
      const texts = Array.from(g.querySelectorAll("button span.truncate")).map((s) => (s.textContent || "").trim());
      return texts.includes("搜索") || texts.includes("歌单") || texts.includes("音乐库");
    }) || null;
  }

  function createSidebarNavBtn(id, iconSvg, label, onClick) {
    const btn = document.createElement("button");
    btn.id = id;
    btn.type = "button";
    btn.className = "fnos-nav-custom relative w-full rounded-[8px] outline-none focus-visible:!outline-offset-[-2px] group";
    btn.style.cssText = "height:40px;isolation:isolate;transition:color 0.2s ease,background-color 0.2s ease;";
    btn.innerHTML = `
      <div class="fnos-nav-bg pointer-events-none absolute inset-0 z-0 rounded-xl" style="background:var(--semi-color-nav-hover);opacity:0;transition:opacity 0.15s ease;"></div>
      <div class="relative flex size-full items-center overflow-hidden gap-1 box-border px-2 z-[1]">
        <div class="flex shrink-0 size-6 items-center justify-center">
          <span class="fnos-nav-icon transition-colors text-[var(--semi-color-text-1)] group-hover:text-[var(--semi-color-text-0)] size-4 flex items-center justify-center">${iconSvg}</span>
        </div>
        <span class="fnos-nav-label transition-colors text-[var(--semi-color-text-1)] group-hover:text-[var(--semi-color-text-0)] whitespace-nowrap text-base font-semibold truncate" style="transition:opacity 0.22s ease,transform 0.28s cubic-bezier(0.22,1,0.36,1),color 0.2s ease;">${label}</span>
      </div>
    `;
    btn.addEventListener("mouseenter", () => {
      if (btn.dataset.active !== "1") {
        const bg = btn.querySelector(".fnos-nav-bg");
        if (bg) bg.style.opacity = "1";
      }
    });
    btn.addEventListener("mouseleave", () => {
      if (btn.dataset.active !== "1") {
        const bg = btn.querySelector(".fnos-nav-bg");
        if (bg) bg.style.opacity = "0";
      }
    });
    btn.addEventListener("click", onClick);
    return btn;
  }

  function syncSidebarState(group) {
    const sampleSpan = group.querySelector("button:not(.fnos-nav-custom) span.truncate");
    const collapsed = sampleSpan ? parseFloat(getComputedStyle(sampleSpan).opacity || "1") < 0.2 : false;
    const discoverActive = pageOpen && pageTab === "discover";
    const organizeActive = pageOpen && (pageTab === "versions" || pageTab === "audit");

    for (const [id, isAct] of [["fnos-nav-discover-btn", discoverActive], ["fnos-nav-organize-btn", organizeActive]]) {
      const btn = document.getElementById(id);
      if (!btn) continue;
      btn.dataset.active = isAct ? "1" : "0";
      const labelEl = btn.querySelector(".fnos-nav-label");
      const iconEl = btn.querySelector(".fnos-nav-icon");
      const bg = btn.querySelector(".fnos-nav-bg");
      if (labelEl) {
        labelEl.style.opacity = collapsed ? "0" : "1";
        labelEl.style.transform = collapsed ? "translateX(-6px)" : "translateX(0)";
        labelEl.style.color = isAct ? "var(--semi-color-text-0)" : "";
      }
      if (iconEl) iconEl.style.color = isAct ? "var(--semi-color-text-0)" : "";
      if (bg) {
        bg.style.background = isAct ? "var(--semi-color-nav-active)" : "var(--semi-color-nav-hover)";
        bg.style.opacity = isAct ? "1" : "0";
      }
    }

    const isDesktop = !/iPhone|Android|Mobile/i.test(navigator.userAgent || "");
    const allSidebarBtns = document.querySelectorAll(".music-app-sidebar button:not(.fnos-nav-custom)");
    allSidebarBtns.forEach((b) => {
      const txt = (b.textContent || "").trim();
      if (txt === "风格") {
        b.style.display = "none";
        return;
      }
      if (isDesktop && txt.startsWith("在线 ·")) {
        b.style.display = "none";
        const slot = b.closest?.("[data-index]");
        if (slot) slot.style.display = "none";
        return;
      }
      if (b.dataset.fnosBound) return;
      b.dataset.fnosBound = "1";
      b.addEventListener("click", () => {
        if (pageOpen) closeFullPage();
      });
    });
    if (!window.__fnosNavSyncInstalled) {
      window.__fnosNavSyncInstalled = true;
      const origPush = history.pushState.bind(history);
      const origReplace = history.replaceState.bind(history);
      const onRouteChange = () => {
        if (pageOpen) closeFullPage();
      };
      history.pushState = function (...args) {
        const res = origPush(...args);
        setTimeout(onRouteChange, 0);
        return res;
      };
      history.replaceState = function (...args) {
        const res = origReplace(...args);
        setTimeout(onRouteChange, 0);
        return res;
      };
      window.addEventListener("popstate", () => setTimeout(onRouteChange, 0));
    }
    const topbarControls = document.querySelector(".music-app-topbar-controls");
    if (topbarControls && !topbarControls.dataset.fnosBound) {
      topbarControls.dataset.fnosBound = "1";
      topbarControls.addEventListener("click", (e) => {
        if (!pageOpen) return;
        const btn = e.target.closest("button");
        if (!btn) return;
        if (btn.closest(".animate-back-wrapper")) {
          e.preventDefault();
          e.stopPropagation();
          if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation();
          if (pageTab === "discover") {
            if (discoverReturnToNative) {
              closeFullPage();
              return;
            }
            const backInSearch = document.getElementById("ol-back-discover");
            if (lastSearchResults.length > 0 && backInSearch) {
              backInSearch.click();
              return;
            }
            const detailArea = document.getElementById("ol-channel-detail");
            const shelves = document.getElementById("ol-discover-shelves");
            if (channelDetail && detailArea) {
              channelDetail = null;
              detailArea.innerHTML = "";
              if (shelves) shelves.style.display = "flex";
              return;
            }
          }
          closeFullPage();
          return;
        }
        // Allow clicking clear button inside Home search input without closing Discover prematurely
        if (pageTab === "discover" && btn.parentElement?.querySelector("input")) return;
        closeFullPage();
      }, true);
      topbarControls.addEventListener("keydown", (e) => {
        if (pageOpen && pageTab === "discover" && e.key === "Enter" && !e.isComposing && e.target.closest("input")) {
          setTimeout(() => {
            if (pageOpen && pageTab === "discover") closeFullPage();
          }, 60);
        }
      });
    }
  }

  function ensureSidebarEntry() {
    const targetGroup = findMainNavGroup();
    if (!targetGroup) return;
    document.getElementById("fnos-nav-ext-btn")?.remove();
    const btns = Array.from(targetGroup.children);
    const settingsBtn = btns.find((b) => (b.textContent || "").trim() === "设置");
    if (!document.getElementById("fnos-nav-discover-btn")) {
      const discBtn = createSidebarNavBtn("fnos-nav-discover-btn", SVG_COMPASS, "发现", () => {
        compareState = null;
        openFullPage({ tab: "discover" });
      });
      if (settingsBtn) targetGroup.insertBefore(discBtn, settingsBtn);
      else targetGroup.appendChild(discBtn);
    }
    if (!document.getElementById("fnos-nav-organize-btn")) {
      const orgBtn = createSidebarNavBtn("fnos-nav-organize-btn", SVG_ORGANIZE, "曲库整理", () => {
        compareState = null;
        openFullPage({ tab: isUpgradeActive() ? "audit" : organizerTab });
      });
      if (settingsBtn) targetGroup.insertBefore(orgBtn, settingsBtn);
      else targetGroup.appendChild(orgBtn);
    }
    syncSidebarState(targetGroup);
    paintUpgradeNavigation();
  }

  function ensurePlayerBarControls() {
    document.getElementById("fnos-airplay-slot")?.remove();
    restoreLocalVolume();
    updateAirPlayButton();

    if (airplayOpen && !airplayAnchorBtn?.isConnected) closeAirPlayModal();

    const volBtn = document.querySelector(".music-player-volume-button");
    const playerGlass = volBtn?.closest(".music-player-glass") || document.querySelector(".music-player-glass");
    if (!playerGlass) return;

    // Audio quality micro-badge inside Row 2 of .music-player-readable-text (+0px horizontal width)
    const textCol = playerGlass.querySelector(".music-player-readable-text");
    if (textCol && !textCol.querySelector("#fnos-quality-pill")) {
      document.getElementById("fnos-quality-pill")?.remove();
      const pill = document.createElement("button");
      pill.type = "button";
      pill.id = "fnos-quality-pill";
      pill.style.display = "none";
      pill.addEventListener("mousedown", (e) => e.stopPropagation());
      pill.addEventListener("click", (e) => {
        e.stopPropagation();
        if (document.fullscreenElement) {
          document.exitFullscreen?.().catch(() => {});
        }
        const st = getTrimPlayerStore()?.getState();
        if (st?.isNowPlayingOpen && typeof st.setNowPlayingOpen === "function") {
          st.setNowPlayingOpen(false);
        }
        if (currentGuid) {
          openFullPage({ tab: "versions", compareGuid: currentGuid });
        } else {
          openFullPage({ tab: "versions" });
        }
      });
      textCol.appendChild(pill);
      updateQualityPill();
    }
  }

  function extractNativeArtistName(avatarEl) {
    if (!avatarEl) return "";
    const fiberKey = Object.getOwnPropertyNames(avatarEl).find((name) => name.startsWith("__reactFiber$"));
    for (let node = fiberKey ? avatarEl[fiberKey] : null, depth = 0; node && depth < 16; node = node.return, depth++) {
      for (const props of [node.memoizedProps, node.pendingProps]) {
        const artistName = props?.artist?.name;
        if (typeof artistName === "string" && artistName.trim() && (props.tracks !== undefined || props.externalProfile !== undefined)) {
          return artistName.trim();
        }
      }
    }
    if (!/\/artist\b/i.test(window.location.pathname)) return "";
    const heading = avatarEl.nextElementSibling?.querySelector("h1, h2");
    return heading?.textContent?.trim() || "";
  }

  function ensureArtistPageLink() {
    if (pageOpen) return;
    const avatar = document.querySelector("div.rounded-full.h-\\[200px\\].w-\\[200px\\]");
    const rightCol = avatar?.nextElementSibling;
    if (!avatar || !rightCol) return;
    const artistName = extractNativeArtistName(avatar);
    if (!artistName) return;

    let wrap = rightCol.querySelector("#fnos-artist-online-wrap");
    if (!wrap) {
      wrap = document.createElement("div");
      wrap.id = "fnos-artist-online-wrap";
      wrap.className = "fnos-artist-apple-wrap";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "fnos-artist-online-btn";
      btn.className = "fnos-artist-apple-link";
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const name = btn.dataset.artistName || "";
        if (!name) return;
        openFullPage({ tab: "discover", artistName: name });
      });
      wrap.appendChild(btn);
      rightCol.appendChild(wrap);
    }

    const btn = wrap.querySelector("#fnos-artist-online-btn");
    if (btn && btn.dataset.artistName !== artistName) {
      btn.dataset.artistName = artistName;
      btn.innerHTML = `${SVG_COMPASS}<span>在「发现」中查看 ${esc(artistName)} 线上曲库</span><span aria-hidden="true" style="font-size:15px;line-height:1;opacity:0.88;">›</span>`;
      btn.title = `跳转到线上频道查看「${artistName}」的热门单曲与专辑收录情况`;
    }
  }

  function currentVirtualCollection() {
    const p = String(window.location.pathname || "");
    const pm = p.match(/^\/(?:music\/)?playlists\/(fnos-pl-[A-Za-z0-9_-]+)/i);
    if (pm) return { kind: "playlist", guid: pm[1] };
    const am = p.match(/^\/(?:music\/)?artists\/([^/?#]+)/i);
    if (am) return { kind: "artist", guid: decodeURIComponent(am[1]) };
    return null;
  }

  function normalizeTrackObj(tr) {
    if (!tr || typeof tr !== "object") return null;
    const inner = (tr.track && typeof tr.track === "object" && (tr.track.id || tr.track.guid)) ? tr.track : tr;
    const tg = String(inner.id || inner.guid || inner.trackGUID || "");
    if (!tg) return null;
    const isVirtual = tg.startsWith("fnos-ch-") || tg.startsWith("fnos-preview-");
    const title = String(inner.title || inner.trackTitle || inner.name || inner.filename || "").trim();
    const artist = String(
      inner.artist
      || (Array.isArray(inner.artists) ? inner.artists.map((a) => (typeof a === "string" ? a : a?.name)).filter(Boolean).join(" / ") : "")
      || ""
    ).trim();
    const album = String(
      typeof inner.album === "object" && inner.album !== null
        ? (inner.album.name || "")
        : (inner.album || inner.albumName || "")
    ).trim();
    const inLib = isVirtual
      ? Boolean(
          inner.inLibrary === true
          || inner.localGuid
          || isTrackMarkedInLibrary(tg, title, artist)
          || (tg.startsWith("fnos-ch-") && inner.inLibrary === undefined && ((inner.size && inner.size !== "--") || (inner.audioSpec?.size > 0)))
        )
      : true;
    return {
      id: tg,
      isVirtual,
      title,
      artist,
      album,
      format: String(inner.format || inner.extension || inner.suffix || inner.audioSpec?.format || "").trim(),
      inLibrary: inLib,
      localGuid: String(inner.localGuid || ""),
    };
  }

  function extractTrackFromElement(startEl, colInfo) {
    if (!startEl) return null;
    let cur = startEl;
    for (let hop = 0; cur && hop < 4; hop++, cur = cur.parentElement) {
      const fiberKey = Object.getOwnPropertyNames(cur).find((name) => name.startsWith("__reactFiber$"));
      if (!fiberKey) continue;
      let rowIdx = -1;
      let foundTracks = null;
      let foundSingle = null;
      for (let node = cur[fiberKey], depth = 0; node && depth < 18; node = node.return, depth++) {
        for (const props of [node.memoizedProps, node.pendingProps]) {
          if (!props || typeof props !== "object") continue;
          if (!foundSingle) {
            for (const cand of [props.track, props.file, props.song, props.record, props.item, props.data]) {
              const norm = normalizeTrackObj(cand);
              if (norm) {
                foundSingle = norm;
                break;
              }
            }
          }
          if (rowIdx < 0) {
            if (typeof props.index === "number") rowIdx = props.index;
            else if (typeof props.rowIndex === "number") rowIdx = props.rowIndex;
          }
          if (!foundTracks && Array.isArray(props.tracks) && props.tracks.length > 0) foundTracks = props.tracks;
        }
        if (foundSingle) return foundSingle;
        if (rowIdx >= 0 && foundTracks) break;
      }
      if (rowIdx >= 0 && foundTracks && foundTracks[rowIdx]) {
        const fromList = normalizeTrackObj(foundTracks[rowIdx]);
        if (fromList) return fromList;
      }
      if (rowIdx >= 0 && colInfo) {
        const cached = colInfo.kind === "playlist"
          ? lruMapGet(playlistTracksCache, colInfo.guid)
          : lruMapGet(artistTracksCache, colInfo.guid);
        if (cached && cached[rowIdx]) {
          const fromCache = normalizeTrackObj(cached[rowIdx]);
          if (fromCache) return fromCache;
        }
      }
    }
    return null;
  }

  function extractAnyRowTrack(rowEl, colInfo) {
    return extractTrackFromElement(rowEl, colInfo);
  }

  function extractVirtualRowTrack(rowEl, colInfo) {
    const tr = extractAnyRowTrack(rowEl, colInfo);
    return (tr && tr.isVirtual) ? tr : null;
  }

  function applyVersionGridColumns(el) {
    if (!el) return false;
    const cols = String(el.style?.gridTemplateColumns || "").trim();
    if (!cols) return false;
    if (/\b58px\s+98px\s+/.test(cols)) return true;
    const m = cols.match(/^(.*?\b)144px\s+(\d+(?:\.\d+)?px)\s*$/);
    if (!m) return false;
    el.style.gridTemplateColumns = `${m[1]}58px 98px ${m[2]}`;
    return true;
  }

  function closeTrackVersionModal() {
    document.getElementById("fnos-ver-backdrop")?.remove();
  }

  async function openTrackVersionModal(track, triggerBtn) {
    if (!track?.title) return;
    closeTrackVersionModal();
    const cleanTitle = String(track.title || "").replace(/\s*[\(\[（【][^)\]）】]*(?:live|现场|remix|dj|伴奏|纯音乐|demo|翻唱|cover|version|ver\.|版)[^)\]）】]*[\)\]）】]/ig, "").trim() || track.title;
    const firstArtist = String(track.artist || "").split(/[/,&、;+]/)[0].trim();
    const initQuery = `${cleanTitle} ${firstArtist}`.trim();

    const backdrop = document.createElement("div");
    backdrop.id = "fnos-ver-backdrop";
    backdrop.className = "fnos-ver-backdrop";
    backdrop.innerHTML = `
      <div class="fnos-ver-modal" role="dialog" aria-modal="true" aria-label="选择歌曲版本">
        <div class="fnos-ver-head">
          <div style="min-width:0;">
            <div class="fnos-ver-title">${esc(track.title)}</div>
            <div class="fnos-ver-sub">${esc(track.artist || "未知歌手")}${track.album ? ` · ${esc(track.album)}` : ""} · ${track.isVirtual ? "在线曲目版本切换" : "本地曲库版本替换 / 另存"}</div>
          </div>
          <button type="button" class="fnos-ver-close" aria-label="关闭">✕</button>
        </div>
        <form class="fnos-ver-qbar" id="fnos-ver-form">
          <input type="text" class="fnos-ver-qinput" id="fnos-ver-q" value="${esc(initQuery)}" placeholder="搜索该歌曲其他版本（例如：原版 / Live / 重制版）..." />
          <button type="submit" class="fnos-m-btn primary" style="height:34px;padding:0 14px;">搜索版本</button>
        </form>
        <div class="fnos-ver-body" id="fnos-ver-body"></div>
      </div>
    `;
    document.body.appendChild(backdrop);

    const dismiss = () => {
      closeTrackVersionModal();
      document.removeEventListener("keydown", onEsc, true);
    };
    const onEsc = (e) => {
      if (e.key === "Escape") dismiss();
    };
    document.addEventListener("keydown", onEsc, true);
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) dismiss();
    });
    backdrop.querySelector(".fnos-ver-close")?.addEventListener("click", dismiss);

    const bodyEl = backdrop.querySelector("#fnos-ver-body");
    const qInput = backdrop.querySelector("#fnos-ver-q");
    let verReq = 0;

    const loadVersions = async (qStr) => {
      const q = (qStr || "").trim();
      if (!q || !bodyEl?.isConnected) return;
      const reqId = ++verReq;
      bodyEl.innerHTML = Array.from({ length: 4 }).map(() => `
        <div class="fnos-skel-row">
          <div class="fnos-skel" style="width:44px;height:44px;border-radius:8px;flex-shrink:0;"></div>
          <div style="flex:1;display:flex;flex-direction:column;gap:6px;">
            <div class="fnos-skel" style="width:48%;height:13px;"></div>
            <div class="fnos-skel" style="width:34%;height:11px;"></div>
          </div>
          <div class="fnos-skel" style="width:110px;height:28px;border-radius:999px;"></div>
        </div>
      `).join("");
      try {
        const params = new URLSearchParams({
          q,
          sources: "KuwoMusicClient,NeteaseMusicClient,KugouMusicClient",
          prefer_original: "1",
          target_title: cleanTitle,
          target_artist: firstArtist,
        });
        const res = await api(`/music/api/ext/online/search?${params.toString()}`);
        if (reqId !== verReq || !bodyEl.isConnected) return;
        const items = res.results || [];
        if (!items.length) {
          bodyEl.innerHTML = `<div style="text-align:center;padding:30px 12px;font-size:13px;color:var(--fnos-txt-2,#9ca3af);">暂未搜到其他可用版本，可尝试调整上方关键词</div>`;
          return;
        }
        bodyEl.innerHTML = items.map((it, idx) => `
          <div class="fnos-ver-item">
            ${renderCoverBox({
              src: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
              cls: "fnos-m-cover",
            })}
            <div class="fnos-ver-item-meta">
              <div class="fnos-ver-item-name">${renderVersionBadgeHtml(it)}${esc(it.song_name)}</div>
              <div class="fnos-ver-item-sub">${esc(it.singers)}${it.album ? ` · 《${esc(it.album)}》` : ""}${it.version_reason ? ` · ${esc(it.version_reason)}` : ""}</div>
              <div class="fnos-ver-item-tags">
                <span class="fnos-m-tag ${it.is_lossless ? "flac" : ""}">${esc((it.ext || "").toUpperCase())}</span>
                <span class="fnos-m-tag">${esc(it.source_label)}</span>
                ${it.file_size ? `<span class="fnos-m-tag">${esc(it.file_size)}</span>` : ""}
                ${it.duration ? `<span class="fnos-m-tag">${esc(it.duration)}</span>` : ""}
              </div>
            </div>
            <div class="fnos-ver-item-acts">
              <button type="button" class="fnos-m-btn ver-preview" data-i="${idx}" title="试听该版本">${SVG_PLAY}<span>试听</span></button>
              ${track.isVirtual
                ? `<button type="button" class="fnos-m-btn primary ver-switch" data-i="${idx}" title="切换为此版本进行播放与入库"><span>选用</span></button>
                   <button type="button" class="fnos-m-btn ver-dl-exact" data-i="${idx}" title="按此版本下载入库">${SVG_CLOUD_DL}</button>`
                : `<button type="button" class="fnos-m-btn amber ver-replace-local" data-i="${idx}" title="下载此版本并把原文件移入回收站">${SVG_REPLACE}<span>替换</span></button>
                   <button type="button" class="fnos-m-btn ver-dl-exact" data-i="${idx}" title="保留旧文件并另存此版本到曲库">${SVG_CLOUD_DL}</button>`
              }
            </div>
          </div>
        `).join("");

        bodyEl.querySelectorAll(".ver-preview").forEach((b) => {
          b.addEventListener("click", () => {
            const it = items[Number(b.dataset.i)];
            if (it) previewOnlineTrack(it);
          });
        });

        bodyEl.querySelectorAll(".ver-switch").forEach((b) => {
          b.addEventListener("click", async () => {
            const it = items[Number(b.dataset.i)];
            if (!it?.tid) return;
            b.disabled = true;
            b.textContent = "切换中...";
            try {
              await api("/music/api/ext/online/select-version", {
                method: "POST",
                body: JSON.stringify({ vguid: track.id, tid: it.tid }),
              });
              const tagLabel = `${(it.source_label || "在线").replace("无损", "")} ${(it.ext || "flac").toUpperCase()}`.trim();
              lruMapSet(selectedVersionLabels, track.id, tagLabel, CACHE_LABEL_MAX);
              document.querySelectorAll(`button.fnos-ver-btn[data-track-id="${CSS.escape(track.id)}"]`).forEach((btnEl) => {
                btnEl.classList.add("has-custom");
                btnEl.innerHTML = `${SVG_VERSIONS}<span>${esc(tagLabel)}</span>`;
                btnEl.title = `当前已选版本：${it.song_name} (${tagLabel})，点击可继续切换`;
              });
              const activeId = getTrimPlayerStore()?.getState()?.currentTrack?.id || "";
              if (activeId && activeId === track.id) {
                playInNativePlayer({
                  id: track.id,
                  title: it.song_name || track.title,
                  artist: it.singers || track.artist,
                  album: it.album || track.album,
                  format: it.ext || "flac",
                  duration: Number(it.duration_s) || 0,
                  coverUrl: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
                  url: `/music/api/v1/track/stream?guid=${encodeURIComponent(track.id)}&_raw=1&_v=${Date.now()}`,
                });
                toast(`已切换并播放版本：${it.song_name} · ${tagLabel}`);
              } else {
                toast(`已将《${track.title}》切换为 ${tagLabel} 版本`);
              }
              dismiss();
            } catch (e) {
              b.disabled = false;
              b.textContent = "选用";
              toast("切换版本失败: " + e.message, true);
            }
          });
        });

        bodyEl.querySelectorAll(".ver-dl-exact").forEach((b) => {
          b.addEventListener("click", async () => {
            const it = items[Number(b.dataset.i)];
            if (!it?.tid) return;
            b.disabled = true;
            const orig = b.innerHTML;
            b.textContent = "...";
            try {
              const dl = await api("/music/api/ext/online/download", {
                method: "POST",
                body: JSON.stringify({
                  vguid: track.isVirtual ? track.id : "",
                  tid: it.tid,
                  exact_tid: true,
                  target_dir: selectedDownloadDir || "",
                  new_subdir: selectedDownloadSubdir || "",
                }),
              });
              const dlIndexed = Boolean(dl.indexed || dl.already_in_library);
              if (track.isVirtual && dlIndexed) {
                boundedSetAdd(downloadedVguids, track.id, CACHE_VGUID_MAX);
                document.querySelectorAll(`button.fnos-pl-dl-btn[data-vguid="${CSS.escape(track.id)}"]`).forEach((rb) => paintPlaylistDownloadButton(rb, track.id));
              }
              b.innerHTML = SVG_CHECK;
              b.classList.add("green");
              toast(dlIndexed ? `已按所选版本下载入库《${dl.title || it.song_name}》至 ${dl.dir || "曲库"}` : `《${dl.title || it.song_name}》已下载至 ${dl.dir || "曲库"}，飞牛正在建立索引`);
              auditCache = null;
              loadQualityMap();
              await loadDirs();
            } catch (e) {
              b.disabled = false;
              b.innerHTML = orig;
              toast("下载失败: " + e.message, true);
            }
          });
        });

        bodyEl.querySelectorAll(".ver-replace-local").forEach((b) => {
          b.addEventListener("click", async () => {
            const it = items[Number(b.dataset.i)];
            if (!it?.tid || !track.id) return;
            b.disabled = true;
            b.textContent = "替换中...";
            try {
              const result = await api("/music/api/ext/library/replace", {
                method: "POST",
                body: JSON.stringify({
                  old_guid: track.id,
                  tid: it.tid,
                  permanent: false,
                }),
              });
              toast(result.indexed ? `已替换为《${it.song_name}》(${(it.ext || "").toUpperCase()})` : "版本替换完成，曲库正在刷新索引");
              auditCache = null;
              loadQualityMap();
              dismiss();
            } catch (e) {
              b.disabled = false;
              b.innerHTML = `${SVG_REPLACE}<span>替换</span>`;
              toast("替换失败: " + e.message, true);
            }
          });
        });
      } catch (e) {
        if (reqId !== verReq || !bodyEl.isConnected) return;
        bodyEl.innerHTML = `<div class="fnos-err-pill"><span style="font-size:13px;">搜索版本失败：${esc(e.message)}</span></div>`;
      }
    };

    backdrop.querySelector("#fnos-ver-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      loadVersions(qInput?.value || "");
    });
    loadVersions(initQuery);
  }

  function paintPlaylistDownloadButton(btn, trackId) {
    if (!btn) return;
    if (downloadingVguids.has(trackId)) {
      btn.disabled = true;
      btn.classList.remove("is-done");
      btn.textContent = "正在入库...";
      btn.title = "正在匹配并下载入库到 NAS";
    } else if (downloadedVguids.has(trackId)) {
      btn.disabled = true;
      btn.classList.add("is-done");
      btn.innerHTML = `${SVG_CHECK}<span>已入库</span>`;
      btn.title = "已在曲库中";
    } else {
      btn.disabled = false;
      btn.classList.remove("is-done");
      btn.innerHTML = `${SVG_CLOUD_DL}<span>下载入库</span>`;
      btn.title = "下载入库";
    }
  }

  async function downloadPlaylistTrack(track, btn) {
    const tg = track?.id || "";
    if (!tg || downloadingVguids.has(tg) || downloadedVguids.has(tg)) return false;
    downloadingVguids.add(tg);
    paintPlaylistDownloadButton(btn, tg);
    try {
      const dl = await api("/music/api/ext/online/download", {
        method: "POST",
        body: JSON.stringify({
          vguid: tg,
          target_dir: selectedDownloadDir || "",
          new_subdir: selectedDownloadSubdir || "",
        }),
      });
      downloadingVguids.delete(tg);
      const isIndexed = Boolean(dl.indexed || dl.already_in_library);
      if (isIndexed) markTrackInLibrary(tg, dl.title || track.title || "", dl.artist || track.artist || "");
      paintPlaylistDownloadButton(btn, tg);
      if (dl.already_in_library) {
        toast(`《${dl.title || track.title || "曲目"}》已在曲库中`);
      } else if (dl.indexed) {
        toast(`已下载《${dl.title || track.title || "曲目"}》至 ${dl.dir || "曲库"}`);
      } else {
        toast(`《${dl.title || track.title || "曲目"}》已下载至 ${dl.dir || "曲库"}，飞牛正在建立索引`);
      }
      auditCache = null;
      loadQualityMap();
      return isIndexed;
    } catch (e) {
      downloadingVguids.delete(tg);
      paintPlaylistDownloadButton(btn, tg);
      toast("下载失败: " + e.message, true);
      return false;
    }
  }

  function closeSimilarTracksModal() {
    document.getElementById("fnos-sim-backdrop")?.remove();
  }

  function buildSimilarQueueTrack(it) {
    if (it?.in_library && it.local_guid) {
      return {
        id: it.local_guid,
        title: it.song_name || "",
        artist: it.singers || "",
        album: it.album || "",
        format: it.local_suffix || it.ext || "flac",
        duration: Number(it.duration_s) || 0,
        coverUrl: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
        url: `/music/api/v1/track/stream?guid=${encodeURIComponent(it.local_guid)}`,
      };
    }
    const id = onlinePreviewPrefix + it.tid;
    return {
      id,
      title: it.song_name || "",
      artist: it.singers || "",
      album: it.album || "",
      format: it.ext || "flac",
      duration: Number(it.duration_s) || 0,
      coverUrl: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
      url: `/music/api/v1/track/stream?guid=${encodeURIComponent(id)}&_raw=1`,
    };
  }

  async function openSimilarTracksModal(track) {
    if (!track?.title) return;
    closeTrackVersionModal();
    closeSimilarTracksModal();

    const backdrop = document.createElement("div");
    backdrop.id = "fnos-sim-backdrop";
    backdrop.className = "fnos-ver-backdrop";
    backdrop.innerHTML = `
      <div class="fnos-ver-modal" style="width:min(680px, 100%);" role="dialog" aria-modal="true" aria-label="查找类似音乐">
        <div class="fnos-ver-head">
          <div style="min-width:0;">
            <div class="fnos-ver-title">相似音乐 · ${esc(track.title)}</div>
            <div class="fnos-ver-sub">${esc(track.artist || "未知歌手")}${track.album ? ` · ${esc(track.album)}` : ""}</div>
          </div>
          <button type="button" class="fnos-ver-close" aria-label="关闭">✕</button>
        </div>
        <div class="fnos-sim-bar">
          <div class="fnos-sim-tabs">
            <button type="button" class="fnos-sim-tab active" data-mode="graph">图谱相似（快速）</button>
            <button type="button" class="fnos-sim-tab" data-mode="ai">${SVG_SPARK}<span>AI 深度挖掘</span></button>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span id="fnos-sim-meta" style="font-size:12px;color:var(--fnos-txt-2,#9ca3af);"></span>
            <button type="button" class="fnos-m-btn primary" id="fnos-sim-play-all" style="height:30px;padding:0 12px;" disabled>${SVG_PLAY}<span>播放全部</span></button>
          </div>
        </div>
        <div class="fnos-ver-body" id="fnos-sim-body"></div>
      </div>
    `;
    document.body.appendChild(backdrop);

    const dismiss = () => {
      closeSimilarTracksModal();
      document.removeEventListener("keydown", onEsc, true);
    };
    const onEsc = (e) => {
      if (e.key === "Escape") dismiss();
    };
    document.addEventListener("keydown", onEsc, true);
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) dismiss();
    });
    backdrop.querySelector(".fnos-ver-close")?.addEventListener("click", dismiss);

    const bodyEl = backdrop.querySelector("#fnos-sim-body");
    const metaEl = backdrop.querySelector("#fnos-sim-meta");
    const playAllBtn = backdrop.querySelector("#fnos-sim-play-all");
    const tabBtns = Array.from(backdrop.querySelectorAll(".fnos-sim-tab"));
    const modeCache = {};
    let activeMode = "graph";
    let curResults = [];
    let reqSeq = 0;

    const renderSkeleton = (hintText) => {
      bodyEl.innerHTML = `
        <div style="font-size:12px;color:var(--fnos-txt-2,#9ca3af);margin-bottom:10px;">${esc(hintText)}</div>
        ${Array.from({ length: 6 }).map(() => `
          <div class="fnos-skel-row">
            <div class="fnos-skel" style="width:44px;height:44px;border-radius:8px;flex-shrink:0;"></div>
            <div style="flex:1;display:flex;flex-direction:column;gap:6px;">
              <div class="fnos-skel" style="width:46%;height:13px;"></div>
              <div class="fnos-skel" style="width:34%;height:11px;"></div>
            </div>
            <div class="fnos-skel" style="width:128px;height:28px;border-radius:999px;"></div>
          </div>
        `).join("")}
      `;
    };

    const renderList = (mode, data) => {
      const results = Array.isArray(data?.results) ? data.results : [];
      curResults = results;
      playAllBtn.disabled = results.length === 0;
      if (mode === "ai") {
        metaEl.textContent = results.length ? `AI 匹配 ${results.length} 首` : "";
      } else {
        metaEl.textContent = results.length ? `共 ${results.length} 首` : "";
      }
      if (!results.length) {
        bodyEl.innerHTML = `<div class="fnos-m-card" style="text-align:center;color:var(--fnos-txt-2,#9ca3af);padding:26px;">未找到足够相似的曲目，可尝试点击右上角「AI 深度挖掘」。</div>`;
        return;
      }
      const summaryHtml = (mode === "ai" && data?.style_summary)
        ? `<div class="fnos-sim-summary">${SVG_SPARK}<span>${esc(data.style_summary)}</span></div>`
        : "";
      bodyEl.innerHTML = `
        ${summaryHtml}
        <div style="display:flex;flex-direction:column;gap:8px;">
          ${results.map((it, idx) => `
            <div class="fnos-m-track">
              ${renderCoverBox({
                src: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
                cls: "fnos-m-cover",
              })}
              <div style="flex:1;min-width:0;">
                <div style="font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                  ${esc(it.song_name)}
                </div>
                <div style="font-size:11.5px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                  ${esc(it.singers)}${it.album ? ` · 《${esc(it.album)}》` : ""}
                </div>
                <div style="margin-top:4px;display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                  ${it.in_library ? `<span class="fnos-m-tag" style="color:var(--fnos-green-txt,#4ade80);border-color:rgba(74,222,128,0.4);">已在曲库</span>` : ""}
                  ${it.duration ? `<span class="fnos-m-tag">${esc(it.duration)}</span>` : ""}
                  ${it.reason ? `<span class="fnos-sim-reason" title="${esc(it.reason)}">${esc(it.reason)}</span>` : ""}
                </div>
              </div>
              <div class="fnos-result-actions">
                <button type="button" class="fnos-m-btn sim-play" data-i="${idx}">${SVG_PLAY}<span>${it.in_library && it.local_guid ? "播放本地" : "试听"}</span></button>
                <button type="button" class="fnos-m-btn ${it.in_library ? "green" : ""} sim-lib" data-i="${idx}" title="${it.in_library ? "已在本地音乐库中" : "仅下载无损文件入库，不收藏"}">${it.in_library ? `${SVG_CHECK}<span>已入库</span>` : `${SVG_CLOUD_DL}<span>入库</span>`}</button>
                <button type="button" class="fnos-m-btn sim-fav" data-i="${idx}" title="下载入库并收藏">${SVG_HEART}<span>收藏</span></button>
                <button type="button" class="fnos-m-btn sim-ver" data-i="${idx}" title="查看并切换其他版本">${SVG_VERSIONS}</button>
                <button type="button" class="fnos-m-btn sim-more" data-i="${idx}" title="以这首歌继续查找类似音乐">${SVG_SPARK}</button>
              </div>
            </div>
          `).join("")}
        </div>
      `;

      bodyEl.querySelectorAll(".sim-play").forEach((b) => {
        b.addEventListener("click", () => {
          const it = results[Number(b.dataset.i)];
          if (!it) return;
          if (it.in_library && it.local_guid) {
            playInNativePlayer(buildSimilarQueueTrack(it));
          } else {
            previewOnlineTrack(it);
          }
        });
      });

      bodyEl.querySelectorAll(".sim-lib").forEach((b) => {
        b.addEventListener("click", async () => {
          const it = results[Number(b.dataset.i)];
          if (!it?.tid || it.in_library) return;
          const vguid = onlinePreviewPrefix + it.tid;
          b.disabled = true;
          b.textContent = "入库中...";
          const ok = await downloadPlaylistTrack({ id: vguid, title: it.song_name || "", artist: it.singers || "" }, null);
          if (ok) {
            it.in_library = true;
            markTrackInLibrary(vguid, it.song_name || "", it.singers || "");
            b.className = "fnos-m-btn green sim-lib";
            b.innerHTML = `${SVG_CHECK}<span>已入库</span>`;
          } else {
            b.disabled = false;
            b.innerHTML = `${SVG_CLOUD_DL}<span>入库</span>`;
          }
        });
      });

      bodyEl.querySelectorAll(".sim-fav").forEach((b) => {
        b.addEventListener("click", async () => {
          const it = results[Number(b.dataset.i)];
          if (!it?.tid) return;
          const origHtml = b.innerHTML;
          b.disabled = true;
          b.textContent = "收藏中...";
          try {
            const trackGUID = (it.in_library && it.local_guid) ? it.local_guid : (onlinePreviewPrefix + it.tid);
            const res = await fetch("/music/api/v1/favorite-track/create", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ trackGUID, ...(trackGUID.startsWith("fnos-") ? {waitForResult:true} : {}) }),
            });
            const j = await res.json().catch(() => ({}));
            if (!res.ok || (j && j.code !== 0)) throw new Error(j?.msg || `HTTP ${res.status}`);
            it.in_library = true;
            if (j?.localGuid) it.local_guid = j.localGuid;
            b.className = "fnos-m-btn green sim-fav";
            b.textContent = "已收藏";
            const card = b.closest(".fnos-m-track");
            const libBtn = card?.querySelector(".sim-lib");
            if (libBtn) {
              libBtn.disabled = true;
              libBtn.className = "fnos-m-btn green sim-lib";
              libBtn.innerHTML = `${SVG_CHECK}<span>已入库</span>`;
            }
            toast(`已入库并收藏《${it.song_name}》`);
            auditCache = null;
            loadQualityMap();
          } catch (e) {
            b.disabled = false;
            b.innerHTML = origHtml;
            toast("收藏失败: " + e.message, true);
          }
        });
      });

      bodyEl.querySelectorAll(".sim-ver").forEach((b) => {
        b.addEventListener("click", () => {
          const it = results[Number(b.dataset.i)];
          if (!it) return;
          const useLocal = Boolean(it.in_library && it.local_guid);
          openTrackVersionModal({
            id: useLocal ? String(it.local_guid) : (onlinePreviewPrefix + it.tid),
            isVirtual: !useLocal,
            title: it.song_name || "",
            artist: it.singers || "",
            album: it.album || "",
          }, b);
        });
      });

      bodyEl.querySelectorAll(".sim-more").forEach((b) => {
        b.addEventListener("click", () => {
          const it = results[Number(b.dataset.i)];
          if (!it) return;
          const useLocal = Boolean(it.in_library && it.local_guid);
          openSimilarTracksModal({
            id: useLocal ? String(it.local_guid) : (onlinePreviewPrefix + it.tid),
            isVirtual: !useLocal,
            title: it.song_name || "",
            artist: it.singers || "",
            album: it.album || "",
          });
        });
      });
    };

    const loadMode = async (mode) => {
      activeMode = mode;
      tabBtns.forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === mode));
      if (modeCache[mode]) {
        renderList(mode, modeCache[mode]);
        return;
      }
      const mySeq = ++reqSeq;
      playAllBtn.disabled = true;
      metaEl.textContent = mode === "ai" ? "分析中..." : "查找中...";
      renderSkeleton(
        mode === "ai"
          ? "正在调用本地 OpenCodex 分析曲风并匹配音源…"
          : "正在根据全网相似图谱快速检索…"
      );
      try {
        const params = new URLSearchParams({
          title: track.title || "",
          artist: track.artist || "",
          album: track.album || "",
          mode,
        });
        if (track.id && !track.isVirtual) params.set("guid", track.id);
        if (mode === "ai" && Array.isArray(modeCache.graph?.results) && modeCache.graph.results.length) {
          params.set("exclude", modeCache.graph.results.slice(0, 12).map((x) => x.song_name).filter(Boolean).join(","));
        }
        const res = await api(`/music/api/ext/online/similar?${params.toString()}`);
        if (mySeq !== reqSeq || !bodyEl?.isConnected || activeMode !== mode) return;
        if (res && res.ok === false) {
          throw new Error(res.error || "相似音乐加载失败");
        }
        modeCache[mode] = res;
        renderList(mode, res);
      } catch (e) {
        if (mySeq !== reqSeq || !bodyEl?.isConnected || activeMode !== mode) return;
        metaEl.textContent = "";
        bodyEl.innerHTML = `<div class="fnos-err-pill"><span style="font-size:13px;">${esc(e.message || "加载失败")}</span><button type="button" class="fnos-m-btn" id="fnos-sim-retry">重试</button></div>`;
        bodyEl.querySelector("#fnos-sim-retry")?.addEventListener("click", () => loadMode(mode));
      }
    };

    tabBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        const m = btn.dataset.mode;
        if (!m || m === activeMode) return;
        loadMode(m);
      });
    });

    playAllBtn.addEventListener("click", () => {
      if (!curResults.length) return;
      try {
        const st = getTrimPlayerStore()?.getState();
        if (!st) throw new Error("飞牛播放器尚未就绪");
        const qTracks = curResults.map(buildSimilarQueueTrack);
        if (typeof st.setQueueAndPlay === "function") {
          st.setQueueAndPlay(qTracks, 0);
        } else {
          st.addAndPlayTrack(qTracks[0]);
        }
        toast(`开始播放 ${qTracks.length} 首相似音乐`);
      } catch (e) {
        toast("播放失败: " + e.message, true);
      }
    });

    loadMode("graph");
  }

  let lastMenuTrack = null;
  function bindMenuTrackCapture() {
    if (window.__fnosMenuTrackBound) return;
    window.__fnosMenuTrackBound = true;
    const captureFromTarget = (target, fromMoreBtn = false) => {
      const colInfo = currentVirtualCollection();
      let tr = null;
      const rowEl = target?.closest?.("main div.group.relative.grid");
      if (rowEl) {
        tr = extractTrackFromElement(rowEl, colInfo);
      }
      if (!tr && target) {
        tr = extractTrackFromElement(target, colInfo);
      }
      if (!tr && fromMoreBtn) {
        // Player bar / Now Playing fallback: use live currentTrack from native store
        const inPlayerSurface = Boolean(
          target?.closest?.(".music-player-glass, [data-music-player], footer")
          || !target?.closest?.("main")
        );
        if (inPlayerSurface) {
          const cur = getTrimPlayerStore()?.getState?.()?.currentTrack;
          tr = normalizeTrackObj(cur);
        }
      }
      if (tr && tr.id) {
        lastMenuTrack = { ...tr, ts: Date.now() };
      } else {
        // Anti-stale guard: never leak a previous track into a new menu!
        lastMenuTrack = null;
      }
    };
    const onTrigger = (e) => {
      const moreBtn = e.target?.closest?.("button[aria-label*='更多'], button[aria-label*='more' i]");
      if (moreBtn) captureFromTarget(moreBtn, true);
    };
    document.addEventListener("pointerdown", onTrigger, true);
    document.addEventListener("mousedown", onTrigger, true);
    document.addEventListener("click", onTrigger, true);
    document.addEventListener("contextmenu", (e) => captureFromTarget(e.target, false), true);
    window.addEventListener("popstate", () => { lastMenuTrack = null; });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") lastMenuTrack = null;
    }, true);
  }

  function closeOpenTrackMenus() {
    try {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
    } catch {}
    try {
      document.body.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, cancelable: true }));
      document.body.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    } catch {}
  }

  function cloneOfficialMenuItem(sample, extraCls, svgMarkup, labelText, titleText = "") {
    const el = sample.cloneNode(true);
    const cleanedClass = String(el.getAttribute("class") || "")
      .split(/\s+/)
      .filter((c) => c && !/active|hover|highlight|focus|open|selected/i.test(c))
      .join(" ");
    el.setAttribute("class", `${cleanedClass} ${extraCls}`.trim());
    el.removeAttribute("id");
    el.removeAttribute("aria-haspopup");
    el.removeAttribute("aria-expanded");
    el.removeAttribute("aria-controls");
    if (titleText) el.title = titleText;
    else el.removeAttribute("title");

    // Replace icon SVG while preserving exact official class/size/stroke conventions
    const origSvg = el.querySelector("svg");
    if (origSvg && svgMarkup) {
      const tpl = document.createElement("template");
      tpl.innerHTML = svgMarkup.trim();
      const newSvg = tpl.content.querySelector("svg");
      if (newSvg) {
        const origCls = origSvg.getAttribute("class");
        if (origCls !== null) newSvg.setAttribute("class", origCls);
        const origStyle = origSvg.getAttribute("style");
        if (origStyle !== null) newSvg.setAttribute("style", origStyle);
        const origW = origSvg.getAttribute("width");
        const origH = origSvg.getAttribute("height");
        if (origW !== null) newSvg.setAttribute("width", origW);
        else newSvg.removeAttribute("width");
        if (origH !== null) newSvg.setAttribute("height", origH);
        else newSvg.removeAttribute("height");
        newSvg.setAttribute("stroke-width", origSvg.getAttribute("stroke-width") || "1.6");
        origSvg.replaceWith(newSvg);
      }
    }

    // Replace first non-empty text node in place so official wrapper spans/fonts/sizes stay intact
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
    let replaced = false;
    let node;
    while ((node = walker.nextNode())) {
      if (String(node.nodeValue || "").trim()) {
        if (!replaced) {
          node.nodeValue = labelText;
          replaced = true;
        } else {
          node.nodeValue = "";
        }
      }
    }
    if (!replaced) {
      const sp = document.createElement("span");
      sp.textContent = labelText;
      el.appendChild(sp);
    }

    ["pointerdown", "mousedown"].forEach((ev) => {
      el.addEventListener(ev, (e) => e.stopPropagation());
    });
    return el;
  }

  function ensureTrackContextMenuItem() {
    const tr = lastMenuTrack;
    if (!tr || Date.now() - tr.ts > 12000) return;
    const menus = document.querySelectorAll('[role="menu"], .semi-dropdown-menu');
    menus.forEach((menu) => {
      const items = Array.from(menu.querySelectorAll('[role="menuitem"], .semi-dropdown-item, li, button'))
        .filter((el) => el.parentElement === menu || el.closest('[role="menu"], .semi-dropdown-menu') === menu);
      const txt = (el) => String(el.textContent || "").trim();
      const hasTrackActions = items.some((el) => /加入播放列表|下一首播放|添加到歌单/.test(txt(el)));
      if (!hasTrackActions) return;
      const anchor = items.find((el) => /添加到歌单/.test(txt(el)))
        || items.find((el) => /取消收藏|收藏/.test(txt(el)))
        || items.find((el) => /加入播放列表/.test(txt(el)));
      const sample = items.find((el) => /^(加入播放列表|下一首播放|收藏|取消收藏|查看专辑|查看歌手)$/.test(txt(el)))
        || items.find((el) => /加入播放列表|下一首播放/.test(txt(el)))
        || anchor;
      if (!anchor || !sample || !anchor.parentElement) return;

      let insertAfter = anchor;
      if (tr.isVirtual) {
        let libItem = menu.querySelector(".fnos-menu-add-lib");
        if (!libItem) {
          const tg = tr.id;
          const isBusy = downloadingVguids.has(tg);
          const isDone = isTrackMarkedInLibrary(tg, tr.title, tr.artist) || tr.inLibrary === true;
          const iconSvg = isDone ? SVG_CHECK : SVG_CLOUD_DL;
          const label = isBusy ? "下载入库中..." : (isDone ? "已在音乐库" : "加入音乐库");
          const tip = isBusy
            ? "正在下载无损文件入库到 NAS"
            : (isDone ? "已在本地音乐库中" : "仅下载无损文件入库到 NAS，不加入收藏");
          libItem = cloneOfficialMenuItem(sample, "fnos-menu-add-lib", iconSvg, label, tip);
          if (isBusy || isDone) libItem.classList.add("is-disabled");
          libItem.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            if (isBusy || isDone) return;
            closeOpenTrackMenus();
            toast(`正在下载《${tr.title || "曲目"}》入库（不收藏）…`);
            const rowBtn = document.querySelector(`button.fnos-pl-dl-btn[data-vguid="${CSS.escape(tg)}"]`);
            downloadPlaylistTrack({ id: tg, title: tr.title || "" }, rowBtn);
          });
          anchor.parentElement.insertBefore(libItem, anchor.nextSibling);
        }
        insertAfter = libItem;
      }

      let simItem = menu.querySelector(".fnos-menu-similar");
      if (!simItem) {
        simItem = cloneOfficialMenuItem(
          sample,
          "fnos-menu-similar",
          SVG_SPARK,
          "查找类似音乐",
          "根据曲风与听众图谱查找类似歌曲（可选 AI 深度挖掘）"
        );
        simItem.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          closeOpenTrackMenus();
          openSimilarTracksModal(tr);
        });
        insertAfter.parentElement.insertBefore(simItem, insertAfter.nextSibling);
      }
      if (!menu.querySelector(".fnos-menu-version")) {
        const verItem = cloneOfficialMenuItem(
          sample,
          "fnos-menu-version",
          SVG_VERSIONS,
          "切换版本",
          "查看并切换该歌曲的其他版本 / 无损替换"
        );
        verItem.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          closeOpenTrackMenus();
          openTrackVersionModal(tr, null);
        });
        simItem.parentElement.insertBefore(verItem, simItem.nextSibling);
      }
    });
  }

  function ensureNativePlaylistDownloadUi() {
    if (pageOpen) {
      document.getElementById("fnos-pl-dl-all-btn")?.remove();
      return;
    }
    const colInfo = currentVirtualCollection();
    const rows = document.querySelectorAll("main div.group.relative.grid");
    let firstTrackList = null;
    const virtualTargets = [];

    // Update sticky track list headers to display "版本" right of "格式"
    document.querySelectorAll("main div.grid.items-center.border-b").forEach((hdr) => {
      const children = Array.from(hdr.children).filter((el) => !el.classList.contains("fnos-ver-col-hdr"));
      const fmtHdr = children.find((el) => el.textContent?.trim() === "格式");
      if (!fmtHdr || !applyVersionGridColumns(hdr)) {
        hdr.querySelector(".fnos-ver-col-hdr")?.remove();
        return;
      }
      const trailingHdr = children[children.length - 1];
      if (trailingHdr && trailingHdr !== fmtHdr) trailingHdr.style.order = "9";
      let verHdr = hdr.querySelector(".fnos-ver-col-hdr");
      if (!verHdr) {
        verHdr = document.createElement("div");
        verHdr.className = "min-w-0 text-left fnos-ver-col-hdr";
        verHdr.textContent = "版本";
        verHdr.style.order = "8";
        hdr.appendChild(verHdr);
      }
    });

    rows.forEach((rowEl) => {
      if (!firstTrackList) {
        const fiberKey = Object.getOwnPropertyNames(rowEl).find((name) => name.startsWith("__reactFiber$"));
        for (let node = fiberKey ? rowEl[fiberKey] : null, d = 0; node && d < 16; node = node.return, d++) {
          const tlist = node.memoizedProps?.tracks;
          if (Array.isArray(tlist) && tlist.length > 0) { firstTrackList = tlist; break; }
        }
      }

      const anyTrack = extractAnyRowTrack(rowEl, colInfo);
      const tr = (anyTrack && anyTrack.isVirtual) ? anyTrack : null;

      // Version column right of 格式 (when format column is visible in grid)
      const reactChildren = Array.from(rowEl.children).filter((el) => !el.classList.contains("fnos-ver-cell"));
      const actionCell = reactChildren.find((el) => el.querySelector?.("button[aria-label*='更多'], button[aria-label*='more' i]"))
        || reactChildren[reactChildren.length - 1];
      const hasFormatCol = applyVersionGridColumns(rowEl);
      if (hasFormatCol && anyTrack && actionCell) {
        const rawActOrder = Number(actionCell.dataset.fnosOrigOrder || actionCell.style.order || (reactChildren.length - 1));
        if (!actionCell.dataset.fnosOrigOrder && !Number.isNaN(rawActOrder)) {
          actionCell.dataset.fnosOrigOrder = String(rawActOrder);
        }
        const origActOrder = Number(actionCell.dataset.fnosOrigOrder || 7);
        actionCell.style.order = String(origActOrder + 1);

        let verCell = rowEl.querySelector(":scope > .fnos-ver-cell");
        if (!verCell) {
          verCell = document.createElement("div");
          verCell.className = "fnos-ver-cell";
          rowEl.appendChild(verCell);
        }
        verCell.style.order = String(origActOrder);

        let verBtn = verCell.querySelector("button.fnos-ver-btn");
        if (!verBtn) {
          verBtn = document.createElement("button");
          verBtn.type = "button";
          verBtn.className = "fnos-ver-btn";
          ["mousedown", "dblclick"].forEach((ev) => verBtn.addEventListener(ev, (e) => e.stopPropagation()));
          verBtn.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            const rowTrack = extractAnyRowTrack(rowEl, currentVirtualCollection());
            if (rowTrack) openTrackVersionModal(rowTrack, verBtn);
          });
          verCell.appendChild(verBtn);
        }
        verBtn.dataset.trackId = anyTrack.id;
        const customLbl = lruMapGet(selectedVersionLabels, anyTrack.id);
        if (customLbl) {
          verBtn.classList.add("has-custom");
          verBtn.innerHTML = `${SVG_VERSIONS}<span>${esc(customLbl)}</span>`;
          verBtn.title = `当前已选版本：${customLbl}，点击切换其他版本`;
        } else {
          verBtn.classList.remove("has-custom");
          verBtn.innerHTML = `${SVG_VERSIONS}<span>切换版本</span>`;
          verBtn.title = "查看并切换该歌曲的其他版本";
        }
      } else {
        rowEl.querySelector(":scope > .fnos-ver-cell")?.remove();
      }

      const sizeCell = reactChildren.find((el) => el.style && String(el.style.order) === "5")
        || reactChildren.find((el) => el.textContent?.trim() === "--");

      if (!tr) {
        // Clean up recycled React virtualized rows if now showing a local NAS track
        if (sizeCell) {
          sizeCell.querySelector("button.fnos-pl-dl-btn")?.remove();
          sizeCell.classList.remove("fnos-pl-size-cell", "fnos-pl-blank");
        }
        return;
      }

      if (tr.inLibrary) boundedSetAdd(downloadedVguids, tr.id, CACHE_VGUID_MAX);
      if ((tr.id.startsWith("fnos-ch-") || tr.id.startsWith("fnos-preview-")) && !downloadedVguids.has(tr.id)) {
        virtualTargets.push({ id: tr.id, title: tr.title });
      }

      if (!sizeCell) return;
      if (tr.id.startsWith("fnos-preview-") && sizeCell.textContent?.trim() !== "--") return;
      sizeCell.classList.add("fnos-pl-size-cell", "fnos-pl-blank");

      let dlBtn = sizeCell.querySelector("button.fnos-pl-dl-btn");
      if (!dlBtn) {
        dlBtn = document.createElement("button");
        dlBtn.type = "button";
        dlBtn.className = "fnos-pl-dl-btn";
        ["mousedown", "dblclick"].forEach((ev) => dlBtn.addEventListener(ev, (e) => e.stopPropagation()));
        dlBtn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          const curGuid = dlBtn.dataset.vguid || "";
          const curTitle = dlBtn.dataset.title || "";
          if (!curGuid) return;
          downloadPlaylistTrack({ id: curGuid, title: curTitle }, dlBtn);
        });
        sizeCell.appendChild(dlBtn);
      }
      dlBtn.dataset.vguid = tr.id;
      dlBtn.dataset.title = tr.title;
      paintPlaylistDownloadButton(dlBtn, tr.id);
    });

    const hasVirtualFromList = Array.isArray(firstTrackList) && firstTrackList.some((t) => {
      const gid = String(t?.id || t?.guid || "");
      return gid.startsWith("fnos-ch-") || gid.startsWith("fnos-preview-");
    });
    const isVirtualRoute = colInfo && (colInfo.kind === "playlist" || colInfo.guid.startsWith("fnos-oa-"));
    if (!isVirtualRoute && !hasVirtualFromList && virtualTargets.length === 0) {
      document.getElementById("fnos-pl-dl-all-btn")?.remove();
      return;
    }

    // Add batch download button in outer flex action toolbar (playlists & artist pages)
    const playAllBtn = Array.from(document.querySelectorAll("main button")).find((b) =>
      /播放全部/.test(b.textContent || "")
    );
    const primaryWrap = playAllBtn?.closest("[data-primary-action-visible]");
    const bar = primaryWrap?.parentElement || playAllBtn?.parentElement;
    const existingAllBtn = document.getElementById("fnos-pl-dl-all-btn");
    if (bar && existingAllBtn && existingAllBtn.parentElement !== bar) {
      bar.appendChild(existingAllBtn);
    }
    if (bar && !existingAllBtn) {
      const allBtn = document.createElement("button");
      allBtn.type = "button";
      allBtn.id = "fnos-pl-dl-all-btn";
      allBtn.className = "fnos-pl-dl-all-btn";
      allBtn.innerHTML = `${SVG_CLOUD_DL}<span>全部下载入库</span>`;
      allBtn.title = "将当前列表未入库在线曲目全部下载入库到 NAS";
      allBtn.addEventListener("click", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (batchDownloadingPlaylist) return;
        const curCol = currentVirtualCollection();
        const colKey = curCol ? `${curCol.kind}:${curCol.guid}` : window.location.pathname;
        let list = firstTrackList
          || (curCol?.kind === "playlist" ? lruMapGet(playlistTracksCache, curCol.guid) : lruMapGet(artistTracksCache, curCol?.guid))
          || [];
        if (!list.length && curCol) {
          try {
            const endpoint = curCol.kind === "playlist"
              ? `/music/api/v1/track/playlist-detail/list?playlistGUID=${encodeURIComponent(curCol.guid)}&page=1&size=50`
              : `/music/api/v1/track/artist-detail/list?artistGUID=${encodeURIComponent(curCol.guid)}&page=1&size=50`;
            const resp = await api(endpoint);
            list = resp?.data?.list || [];
          } catch {}
        }
        const rawList = list.length ? list : virtualTargets;
        const targets = rawList
          .filter((t) => !t?.inLibrary && !t?.localGuid)
          .map((t) => ({ id: String(t.id || t.guid || ""), title: t.title || "" }))
          .filter((t) => (t.id.startsWith("fnos-ch-") || t.id.startsWith("fnos-preview-")) && !downloadedVguids.has(t.id));
        if (!targets.length) {
          toast("当前列表在线曲目均已在本地曲库中");
          return;
        }
        batchDownloadingPlaylist = colKey;
        allBtn.disabled = true;
        let okCount = 0;
        try {
          for (let i = 0; i < targets.length; i++) {
            if (allBtn.isConnected) allBtn.textContent = `正在入库 ${i + 1}/${targets.length}...`;
            const rowBtn = document.querySelector(`button.fnos-pl-dl-btn[data-vguid="${CSS.escape(targets[i].id)}"]`);
            if (await downloadPlaylistTrack(targets[i], rowBtn)) okCount++;
          }
          toast(`批量入库完成：新增入库 ${okCount} 首`);
        } finally {
          batchDownloadingPlaylist = "";
          allBtn.disabled = false;
          allBtn.innerHTML = `${SVG_CLOUD_DL}<span>全部下载入库</span>`;
        }
      });
      bar.appendChild(allBtn);
    }
  }

  function ensureMounted() {
    ensureTrimStoreSubscription();
    ensureSidebarEntry();
    ensurePlayerBarControls();
    bindMenuTrackCapture();
    ensureArtistPageLink();
    ensureNativePlaylistDownloadUi();
    ensureTrackContextMenuItem();
  }

  function scheduleMount() {
    if (mountScheduled) return;
    mountScheduled = true;
    requestAnimationFrame(() => {
      mountScheduled = false;
      ensureMounted();
    });
  }

  let playbackIntent = 0;
  function playInNativePlayer(track) {
    ++playbackIntent;
    try {
      const state = getTrimPlayerStore()?.getState();
      if (!state) throw new Error("飞牛播放器尚未就绪，请稍后重试");
      state.addAndPlayTrack({
        ...track,
        streamMode: "stream",
        metadata: {
          playbackHints: { trackId: track.id, formatHint: track.format, hasLyric: true, isCue: track.format === "cue" },
        },
      });
    } catch (error) {
      toast(`播放失败：${error.message}`, true);
    }
  }

  function buildNativeTrackFromChannel(t) {
    if (t.in_library && t.local_guid) {
      const fmt = t.local_suffix || "flac";
      return {
        id: t.local_guid,
        title: t.title,
        artist: t.artist,
        album: t.album || "",
        format: fmt,
        duration: (Number(t.duration_ms) || 0) / 1000,
        coverUrl: t.local_cover_guid ? localCoverUrl(t.local_cover_guid, "track", 400) : proxyImgUrl(t.cover_url),
        url: `/music/api/v1/track/stream?guid=${encodeURIComponent(t.local_guid)}`,
        streamMode: "stream",
        metadata: {
          playbackHints: { trackId: t.local_guid, formatHint: fmt, isCue: false },
        },
      };
    }
    const id = t.vguid;
    return {
      id,
      title: t.title,
      artist: t.artist,
      album: t.album || "",
      format: "flac",
      duration: (Number(t.duration_ms) || 0) / 1000,
      coverUrl: proxyImgUrl(t.cover_url),
      url: `/music/api/v1/track/stream?guid=${encodeURIComponent(id)}`,
      streamMode: "stream",
      metadata: {
        playbackHints: { trackId: id, formatHint: "flac", hasLyric: true, isCue: false },
      },
    };
  }

  function playChannelList(tracks, startIndex = 0, shuffle = false, rowClick = false) {
    ++playbackIntent;
    if (!Array.isArray(tracks) || !tracks.length) return;
    try {
      const state = getTrimPlayerStore()?.getState();
      if (!state) throw new Error("飞牛播放器尚未就绪，请稍后重试");
      const queueTracks = tracks.map(buildNativeTrackFromChannel);
      const safeIdx = Math.max(0, Math.min(queueTracks.length - 1, startIndex));
      const target = queueTracks[safeIdx];
      if (target?.id?.startsWith("fnos-ch-")) prewarmVirtualGuid(target.id);
      if (queueTracks[safeIdx + 1]?.id?.startsWith("fnos-ch-")) prewarmVirtualGuid(queueTracks[safeIdx + 1].id, 600);
      if (rowClick && !shuffle && state.queue?.length === queueTracks.length && queueTracks.every((x,i) => x.id === state.queue[i]?.id) && state.currentTrack?.id === target.id && typeof state.toggleCurrentTrackPlayback === "function") {
        state.toggleCurrentTrackPlayback(target.id);
        return;
      }
      if (typeof state.setShuffled === "function") state.setShuffled(Boolean(shuffle));
      if (typeof state.setQueueAndPlay === "function") {
        state.setQueueAndPlay(queueTracks, Math.max(0, Math.min(queueTracks.length - 1, startIndex)));
      } else {
        state.addAndPlayTrack(target);
      }
    } catch (error) {
      toast(`播放失败：${error.message}`, true);
    }
  }

  function queueChannelTrack(t, playNext = false) {
    try {
      const state = getTrimPlayerStore()?.getState();
      if (!state) throw new Error("飞牛播放器尚未就绪，请稍后重试");
      const track = buildNativeTrackFromChannel(t);
      if (playNext && typeof state.insertNextInQueue === "function") {
        state.insertNextInQueue([track]);
        toast(`已将《${t.title}》设为下一首播放`);
      } else if (typeof state.appendToQueue === "function") {
        state.appendToQueue([track]);
        toast(`已将《${t.title}》添加到待播队列`);
      } else {
        state.addAndPlayTrack(track);
      }
    } catch (error) {
      toast(`加入队列失败：${error.message}`, true);
    }
  }

  function queueAllChannelTracks(tracks) {
    if (!Array.isArray(tracks) || !tracks.length) return;
    try {
      const state = getTrimPlayerStore()?.getState();
      if (!state) throw new Error("飞牛播放器尚未就绪，请稍后重试");
      const items = tracks.map(buildNativeTrackFromChannel);
      if (typeof state.appendToQueue === "function") {
        state.appendToQueue(items);
        toast(`已将全部 ${items.length} 首歌曲添加到待播队列`);
      } else {
        playChannelList(tracks, 0, false);
      }
    } catch (error) {
      toast(`加入队列失败：${error.message}`, true);
    }
  }

  function previewOnlineTrack(item) {
    if (!item?.tid) return;
    const id = onlinePreviewPrefix + item.tid;
    playInNativePlayer({
      id, title: item.song_name, artist: item.singers, album: item.album,
      format: item.ext, duration: Number(item.duration_s) || 0,
      coverUrl: item.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(item.tid)}` : "",
      url: `/music/api/v1/track/stream?guid=${encodeURIComponent(id)}&_raw=1`,
    });
  }

  function playComparisonLocal(track) {
    playInNativePlayer({
      id: track.guid, title: track.title, artist: track.artist_str, album: track.album,
      format: track.suffix, duration: (Number(track.duration_ms) || 0) / 1000,
      coverUrl: localCoverUrl(track.cover_guid, "track", 400),
      url: `/music/api/v1/track/stream?guid=${encodeURIComponent(track.guid)}`,
    });
  }

  // ---- Apple Music Minimalist AirPlay Popover (Less is more) ----
  function closeAirPlayModal(restoreFocus = false) {
    airplayOpen = false;
    airplayDragging = false;
    document.getElementById("fnos-airplay-pop")?.remove();
    if (restoreFocus && airplayAnchorBtn?.isConnected) airplayAnchorBtn.focus();
    airplayAnchorBtn = null;
    updateAirPlayButton();
  }

  function positionAirPlayPopover(pop) {
    const btn = airplayAnchorBtn;
    if (!btn?.isConnected) return;
    const rect = btn.getBoundingClientRect();
    const gutter = 12;
    const gap = 10;
    const roomAbove = rect.top - gap - gutter;
    const roomBelow = window.innerHeight - rect.bottom - gap - gutter;
    const opensDown = roomBelow > roomAbove;
    const popWidth = pop.offsetWidth || 304;
    pop.style.left = `${Math.max(gutter, Math.min(window.innerWidth - popWidth - gutter, rect.right - popWidth + 8))}px`;
    pop.style.top = opensDown ? `${rect.bottom + gap}px` : "";
    pop.style.bottom = opensDown ? "" : `${window.innerHeight - rect.top + gap}px`;
    pop.style.maxHeight = `${Math.max(0, opensDown ? roomBelow : roomAbove)}px`;
  }

  document.addEventListener("mousedown", (event) => {
    if (event.target.closest?.(VOLUME_TRIGGER)) event.stopImmediatePropagation();
  }, true);

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.(VOLUME_TRIGGER);
    if (button) {
      event.preventDefault();
      event.stopImmediatePropagation();
      if (airplayOpen && airplayAnchorBtn === button) {
        closeAirPlayModal();
      } else {
        airplayAnchorBtn = button;
        renderAirPlayModal();
        if (event.detail === 0) document.getElementById("fnos-airplay-pop")?.querySelector?.(".fnos-ap-vol")?.focus();
        refreshAirPlayState();
      }
      return;
    }
    if (airplayOpen && !event.target.closest?.("#fnos-airplay-pop")) closeAirPlayModal();
  }, true);

  document.addEventListener("keydown", (event) => {
    if (!airplayOpen || event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    closeAirPlayModal(true);
  }, true);

  window.addEventListener("resize", () => {
    const pop = document.getElementById("fnos-airplay-pop");
    if (pop) positionAirPlayPopover(pop);
  });
  document.addEventListener("fullscreenchange", () => {
    if (airplayOpen) closeAirPlayModal();
  });
  window.addEventListener("fnos-mac-audio-change", () => {
    restoreLocalVolume();
    const {dev,key} = route();
    if (pendingUnmute && pendingUnmute.key === key && pendingUnmute.until > Date.now()
        && !dev?.isMuted && dev?.volume === pendingUnmute.level) {
      pendingUnmute = null;
      const state = getTrimPlayerStore()?.getState();
      if (state?.isMuted || state?.volume === 0) state.setVolume(Math.min(.3,state.volume || .3));
    }
    if (airplayOpen && !airplayDragging) renderAirPlayModal();
  });

  // Ensure artist/album jump clicks inside Now Playing (or its menu) also close any underlying Discover/Organizer overlay
  document.addEventListener("click", (event) => {
    const t = event.target;
    if (!(t instanceof Element)) return;
    if (pageOpen) {
      if (t.closest("[data-now-playing-shell] [data-player-track-detail]")) {
        closeFullPage();
      } else {
        const menuItem = t.closest('[role="menu"] [role="menuitem"], [role="menu"] button');
        if (menuItem && /查看歌手|查看专辑/.test(menuItem.textContent || "")) {
          closeFullPage();
        }
      }
    }
  }, true);

  // Make the entire 44x44 corner pill in Now Playing clickable (forwards clicks on its 6px outer rim to the 32x32 inner button)
  document.addEventListener("click", (event) => {
    const t = event.target;
    if (!(t instanceof Element)) return;
    if (t.closest("button")) return;
    const cornerWrap = t.closest('[data-now-playing-corner-control="top-left"], [data-now-playing-corner-control="top-right"]');
    if (!cornerWrap) return;
    const btn = cornerWrap.querySelector("button:not([disabled])");
    if (btn) btn.click();
  });

  function queueAirPlayVolume(output, volume) {
    const pending = pendingAirPlayVolumes.get(output.id);
    if (pending) {
      pending.volume = volume;
    } else if (output.volume === volume) {
      return;
    }
    output.volume = volume;
    window.dispatchEvent(new CustomEvent("fnos-air-state", {detail:airplayState}));
    airplayVolumeRevision++;
    if (pending) return;

    const update = { volume };
    pendingAirPlayVolumes.set(output.id, update);
    void sendAirPlayVolume(output.id, update);
  }

  async function sendAirPlayVolume(id, update) {
    const volume = update.volume;
    const startedAt = Date.now();
    let failed = false;
    try {
      await api("/music/api/ext/airplay/outputs", {
        method: "POST", signal: AbortSignal.timeout(8000),
        body: JSON.stringify({ id, volume }),
      });
    } catch {
      failed = true;
    }
    // Keep accepting slider changes while throttling requests to each speaker.
    const remaining = 80 - (Date.now() - startedAt);
    if (remaining > 0) await new Promise((resolve) => setTimeout(resolve, remaining));
    if (update.volume !== volume) {
      void sendAirPlayVolume(id, update);
      return;
    }
    pendingAirPlayVolumes.delete(id);
    airplayVolumeRevision++;
    if (failed) {
      window.dispatchEvent(new CustomEvent("fnos-notice",{detail:"音量调整失败"}));
      toast("音量调整失败", true);
      refreshAirPlayState();
    }
  }

  function bindAirPlayVolumeSlider(slider, applyVolume) {
    slider.addEventListener("pointerdown", (event) => {
      airplayDragging = true;
      const pointerId = event.pointerId;
      function endDrag(end) {
        if (end.pointerId !== pointerId) return;
        window.removeEventListener("pointerup", endDrag, true);
        window.removeEventListener("pointercancel", endDrag, true);
        airplayDragging = false;
      }
      window.addEventListener("pointerup", endDrag, true);
      window.addEventListener("pointercancel", endDrag, true);
    });
    const apply = (event) => {
      event.stopPropagation();
      const volume = Number(slider.value);
      slider.style.setProperty("--val", `${volume}%`);
      const pct = slider.parentElement?.querySelector(".fnos-ap-vol-pct");
      if (pct) pct.textContent = `${volume}%`;
      applyVolume(volume);
    };
    slider.addEventListener("input", apply);
    slider.addEventListener("change", apply);
  }

  function nextAirPlayOutputs(outputs, toggled, nativeMac, localDeviceChecked) {
    const ids = outputs.filter((output) => output.selected && output.id !== toggled.id).map((output) => output.id);
    if (!toggled.selected) {
      ids.push(toggled.id);
      if (localDeviceChecked && nativeMac && nativeMac.id !== toggled.id &&
          !(nativeMac.needs_auth_key ?? nativeMac.requires_auth)) {
        ids.push(nativeMac.id);
      }
    }
    return ids;
  }

  function representsLocalMac(output, device) {
    return device.kind === "mac" && output.is_mac_bridge;
  }

  function renderAirPlayModal() {
    airplayOpen = true;
    let pop = document.getElementById("fnos-airplay-pop");
    if (!pop) {
      pop = document.createElement("div");
      pop.id = "fnos-airplay-pop";
      pop.className = "fnos-ap-pop";
      document.body.appendChild(pop);
    }
    if (!airplayAnchorBtn?.isConnected) {
      closeAirPlayModal();
      return;
    }
    positionAirPlayPopover(pop);
    updateAirPlayButton();

    const dev = detectLocalDevice();
    const macAudio = dev.kind === "mac" ? getMacAudioState() : null;
    const macOtherOutputs = (macAudio?.outputs || []).filter((o) =>
      o && !o.isDefault && o.transport !== "airplay" && o.transport !== "virtual"
    );
    const outputs = getExternalAirPlayOutputs();
    const macOutput = outputs.find((output) => representsLocalMac(output, dev));
    const macCanJoin = Boolean(macOutput && !(macOutput.needs_auth_key ?? macOutput.requires_auth));
    const extSelected = outputs.filter((output) => output.selected);
    const localSelected = extSelected.length === 0 || Boolean(macOutput?.selected);
    const isLocalLocked = extSelected.length === 0;

    const trackInfo = getCurrentTrackDisplay();
    const localVolPct = macOutput?.selected ? (macOutput.volume ?? getLocalVolumePct()) : getLocalVolumePct();
    const headerDevLabel = dev.hostLabel && dev.label !== dev.hostLabel
      ? `${dev.hostLabel} · ${dev.label}`
      : dev.label;
    const localAction = isLocalLocked ? "" : macCanJoin
      ? (macOutput.selected ? "从播放组移除 Mac" : "让 Mac 加入播放组")
      : "切回仅本机播放";

    pop.innerHTML = `
      <div class="fnos-ap-group-card">
        <div class="fnos-ap-group-art">
          ${trackInfo.playing && trackInfo.cover ? `<img src="${esc(trackInfo.cover)}" alt="" />` : dev.icon}
        </div>
        <div class="fnos-ap-group-meta">
          <div class="fnos-ap-group-dev">${esc(headerDevLabel)}</div>
          <div class="fnos-ap-group-status">${trackInfo.playing && trackInfo.title ? `正在播放“${esc(trackInfo.title)}”` : "未在播放"}</div>
          ${trackInfo.playing && trackInfo.artist ? `<div class="fnos-ap-group-sub">${esc(trackInfo.artist)}</div>` : ""}
        </div>
      </div>
      <div class="fnos-ap-divider"></div>
      <div class="fnos-ap-row ${localSelected ? "selected" : ""} ${isLocalLocked ? "locked" : ""}" data-local="1">
        <button type="button" class="fnos-ap-main" id="ap-local-toggle" aria-pressed="${localSelected}" title="${localAction}" ${isLocalLocked ? "disabled" : ""}>
          <span class="fnos-ap-ico">${dev.icon}</span>
          <span class="fnos-ap-name">${esc(dev.label)}</span>
          <span class="fnos-ap-check">${SVG_CHECK}</span>
        </button>
        ${extSelected.length && dev.kind === "mac" && !macOutput ? `
          <small style="display:block;padding:0 10px 7px;">Mac 接收器未连接 · 点击切回本机</small>
        ` : ""}
        ${extSelected.length && macCanJoin ? `
          <button type="button" class="fnos-ap-sync-btn" id="ap-local-only">切回仅本机播放</button>
        ` : ""}
        ${localSelected ? `
          <div class="fnos-ap-vol-wrap">
            <span class="fnos-ap-vol-ico">${SVG_VOL_MIN}</span>
            <input type="range" class="fnos-ap-vol" id="ap-local-vol" aria-label="${esc(dev.label)}音量" min="0" max="100" value="${localVolPct}" style="--val:${localVolPct}%" />
            <span class="fnos-ap-vol-pct">${localVolPct}%</span>
          </div>
        ` : ""}
      </div>
      ${macOtherOutputs.map((mo) => `
        <div class="fnos-ap-row" data-mac-uid="${esc(mo.uid)}">
          <button type="button" class="fnos-ap-main ap-mac-switch" data-uid="${esc(mo.uid)}" aria-pressed="false" title="切换系统输出到 ${esc(mo.name)}">
            <span class="fnos-ap-ico">${getMacTransportIconSvg(mo.transport, mo.name)}</span>
            <span class="fnos-ap-name">${esc(mo.name)}</span>
            <span class="fnos-ap-check">${SVG_CHECK}</span>
          </button>
        </div>
      `).join("")}
      ${outputs.filter((output) => !representsLocalMac(output, dev)).map((o) => `
        <div class="fnos-ap-row ${o.selected ? "selected" : ""}" data-id="${esc(o.id)}">
          <button type="button" class="fnos-ap-main ap-ext-toggle" data-id="${esc(o.id)}" data-sel="${o.selected ? "1" : "0"}" aria-pressed="${Boolean(o.selected)}" ${(o.needs_auth_key ?? o.requires_auth) && !o.selected ? 'disabled title="接收器尚未授权 NAS"' : ""}>
            <span class="fnos-ap-ico">${getDeviceIconSvg(o.name)}</span>
            <span class="fnos-ap-name">${esc(o.name)}</span>
            <span class="fnos-ap-check">${SVG_CHECK}</span>
          </button>
          ${o.selected ? `
            <div class="fnos-ap-vol-wrap">
              <span class="fnos-ap-vol-ico">${SVG_VOL_MIN}</span>
              <input type="range" class="fnos-ap-vol ap-ext-vol" aria-label="${esc(o.name)}音量" data-id="${esc(o.id)}" min="0" max="100" value="${o.volume ?? 35}" style="--val:${o.volume ?? 35}%" />
              <span class="fnos-ap-vol-pct">${o.volume ?? 35}%</span>
            </div>
          ` : ""}
        </div>
      `).join("")}
      ${extSelected.length > 0 ? `
        <div class="fnos-ap-sync-bar">
          <button type="button" class="fnos-ap-sync-btn" id="ap-sync-toggle" aria-expanded="${airplaySyncOpen}">${airplaySyncOpen ? "收起偏移校准" : "设备偏移校准"}</button>
        </div>
        ${airplaySyncOpen ? `
          <div class="fnos-ap-sync-panel">
            <small>偏移会在设备重新连接后生效。</small>
            ${extSelected.map((o) => {
              const off = Number(o.offset_ms || 0);
              const pctOff = Math.round(((off + 500) / 1000) * 100);
              const dispName = o.name;
              return `
                <div class="fnos-ap-sync-row">
                  <div class="fnos-ap-sync-hdr">
                    <span>${esc(dispName)} (${esc(o.type || "AirPlay")})</span>
                    <span class="ap-off-val" data-id="${esc(o.id)}">${off > 0 ? `+${off}` : off} ms</span>
                  </div>
                  <div class="fnos-ap-sync-ctrl">
                    <button type="button" class="fnos-ap-step ap-off-step" data-id="${esc(o.id)}" data-delta="-25">-25</button>
                    <input type="range" class="fnos-ap-vol ap-off-rng" aria-label="${esc(dispName)}同步偏移" data-id="${esc(o.id)}" min="-500" max="500" step="5" value="${off}" style="--val:${pctOff}%" />
                    <button type="button" class="fnos-ap-step ap-off-step" data-id="${esc(o.id)}" data-delta="25">+25</button>
                  </div>
                </div>
              `;
            }).join("")}
          </div>
        ` : ""}
      ` : ""}
    `;

    const applyAirPlayRouting = async (extIds) => {
      const hadRelay = relayEnabled;
      const isActivelyPlaying = Boolean(currentAudioEl && !currentAudioEl.paused && !currentAudioEl.ended);

      if (extIds.length && !(macOutput && extIds.length === 1 && extIds[0] === macOutput.id)) {
        // OwnTone schedules all outputs in the shared playback group.
        const state = await api("/music/api/ext/airplay/outputs", {
          method: "POST",
          body: JSON.stringify({
            outputs: extIds,
            ...(macOutput && !macOutput.selected && extIds.includes(macOutput.id) ? { mac_volume: Math.min(getLocalVolumePct(), macOutput.volume ?? 30) } : {}),
          }),
        });
        if (state.mode !== "airplay") throw new Error("外部扬声器未连接");
        airplayState.outputs = state.outputs || airplayState.outputs;
        relayEnabled = true;
        if (!hadRelay) {
          lastRelayedGuid = null;
          if (isActivelyPlaying && currentGuid) {
            await relayGuidToAirPlay(currentGuid, getEffectivePositionMs(currentAudioEl), true);
          }
        }
      } else {
        const wasAirPlaying = relayEnabled && airplayState.player?.state === "play";
        const previousNowPlaying = airplayState.nowPlaying;
        const state = await api("/music/api/ext/airplay/outputs", {
          method: "POST", body: JSON.stringify({ outputs: [] }),
        });
        relayRequest++;
        relayEnabled = false;
        localDeviceChecked = true;
        pendingPausedSeek = null;
        const handoff = state.handoffPlayer;
        const playing = handoff ? handoff.state === "play" : wasAirPlaying;
        const previousTrack = state.handoffNowPlaying?.tid || state.handoffNowPlaying?.guid
          ? state.handoffNowPlaying : previousNowPlaying;
        const handoffGuid = previousTrack?.tid ? onlinePreviewPrefix + previousTrack.tid : previousTrack?.guid;
        const sameTrack = currentGuid && (handoffGuid || lastRelayedGuid) === currentGuid;
        lastRelayedGuid = null;
        if (currentAudioEl) {
          if (sameTrack && Number.isFinite(handoff?.item_progress_ms)) {
            resumeLocalFromHandoff(currentAudioEl, handoff.item_progress_ms);
          }
          currentAudioEl.muted = false;
          restoreLocalVolume();
          if (handoff?.state === "pause" && !currentAudioEl.paused) currentAudioEl.pause();
          if (playing && currentAudioEl.paused) {
            try {
              await currentAudioEl.play();
            } catch {
              toast("已切回本机，点播放即可继续", true);
            }
          }
        }
      }
    };

    const changeOutputs = async (ids) => {
      if (routingAirPlay) return;
      routingAirPlay = true;
      airplayVolumeRevision++;
      const wasRelayFailed = relayFailed;
      relayFailed = false;
      try {
        await applyAirPlayRouting(ids);
      } catch (error) {
        relayFailed = wasRelayFailed;
        toast("切换扬声器失败：" + error.message, true);
      } finally {
        routingAirPlay = false;
        await refreshAirPlayState();
        if (airplayOpen && !airplayDragging) renderAirPlayModal();
      }
    };

    pop.querySelector("#ap-local-toggle")?.addEventListener("click", (event) => {
      event.stopPropagation();
      if (routingAirPlay || !extSelected.length) return;
      if (!macCanJoin) return changeOutputs([]);
      return changeOutputs(nextAirPlayOutputs(outputs, macOutput, macOutput, localDeviceChecked));
    });
    pop.querySelector("#ap-local-only")?.addEventListener("click", (event) => {
      event.stopPropagation();
      return changeOutputs([]);
    });

    pop.querySelectorAll(".ap-mac-switch").forEach((btn) => {
      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        const uid = btn.dataset.uid;
        if (uid && window.webkit?.messageHandlers?.fnosMacAudio) {
          try {
            window.webkit.messageHandlers.fnosMacAudio.postMessage({ cmd: "setDefault", uid });
          } catch {}
        }
      });
    });

    pop.querySelectorAll(".ap-ext-toggle").forEach((row) => {
      row.addEventListener("click", (event) => {
        event.stopPropagation();
        const output = outputs.find((item) => item.id === row.dataset.id);
        if (output) return changeOutputs(nextAirPlayOutputs(outputs, output, macOutput, localDeviceChecked));
      });
    });

    const localRng = pop.querySelector("#ap-local-vol");
    if (localRng) bindAirPlayVolumeSlider(localRng, (volume) => {
      const output = getExternalAirPlayOutputs().find((item) => item.id === macOutput?.id && item.selected);
      if (macOutput?.selected && output) queueAirPlayVolume(output, volume);
      else setLocalVolumePct(volume);
    });

    pop.querySelector("#ap-sync-toggle")?.addEventListener("click", (e) => {
      e.stopPropagation();
      airplaySyncOpen = !airplaySyncOpen;
      renderAirPlayModal();
    });

    const saveOffsetMs = async (id, offsetMs) => {
      const clamped = Math.max(-500, Math.min(500, Math.round(Number(offsetMs))));
      const out = (airplayState.outputs || []).find((x) => x.id === id);
      if (out) out.offset_ms = clamped;
      const lbl = pop.querySelector(`.ap-off-val[data-id="${CSS.escape(id)}"]`);
      if (lbl) lbl.textContent = `${clamped > 0 ? `+${clamped}` : clamped} ms`;
      const rng = pop.querySelector(`.ap-off-rng[data-id="${CSS.escape(id)}"]`);
      if (rng) {
        rng.value = String(clamped);
        rng.style.setProperty("--val", `${Math.round(((clamped + 500) / 1000) * 100)}%`);
      }
      await api("/music/api/ext/airplay/outputs", {
        method: "POST",
        body: JSON.stringify({ id, offset_ms: clamped }),
      }).catch(() => {});
    };

    pop.querySelectorAll(".ap-off-step").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const id = btn.dataset.id;
        const delta = Number(btn.dataset.delta || 0);
        const out = (airplayState.outputs || []).find((x) => x.id === id);
        saveOffsetMs(id, Number(out?.offset_ms || 0) + delta);
      });
    });

    pop.querySelectorAll(".ap-off-rng").forEach((rng) => {
      rng.addEventListener("pointerdown", () => { airplayDragging = true; });
      rng.addEventListener("pointerup", () => { setTimeout(() => { airplayDragging = false; }, 120); });
      rng.addEventListener("pointercancel", () => { airplayDragging = false; });
      rng.addEventListener("input", (e) => {
        e.stopPropagation();
        const v = Number(rng.value);
        rng.style.setProperty("--val", `${Math.round(((v + 500) / 1000) * 100)}%`);
        const lbl = pop.querySelector(`.ap-off-val[data-id="${CSS.escape(rng.dataset.id)}"]`);
        if (lbl) lbl.textContent = `${v > 0 ? `+${v}` : v} ms`;
      });
      rng.addEventListener("change", (e) => {
        e.stopPropagation();
        airplayDragging = false;
        saveOffsetMs(rng.dataset.id, rng.value);
      });
    });

    pop.querySelectorAll(".ap-ext-vol").forEach((slider) => {
      bindAirPlayVolumeSlider(slider, (volume) => {
        const output = getExternalAirPlayOutputs().find((item) => item.id === slider.dataset.id);
        if (output?.selected) queueAirPlayVolume(output, volume);
      });
    });
  }

  // ---- Full-Page Workspace ----
  async function loadDirs() {
    try {
      const res = await api("/music/api/ext/dirs");
      dirCache = [];
      for (const r of res.roots || []) for (const d of r.dirs || []) dirCache.push(d);
    } catch {}
    if (!dirCache.length) dirCache = [{ path: "", name: "MUSIC (根目录)", audio_count: 0 }];
  }

  function closeFullPage() {
    closeActiveSelectMenu();
    closeTrackVersionModal();
    discoverReturnToNative = false;
    channelDetailLoading = false;
    channelDetailReqId++;
    pageOpen = false;
    document.documentElement.classList.remove("fnos-ext-page-open", "fnos-ext-discover-open");
    document.getElementById("fnos-ext-page")?.remove();
    const grp = findMainNavGroup();
    if (grp) syncSidebarState(grp);
  }

  async function openFullPage(opts = {}) {
    if (!opts.keepNowPlaying) {
      if (document.fullscreenElement) {
        document.exitFullscreen?.().catch(() => {});
      }
      const st = getTrimPlayerStore()?.getState();
      if (st?.isNowPlayingOpen && typeof st.setNowPlayingOpen === "function") {
        st.setNowPlayingOpen(false);
      }
    }
    pageOpen = true;
    document.documentElement.classList.add("fnos-ext-page-open");
    if (opts.tab) pageTab = opts.tab;
    if (pageTab === "audit" || pageTab === "versions") organizerTab = pageTab;
    document.documentElement.classList.toggle("fnos-ext-discover-open", pageTab === "discover");
    if (opts.replace !== undefined) replaceTarget = opts.replace;
    if (opts.compareGuid) {
      pageTab = "versions";
      compareState = { loading: true, guid: opts.compareGuid };
    }
    if (opts.artistName) {
      pageTab = "discover";
      channelDetail = null;
      lastSearchResults = [];
      lastSearchQuery = "";
      pendingArtistName = opts.artistName;
      discoverReturnToNative = true;
    } else if (opts.tab === "discover" && !opts.keepReturnMode) {
      discoverReturnToNative = false;
    }

    const sidebar = document.querySelector(".music-app-sidebar");
    const mainPane = sidebar?.nextElementSibling;
    if (!mainPane) return;

    let page = document.getElementById("fnos-ext-page");
    if (!page) {
      page = document.createElement("div");
      page.id = "fnos-ext-page";
      mainPane.appendChild(page);
    }

    const grp = findMainNavGroup();
    if (grp) syncSidebarState(grp);

    await renderFullPage(opts);
  }

  function renderDetailSkeletonHtml(isArtist = false) {
    return `
      <div style="display:flex;flex-direction:column;gap:16px;">
        <div class="fnos-skel" style="width:110px;height:30px;border-radius:8px;"></div>
        <div class="fnos-skel-hero">
          <div class="fnos-skel" style="width:132px;height:132px;border-radius:${isArtist ? "50%" : "14px"};flex-shrink:0;"></div>
          <div style="flex:1;display:flex;flex-direction:column;gap:10px;">
            <div class="fnos-skel" style="width:42%;height:24px;"></div>
            <div class="fnos-skel" style="width:26%;height:14px;"></div>
            <div class="fnos-skel" style="width:72%;height:14px;"></div>
          </div>
        </div>
        <div style="display:flex;flex-direction:column;gap:8px;">
          ${Array.from({ length: 8 }).map(() => `
            <div class="fnos-skel-row">
              <div class="fnos-skel" style="width:22px;height:14px;"></div>
              <div class="fnos-skel" style="width:44px;height:44px;border-radius:8px;flex-shrink:0;"></div>
              <div style="flex:1;display:flex;flex-direction:column;gap:6px;">
                <div class="fnos-skel" style="width:36%;height:14px;"></div>
                <div class="fnos-skel" style="width:24%;height:11px;"></div>
              </div>
              <div class="fnos-skel" style="width:130px;height:28px;border-radius:8px;"></div>
            </div>
          `).join("")}
        </div>
      </div>
    `;
  }

  function renderGridSkeletonHtml(count = 6, circle = false) {
    return Array.from({ length: count }).map(() => `
      <div style="display:flex;flex-direction:column;gap:8px;${circle ? "align-items:center;" : ""}">
        <div class="fnos-skel" style="${circle ? "width:68px;height:68px;border-radius:50%;" : "width:100%;aspect-ratio:1;border-radius:12px;"}"></div>
        <div class="fnos-skel" style="width:${circle ? "64%" : "78%"};height:13px;"></div>
        <div class="fnos-skel" style="width:${circle ? "42%" : "52%"};height:11px;"></div>
      </div>
    `).join("");
  }

  function renderHomeSkeletonHtml() {
    return `
      <div style="display:flex;flex-direction:column;gap:28px;">
        <div class="fnos-chart-featured-grid">
          ${Array.from({ length: 4 }).map(() => `
            <div class="fnos-skel-hero" style="padding:12px;gap:14px;">
              <div class="fnos-skel" style="width:96px;height:96px;border-radius:11px;flex-shrink:0;"></div>
              <div style="flex:1;display:flex;flex-direction:column;gap:8px;">
                <div class="fnos-skel" style="width:45%;height:16px;"></div>
                <div class="fnos-skel" style="width:85%;height:12px;"></div>
                <div class="fnos-skel" style="width:76%;height:12px;"></div>
                <div class="fnos-skel" style="width:68%;height:12px;"></div>
              </div>
            </div>
          `).join("")}
        </div>
        <div class="fnos-grid-albums">${renderGridSkeletonHtml(6, false)}</div>
      </div>
    `;
  }

  async function renderFullPage(opts = {}) {
    const page = document.getElementById("fnos-ext-page");
    if (!page) return;

    if (!dirCache.length) {
      dirCache = [{ path: "", name: "MUSIC (根目录)", audio_count: 0 }];
      loadDirs().then(() => {
        if (!dirCache.some((d) => d.path === selectedDownloadDir)) {
          selectedDownloadDir = dirCache[0]?.path || "";
        }
        const sel = document.getElementById("ol-dir");
        if (sel) {
          sel.innerHTML = dirCache.map((d) => `<option value="${esc(d.path)}" ${d.path === selectedDownloadDir ? "selected" : ""}>${esc(d.path)} (${d.audio_count}首)</option>`).join("");
          sel._syncCustomLabel?.();
        }
      });
    }

    if (pageTab === "discover") {
      // Zero-latency instant paint! Never block on /library/audit when opening 发现
      page.innerHTML = `<div class="fnos-pg-inner"><div id="fnos-pg-content"></div></div>`;
      const content = page.querySelector("#fnos-pg-content");
      const homeExpired = !channelsHomeCache || (Date.now() - channelsHomeFetchedAt) > CHANNELS_HOME_TTL_MS;
      if (homeExpired) {
        const directTarget = Boolean(opts.artistName || pendingArtistName || opts.initialQuery);
        await renderDiscoverTab(content, opts.initialQuery || "", !channelsHomeCache && !directTarget);
        api("/music/api/ext/channels/home")
          .then((chHome) => {
            if (chHome) {
              channelsHomeCache = chHome;
              channelsHomeFetchedAt = Date.now();
            }
            if (content.isConnected && pageOpen && pageTab === "discover" &&
                !discoverReturnToNative && !lastSearchQuery && !lastSearchResults.length &&
                !channelDetail && !channelDetailLoading && !pendingArtistName) {
              renderDiscoverTab(content, "", false);
            }
          })
          .catch(() => {
            if (channelsHomeCache) return;
            const shelves = content.querySelector("#ol-discover-shelves");
            if (!shelves || !content.isConnected) return;
            shelves.style.display = "flex";
            shelves.innerHTML = `<div class="fnos-err-pill"><span style="font-size:13px;color:var(--fnos-txt-1,rgba(255,255,255,0.78));">在线频道暂时加载失败，请重试或直接搜索</span><button type="button" class="fnos-m-btn primary" id="ch-home-retry">重新加载</button></div>`;
            shelves.querySelector("#ch-home-retry")?.addEventListener("click", () => {
              channelsHomeCache = null;
              channelsHomeFetchedAt = 0;
              renderFullPage({ tab: "discover" });
            });
          });
      } else {
        await renderDiscoverTab(content, opts.initialQuery || "", false);
      }
      return;
    }

    // Library Organizer: paint shell & skeleton immediately, then hydrate audit data
    const paintOrgShell = () => {
      const warnCount = auditCache?.version_warning_count || 0;
      const missCount = (auditCache?.missing_cover_count || 0) + (auditCache?.missing_lyric_count || 0);
      page.innerHTML = `
        <div class="fnos-pg-inner">
          <div class="fnos-pg-topbar">
            <div class="fnos-m-tabs">
              <button type="button" class="fnos-m-tab ${pageTab === "versions" ? "active" : ""}" data-pg-tab="versions">${SVG_REPLACE}<span>版本换原版</span>${warnCount ? `<span class="fnos-tab-cnt">${warnCount}</span>` : ""}</button>
              <button type="button" class="fnos-m-tab ${pageTab === "audit" ? "active" : ""}" data-pg-tab="audit">${SVG_SPARK}<span>封面与歌词升级</span>${missCount ? `<span class="fnos-tab-cnt">${missCount}</span>` : ""}</button>
            </div>
          </div>
          <div id="fnos-pg-content">${auditCache ? "" : renderDetailSkeletonHtml(false)}</div>
        </div>
      `;
      page.querySelectorAll("[data-pg-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          compareState = null;
          openFullPage({ tab: btn.dataset.pgTab });
        });
      });
    };

    paintOrgShell();
    if (!auditCache) {
      auditCache = await api("/music/api/ext/library/audit").catch(() => null);
      if (!pageOpen || pageTab === "discover") return;
      paintOrgShell();
    }
    const content = page.querySelector("#fnos-pg-content");
    if (pageTab === "versions") await renderVersionsTab(content);
    else await renderAuditTab(content);
  }

  function renderVersionBadgeHtml(it) {
    const b = it.version_badge || "";
    if (b === "original_likely") return `<span class="fnos-m-tag orig">推荐原版</span>`;
    if (b === "rerecord") return `<span class="fnos-m-tag warn">重录版</span>`;
    if (b === "karaoke") return `<span class="fnos-m-tag warn">伴奏/Karaoke</span>`;
    if (b === "live") return `<span class="fnos-m-tag">现场 Live</span>`;
    if (b === "remix") return `<span class="fnos-m-tag">混音/Remix</span>`;
    if (b === "cover") return `<span class="fnos-m-tag warn">同名 · 歌手不同</span>`;
    if (b === "different_song") return `<span class="fnos-m-tag">其他歌曲</span>`;
    if (b === "alternate") return `<span class="fnos-m-tag">其他版本</span>`;
    return "";
  }

  function renderOnlineResultCards(results, targetReplace) {
    if (!results.length) {
      return `<div class="fnos-m-card" style="text-align:center;color:var(--fnos-txt-2,#9ca3af);padding:28px;">未找到可用音源，请更换关键词或切换音源重试。</div>`;
    }
    return `
      <div style="display:flex;flex-direction:column;gap:8px;">
        ${results.map((it, idx) => `
          <div class="fnos-m-track ${it.version_badge === "original_likely" ? "orig-best" : ""}">
            ${renderCoverBox({
              src: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
              cls: "fnos-m-cover",
            })}
            <div style="flex:1;min-width:0;">
              <div style="font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                ${renderVersionBadgeHtml(it)}${esc(it.song_name)}
              </div>
              <div style="font-size:11.5px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                ${esc(it.singers)} ${it.album ? `· 《${esc(it.album)}》` : ""} ${it.version_reason ? `· ${esc(it.version_reason)}` : ""}
              </div>
              <div style="margin-top:4px;">
                ${it.in_library ? `<span class="fnos-m-tag" style="color:var(--fnos-green-txt,#4ade80);border-color:rgba(74,222,128,0.4);">已在曲库</span>` : ""}
                <span class="fnos-m-tag ${it.is_lossless ? "flac" : ""}">${esc((it.ext || "").toUpperCase())}</span>
                <span class="fnos-m-tag">${esc(it.source_label)}</span>
                ${it.file_size ? `<span class="fnos-m-tag">${esc(it.file_size)}</span>` : ""}
                ${it.duration ? `<span class="fnos-m-tag">${esc(it.duration)}</span>` : ""}
                ${it.has_lyric ? `<span class="fnos-m-tag">LRC</span>` : ""}
              </div>
            </div>
            <div class="fnos-result-actions">
              <button type="button" class="fnos-m-btn ol-play" data-i="${idx}">${SVG_PLAY}<span>${it.in_library && it.local_guid ? "播放本地" : "试听"}</span></button>
              <button type="button" class="fnos-m-btn ol-fav" data-i="${idx}" title="下载入库并收藏">${SVG_HEART}<span>收藏</span></button>
              <button type="button" class="fnos-m-btn ${it.in_library ? "green" : "primary"} ol-dl" data-i="${idx}" title="${it.in_library ? "已在曲库中（点击可重新下载入库）" : "下载入库"}">${it.in_library ? `${SVG_CHECK}<span>已入库</span>` : `${SVG_CLOUD_DL}<span>下载入库</span>`}</button>
              <button type="button" class="fnos-m-btn ol-ver" data-i="${idx}" title="查看其他版本">${SVG_VERSIONS}</button>
              <button type="button" class="fnos-m-btn ol-sim" data-i="${idx}" title="查找类似音乐">${SVG_SPARK}</button>
              ${targetReplace ? `<button type="button" class="fnos-m-btn amber ol-replace" data-i="${idx}">${SVG_REPLACE}<span>下载并替换</span></button>` : ""}
            </div>
          </div>
        `).join("")}
      </div>
    `;
  }

  function bindOnlineResultActions(container, results, targetReplace, rootForDir) {
    container.querySelectorAll(".ol-play").forEach((b) => {
      b.addEventListener("click", () => {
        const it = results[Number(b.dataset.i)];
        if (it?.in_library && it.local_guid) {
          playInNativePlayer({
            id: it.local_guid,
            title: it.song_name,
            artist: it.singers,
            album: it.album,
            format: it.local_suffix || it.ext || "flac",
            duration: Number(it.duration_s) || 0,
            coverUrl: it.cover_url ? `/music/api/ext/online/cover?tid=${encodeURIComponent(it.tid)}` : "",
            url: `/music/api/v1/track/stream?guid=${encodeURIComponent(it.local_guid)}`,
          });
          return;
        }
        previewOnlineTrack(it);
      });
    });
    container.querySelectorAll(".ol-fav").forEach((b) => {
      b.addEventListener("click", async () => {
        const it = results[Number(b.dataset.i)];
        if (!it?.tid) return;
        const origHtml = b.innerHTML;
        b.disabled = true;
        b.textContent = "收藏中...";
        try {
          const trackGUID = (it.in_library && it.local_guid) ? it.local_guid : (onlinePreviewPrefix + it.tid);
          const res = await fetch("/music/api/v1/favorite-track/create", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ trackGUID, ...(trackGUID.startsWith("fnos-") ? {waitForResult:true} : {}) }),
          });
          const j = await res.json().catch(() => ({}));
          if (!res.ok || (j && j.code !== 0)) {
            throw new Error(j?.msg || `HTTP ${res.status}`);
          }
          it.in_library = true;
          if (j?.localGuid) it.local_guid = j.localGuid;
          b.className = "fnos-m-btn green ol-fav";
          b.textContent = "已收藏";
          const card = b.closest(".fnos-m-track");
          if (card) {
            const playBtn = card.querySelector(".ol-play span");
            if (playBtn && it.local_guid) playBtn.textContent = "播放本地";
            const dlBtn = card.querySelector(".ol-dl");
            if (dlBtn) {
              dlBtn.className = "fnos-m-btn green ol-dl";
              dlBtn.innerHTML = `${SVG_CHECK}<span>已入库</span>`;
              dlBtn.title = "已在曲库中（点击可重新下载入库）";
            }
          }
          toast(`已入库并收藏《${it.song_name}》`);
          auditCache = null;
          loadQualityMap();
          await loadDirs();
        } catch (e) {
          b.disabled = false;
          b.innerHTML = origHtml;
          toast("收藏失败: " + e.message, true);
        }
      });
    });
    container.querySelectorAll(".ol-dl").forEach((b) => {
      b.addEventListener("click", async () => {
        const it = results[Number(b.dataset.i)];
        const target_dir = rootForDir.querySelector("#ol-dir")?.value || selectedDownloadDir || "";
        const new_subdir = rootForDir.querySelector("#ol-subdir")?.value.trim() || selectedDownloadSubdir || "";
        b.disabled = true;
        b.textContent = "正在入库...";
        b.title = "正在匹配并下载入库到 NAS";
        try {
          const payloadBody = it.in_library
            ? { tid: it.tid, target_dir, new_subdir }
            : { vguid: onlinePreviewPrefix + it.tid, tid: it.tid, target_dir, new_subdir };
          const r = await api("/music/api/ext/online/download", {
            method: "POST",
            body: JSON.stringify(payloadBody),
          });
          it.in_library = Boolean(r.indexed || r.already_in_library);
          if (r.guid) it.local_guid = r.guid;
          const cardDl = b.closest(".fnos-m-track");
          if (cardDl && it.in_library && it.local_guid) {
            const playSpan = cardDl.querySelector(".ol-play span");
            if (playSpan) playSpan.textContent = "播放本地";
          }
          b.innerHTML = it.in_library ? `${SVG_CHECK}<span>已入库</span>` : `${SVG_CLOUD_DL}<span>已写入 NAS</span>`;
          b.className = "fnos-m-btn green ol-dl";
          b.title = it.in_library ? "已在曲库中" : "已下载到 NAS，等待飞牛扫描索引";
          toast(r.already_in_library ? `《${it.song_name}》已在曲库中` : (r.indexed ? `已入库至 ${r.dir}` : `已写入 ${r.dir}，等待飞牛建立索引`));
          auditCache = null;
          loadQualityMap();
          await loadDirs();
        } catch (e) {
          b.disabled = false;
          b.innerHTML = it.in_library ? `${SVG_CHECK}<span>已入库</span>` : `${SVG_CLOUD_DL}<span>下载入库</span>`;
          b.title = it.in_library ? "已在曲库中" : "下载入库";
          toast("下载失败: " + e.message, true);
        }
      });
    });
    container.querySelectorAll(".ol-ver").forEach((b) => {
      b.addEventListener("click", () => {
        const it = results[Number(b.dataset.i)];
        if (!it) return;
        const useLocal = Boolean(it.in_library && it.local_guid);
        openTrackVersionModal({
          id: useLocal ? String(it.local_guid) : (onlinePreviewPrefix + it.tid),
          isVirtual: !useLocal,
          title: it.song_name || "",
          artist: it.singers || "",
          album: it.album || "",
        }, b);
      });
    });
    container.querySelectorAll(".ol-sim").forEach((b) => {
      b.addEventListener("click", () => {
        const it = results[Number(b.dataset.i)];
        if (!it) return;
        const useLocal = Boolean(it.in_library && it.local_guid);
        openSimilarTracksModal({
          id: useLocal ? String(it.local_guid) : (onlinePreviewPrefix + it.tid),
          isVirtual: !useLocal,
          title: it.song_name || "",
          artist: it.singers || "",
          album: it.album || "",
        });
      });
    });
    container.querySelectorAll(".ol-replace").forEach((b) => {
      b.addEventListener("click", async () => {
        if (!targetReplace) return;
        const it = results[Number(b.dataset.i)];
        const useTrash = rootForDir.querySelector("#ol-trash-old")?.checked ?? true;
        if (!useTrash && !confirm(`永久移除《${targetReplace.file_name || targetReplace.title}》并替换为《${it.song_name}》？原音频无法从回收站恢复，旧歌词保留。`)) return;
        b.disabled = true;
        b.textContent = "替换并同步中...";
        try {
          const result = await api("/music/api/ext/library/replace", {
            method: "POST",
            body: JSON.stringify({
              old_guid: targetReplace.guid,
              tid: it.tid,
              permanent: !useTrash, confirmPermanent: useTrash ? null : targetReplace.guid,
            }),
          });
          toast(result.indexed ? "替换完成，新曲目已入库" : "文件替换完成，曲库索引尚未确认");
          replaceTarget = null;
          compareState = null;
          auditCache = null;
          await loadQualityMap();
          auditCache = await api("/music/api/ext/library/audit").catch(() => null);
          renderFullPage();
          setTimeout(async () => {
            auditCache = await api("/music/api/ext/library/audit").catch(() => null);
            loadQualityMap();
            if (pageOpen) renderFullPage();
          }, 3000);
        } catch (e) {
          b.disabled = false;
          b.innerHTML = `${SVG_REPLACE}<span>下载并替换</span>`;
          toast("替换失败: " + e.message, true);
        }
      });
    });
  }

  async function quickResolveAndPlay(title, artist, btn) {
    ensureTrimStoreSubscription();
    const intent = ++playbackIntent;
    const origHtml = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.textContent = "..."; }
    try {
      const res = await api("/music/api/ext/online/quick-resolve", {
        method: "POST",
        body: JSON.stringify({ title, artist }),
      });
      if (intent !== playbackIntent) return;
      if (!res.best) throw new Error("暂未匹配到可试听音源");
      previewOnlineTrack(res.best);
      toast(`正在试听：${res.best.song_name} (${(res.best.ext || "").toUpperCase()})`);
    } catch (e) {
      if (intent === playbackIntent) toast("试听解析失败: " + e.message, true);
    } finally {
      if (btn) { btn.disabled = false; btn.innerHTML = origHtml; }
    }
  }

  async function quickResolveAndDownload(title, artist, btn, rootForDir) {
    const origHtml = btn ? btn.innerHTML : "";
    const isIconOnly = Boolean(btn?.classList?.contains("fnos-am-icon-btn") || btn?.classList?.contains("fnos-art-circle-btn"));
    const target_dir = rootForDir?.querySelector("#ol-dir")?.value || selectedDownloadDir || "";
    const new_subdir = rootForDir?.querySelector("#ol-subdir")?.value.trim() || selectedDownloadSubdir || "";
    if (btn) {
      btn.disabled = true;
      if (isIconOnly) btn.title = "正在匹配并下载入库...";
      else btn.textContent = "正在入库...";
    }
    try {
      const res = await api("/music/api/ext/online/quick-resolve", {
        method: "POST",
        body: JSON.stringify({ title, artist, lossless: true }),
      });
      if (!res.best?.is_lossless || !res.best.tid) throw new Error("无可靠无损匹配，请手动选择版本");
      if (btn) {
        if (isIconOnly) btn.title = "正在下载入库到 NAS...";
        else btn.textContent = "正在入库...";
      }
      const dl = await api("/music/api/ext/online/download", {
        method: "POST",
        body: JSON.stringify({ tid: res.best.tid, target_dir, new_subdir, requireLossless: true }),
      });
      if (!dl.indexed && !dl.already_in_library) {
        if (btn) { btn.innerHTML = origHtml; btn.disabled = false; btn.title = "已写入 NAS，等待索引"; }
        toast("已写入 NAS，等待飞牛曲库建立索引");
        return;
      }
      if (btn) {
        if (isIconOnly) {
          btn.innerHTML = SVG_CHECK;
          btn.classList.add("in-lib");
          btn.title = "已在曲库中";
          btn.disabled = false;
        } else {
          btn.innerHTML = `${SVG_CHECK}<span>已入库</span>`;
          btn.className = "fnos-m-btn green";
          btn.title = "已在曲库中";
        }
      }
      toast(`已下载入库《${res.best.song_name}》(${(res.best.ext || "").toUpperCase()}) 至 ${dl.dir}`);
      auditCache = null;
      loadQualityMap();
      await loadDirs();
    } catch (e) {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = origHtml;
        if (isIconOnly) btn.title = "下载入库";
      }
      toast("下载失败: " + e.message, true);
    }
  }

  // ---- Tab 1: Online Channels (Charts, New Song Covers, Online Artists, Playlist Square & Search) ----
  async function renderDiscoverTab(root, initialQuery = "", isLoadingHome = false) {
    if (!root) return;
    const home = channelsHomeCache || {
      featured_charts: [],
      more_charts: [],
      new_songs: [],
      new_song_areas: [],
      artists: [],
      artist_regions: [],
      playlists: [],
      playlist_cats: [],
    };

    const replaceBanner = replaceTarget ? `
      <div class="fnos-m-card replace-banner">
        <div class="fnos-m-row" style="flex-wrap:wrap;gap:10px;">
          <div style="flex:1;min-width:240px;">
            <div style="font-size:13px;font-weight:600;color:var(--fnos-amber-txt,#fcd34d);">
              替换目标：${esc(replaceTarget.title)} ${replaceTarget.artist ? `— ${esc(replaceTarget.artist)}` : ""}
            </div>
            <div style="font-size:11.5px;color:var(--fnos-txt-1,#e5e7eb);margin-top:2px;">
              当前文件：${esc(replaceTarget.file_name)} · 先试听确认原版，再点击「下载并替换」自动移除旧文件
            </div>
          </div>
          <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer;">
            <input type="checkbox" id="ol-trash-old" checked style="accent-color:#fa2d48;" />
            旧文件移入飞牛回收站
          </label>
          <button type="button" class="fnos-m-btn" id="ol-exit-replace">退出替换</button>
        </div>
      </div>
    ` : "";

    root.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:24px;">
        ${replaceBanner}

        <div id="ol-search-area"></div>
        <div id="ol-channel-detail"></div>

        <div id="ol-discover-shelves" style="display:${lastSearchResults.length || initialQuery || channelDetail || pendingArtistName ? "none" : "flex"};flex-direction:column;gap:30px;">
          ${isLoadingHome ? renderHomeSkeletonHtml() : `

          ${(home.featured_charts || []).length ? `
          <section>
            <div class="fnos-sec-head">
              <h2 class="fnos-sec-title"><span>排行榜</span></h2>
              <span class="fnos-sec-sub">实时热度 Top 50</span>
            </div>
            <div class="fnos-chart-featured-grid">
              ${(home.featured_charts || []).map((ch) => {
                const tc = (ch.top_covers || []).filter(Boolean);
                const c1 = (ch.accent && ch.accent[0]) || "#fa2d48";
                const c2 = (ch.accent && ch.accent[1]) || "#8b5cf6";
                const artInner = tc.length >= 4
                  ? `<div class="fnos-chart-mosaic">${tc.slice(0, 4).map((u) => `<img src="${esc(proxyImgUrl(u))}" alt="" loading="lazy" decoding="async" />`).join("")}</div>`
                  : (tc[0] || ch.cover_url
                    ? `<img src="${esc(proxyImgUrl(tc[0] || ch.cover_url))}" alt="" loading="lazy" decoding="async" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;" />`
                    : "");
                return `
                  <div class="fnos-chart-card open-pl-btn" data-source="${esc(ch.source)}" data-id="${esc(ch.id)}" data-name="${esc(ch.name)}">
                    <div class="fnos-chart-editorial-art" style="background:linear-gradient(135deg,${esc(c1)},${esc(c2)});">
                      ${artInner}
                      <div class="fnos-chart-scrim">
                        <span class="fnos-chart-badge">${esc(ch.badge || "TOP 50")}</span>
                        <div>
                          <div class="fnos-chart-title-overlay">${esc(ch.name)}</div>
                          <div class="fnos-chart-sub-overlay">${esc(ch.subtitle || "")}</div>
                        </div>
                      </div>
                    </div>
                    ${(ch.top_tracks || []).length ? `
                    <div class="fnos-chart-top3">
                      ${(ch.top_tracks || []).map((t, i) => `
                        <div class="fnos-chart-line"><b>${i + 1}</b>${esc(t.title)} <span class="fnos-chart-artist">· ${esc(t.artist)}</span></div>
                      `).join("")}
                    </div>` : ""}
                  </div>
                `;
              }).join("")}
            </div>
          </section>` : ""}

          <section>
            <div class="fnos-sec-head">
              <h2 class="fnos-sec-title"><span>热门歌手</span></h2>
              <div class="fnos-sub-pills" id="ch-artist-pills">
                ${(home.artist_regions || []).map((rg) => `
                  <button type="button" class="fnos-sub-pill ${activeArtistRegion === rg.id ? "active" : ""}" data-region="${esc(rg.id)}">${esc(rg.label)}</button>
                `).join("")}
              </div>
            </div>
            <div class="fnos-grid-artists" id="ch-artist-grid"></div>
          </section>

          <section>
            <div class="fnos-sec-head">
              <h2 class="fnos-sec-title"><span>精选歌单</span></h2>
              <div class="fnos-sub-pills" id="ch-plcat-pills">
                ${(home.playlist_cats || []).map((cat) => `
                  <button type="button" class="fnos-sub-pill ${activePlaylistCat === cat ? "active" : ""}" data-cat="${esc(cat)}">${esc(cat)}</button>
                `).join("")}
              </div>
            </div>
            <div class="fnos-grid-albums" id="ch-pl-grid"></div>
          </section>

          <section>
            <div class="fnos-sec-head">
              <h2 class="fnos-sec-title"><span>新歌速递</span></h2>
              <div class="fnos-sub-pills" id="ch-newsong-pills">
                ${(home.new_song_areas || []).map((ar) => `
                  <button type="button" class="fnos-sub-pill ${activeNewSongArea === ar.id ? "active" : ""}" data-area="${esc(ar.id)}">${esc(ar.label)}</button>
                `).join("")}
              </div>
            </div>
            <div class="fnos-grid-albums" id="ch-newsong-grid"></div>
          </section>

          ${(home.more_charts || []).length ? `
          <section>
            <div class="fnos-sec-head">
              <h2 class="fnos-sec-title"><span>全球与分类榜单</span></h2>
            </div>
            <div class="fnos-grid-albums">
              ${(home.more_charts || []).map((ch) => `
                <div class="fnos-album-card open-pl-btn" data-source="${esc(ch.source)}" data-id="${esc(ch.id)}" data-name="${esc(ch.name)}">
                  <div class="fnos-art-wrap">
                    ${renderCoverBox({ src: proxyImgUrl(ch.cover_url), cls: "fnos-album-art" })}
                    ${ch.play_count ? `<span class="fnos-pl-badge">${esc(ch.play_count)}</span>` : ""}
                  </div>
                  <div class="fnos-album-name fnos-global-chart">${esc(ch.name.replace(/^Apple Music /, ""))}</div>
                  <div class="fnos-album-meta fnos-global-chart-meta">${esc(ch.source === "apple" ? "Apple Music" : ch.subtitle || "")}</div>
                </div>
              `).join("")}
            </div>
          </section>` : ""}
          `}
        </div>
      </div>
    `;

    const searchArea = root.querySelector("#ol-search-area");
    const detailArea = root.querySelector("#ol-channel-detail");
    const shelves = root.querySelector("#ol-discover-shelves");

    const renderNewSongsGrid = (songs) => {
      const grid = root.querySelector("#ch-newsong-grid");
      if (!grid) return;
      if (!songs?.length) {
        grid.innerHTML = `<div style="color:var(--fnos-txt-2,#9ca3af);font-size:13px;">暂无新歌数据</div>`;
        return;
      }
      grid.innerHTML = songs.map((s) => `
        <div class="fnos-album-card ns-card" data-title="${esc(s.title)}" data-artist="${esc(s.artist)}">
          <div class="fnos-art-wrap">
            ${renderCoverBox({ src: proxyImgUrl(s.cover_url), cls: "fnos-album-art" })}
            <div class="fnos-art-actions">
              <button type="button" class="fnos-art-circle-btn play-accent ns-play-btn" title="快速试听">${SVG_PLAY}</button>
              <button type="button" class="fnos-art-circle-btn ns-dl-btn" title="下载无损入库" aria-label="下载无损入库">${SVG_CLOUD_DL}</button>
              <button type="button" class="fnos-art-circle-btn ns-sim-btn" title="查找类似音乐" aria-label="查找类似音乐">${SVG_SPARK}</button>
            </div>
          </div>
          <div class="fnos-album-name">${esc(s.title)}</div>
          <div class="fnos-album-meta">${esc(s.artist || "未知歌手")}</div>
        </div>
      `).join("");
      grid.querySelectorAll(".ns-card").forEach((card) => {
        const title = card.dataset.title;
        const artist = card.dataset.artist;
        card.addEventListener("click", () => runSearch(`${title} ${artist.split(/[/,&、]/)[0] || ""}`.trim()));
        card.querySelector(".ns-play-btn")?.addEventListener("click", (e) => {
          e.stopPropagation();
          quickResolveAndPlay(title, artist, e.currentTarget);
        });
        card.querySelector(".ns-dl-btn")?.addEventListener("click", (e) => {
          e.stopPropagation();
          quickResolveAndDownload(title, artist, e.currentTarget, root);
        });
        card.querySelector(".ns-sim-btn")?.addEventListener("click", (e) => {
          e.stopPropagation();
          openSimilarTracksModal({ id: "", isVirtual: true, title, artist, album: "" });
        });
      });
    };

    const renderArtistsGrid = (artists) => {
      const grid = root.querySelector("#ch-artist-grid");
      if (!grid) return;
      if (!artists?.length) {
        grid.innerHTML = `<div style="color:var(--fnos-txt-2,#9ca3af);font-size:13px;">暂无歌手数据</div>`;
        return;
      }
      grid.innerHTML = artists.map((ar) => `
        <button type="button" class="fnos-artist-card open-ar-btn" data-id="${esc(ar.id)}" data-name="${esc(ar.name)}" data-cover="${esc(ar.cover_url || "")}">
          ${renderCoverBox({
            src: proxyImgUrl(ar.cover_url),
            cls: "fnos-artist-ava",
            fallbackText: ar.name || "?",
            circle: true,
          })}
          <span class="fnos-artist-name">${esc(ar.name)}</span>
          ${ar.music_size ? `<span class="fnos-artist-cnt">${ar.music_size} 首</span>` : ""}
        </button>
      `).join("");
      grid.querySelectorAll(".open-ar-btn").forEach((btn) => {
        btn.addEventListener("click", () => openArtistChannel(btn.dataset.id, btn.dataset.name, btn.dataset.cover));
      });
    };

    const renderPlaylistsGrid = (pls) => {
      const grid = root.querySelector("#ch-pl-grid");
      if (!grid) return;
      if (!pls?.length) {
        grid.innerHTML = `<div style="color:var(--fnos-txt-2,#9ca3af);font-size:13px;">暂无歌单数据</div>`;
        return;
      }
      grid.innerHTML = pls.map((p) => `
        <div class="fnos-album-card open-pl-btn" data-source="${esc(p.source || "netease")}" data-id="${esc(p.id)}" data-name="${esc(p.name)}">
          <div class="fnos-art-wrap">
            ${renderCoverBox({ src: proxyImgUrl(p.cover_url), cls: "fnos-album-art" })}
            ${p.play_count ? `<span class="fnos-pl-badge">${esc(p.play_count)}</span>` : ""}
          </div>
          <div class="fnos-album-name">${esc(p.name)}</div>
          <div class="fnos-album-meta">${p.track_count ? `${p.track_count} 首` : "精选歌单"}</div>
        </div>
      `).join("");
      grid.querySelectorAll(".open-pl-btn").forEach((el) => {
        el.addEventListener("click", () => openChannelPlaylist(el.dataset.source, el.dataset.id));
      });
    };

    const closeChannelMenu = () => {
      document.getElementById("fnos-am-ctx-menu")?.remove();
    };

    const openChannelMenu = (anchorBtn, items) => {
      closeChannelMenu();
      const menu = document.createElement("div");
      menu.id = "fnos-am-ctx-menu";
      menu.className = "fnos-am-menu";
      menu.innerHTML = items.map((it, idx) => `
        <button type="button" class="fnos-am-menu-item" data-mi="${idx}">
          ${it.icon}<span>${esc(it.label)}</span>
        </button>
      `).join("");
      document.body.appendChild(menu);
      const rect = anchorBtn.getBoundingClientRect();
      const mw = menu.offsetWidth || 196;
      const mh = menu.offsetHeight || 160;
      const left = Math.max(12, Math.min(window.innerWidth - mw - 12, rect.right - mw));
      const top = rect.bottom + 6 + mh > window.innerHeight - 12
        ? Math.max(12, rect.top - mh - 6)
        : rect.bottom + 6;
      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
      menu.querySelectorAll(".fnos-am-menu-item").forEach((el) => {
        el.addEventListener("click", (e) => {
          e.stopPropagation();
          const item = items[Number(el.dataset.mi)];
          closeChannelMenu();
          item?.action?.();
        });
      });
      const onDismiss = (e) => {
        if (e.type === "keydown" && e.key !== "Escape") return;
        if (e.type === "click" && (menu.contains(e.target) || anchorBtn.contains(e.target))) return;
        closeChannelMenu();
        document.removeEventListener("click", onDismiss, true);
        document.removeEventListener("keydown", onDismiss, true);
      };
      setTimeout(() => {
        document.addEventListener("click", onDismiss, true);
        document.addEventListener("keydown", onDismiss, true);
      }, 0);
    };

    const CHANNEL_PAGE_SIZE = 50;

    const buildPageTokens = (cur, totalPages) => {
      if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
      const tokens = [1];
      let start = Math.max(2, cur - 1);
      let end = Math.min(totalPages - 1, cur + 1);
      if (cur <= 3) { start = 2; end = 4; }
      else if (cur >= totalPages - 2) { start = totalPages - 3; end = totalPages - 1; }
      if (start > 2) tokens.push("...");
      for (let p = start; p <= end; p++) tokens.push(p);
      if (end < totalPages - 1) tokens.push("...");
      tokens.push(totalPages);
      return tokens;
    };

    const goToChannelPage = (targetPage) => {
      const d = channelDetail;
      if (!d) return;
      const ctx = d._ctx;
      if (ctx?.kind === "playlist") {
        openChannelPlaylist(ctx.source, ctx.id, targetPage, true);
      } else if (ctx?.kind === "artist") {
        openArtistChannel(ctx.id || d.id, ctx.name || d.name, ctx.cover || d.cover_url, targetPage, true);
      }
    };

    const renderChannelDetailView = () => {
      closeChannelMenu();
      if (!channelDetail) {
        detailArea.innerHTML = "";
        return;
      }
      const d = channelDetail;
      const tracks = d.tracks || [];
      const pageSize = Math.max(1, Number(d.limit || CHANNEL_PAGE_SIZE));
      const curPage = Math.max(1, Number(d.page || Math.floor(Number(d.offset || 0) / pageSize) + 1));
      const totalTracks = Math.max(tracks.length, Number(d.total || d.music_size || d.track_count || tracks.length));
      const totalPages = Math.max(1, Math.ceil(totalTracks / pageSize));
      const isLoadingPage = Boolean(d._loadingPage);
      const startRank = tracks.length ? Number(tracks[0]?.rank || ((curPage - 1) * pageSize + 1)) : 0;
      const endRank = tracks.length ? Number(tracks[tracks.length - 1]?.rank || (startRank + tracks.length - 1)) : 0;
      const activeId = getTrimPlayerStore()?.getState()?.currentTrack?.id || "";
      const subtitleText = d.is_artist
        ? (d.music_size ? `${d.music_size} 首歌曲 · ${d.album_size} 张专辑` : `${totalTracks} 首歌曲`)
        : [
            d.source === "apple" ? "Apple Music 官方榜单" : "在线歌单",
            d.play_count ? `播放 ${d.play_count}` : "",
            d.update_text || "",
          ].filter(Boolean).join(" · ");

      const headerCountText = totalPages > 1
        ? `共 ${totalTracks} 首 · 第 ${startRank}–${endRank} 首（${curPage}/${totalPages} 页）`
        : `${tracks.length} 首`;

      const pageTokens = totalPages > 1 ? buildPageTokens(curPage, totalPages) : [];
      const pagerHtml = totalPages > 1 ? `
        <div class="fnos-am-pager" id="ch-pager">
          <div class="fnos-am-pager-info">${isLoadingPage ? `正在加载第 ${d._loadingPage} 页...` : `第 ${curPage} / ${totalPages} 页 · 显示第 ${startRank}–${endRank} 首（共 ${totalTracks} 首）`}</div>
          <div class="fnos-am-pager-btns">
            <button type="button" class="fnos-am-page-btn" data-page="${curPage - 1}" ${(curPage <= 1 || isLoadingPage) ? "disabled" : ""}>上一页</button>
            ${pageTokens.map((tk) => tk === "..."
              ? `<span class="fnos-am-page-ellipsis">···</span>`
              : `<button type="button" class="fnos-am-page-btn ${tk === curPage ? "active" : ""}" data-page="${tk}" ${isLoadingPage ? "disabled" : ""}>${tk}</button>`
            ).join("")}
            <button type="button" class="fnos-am-page-btn" data-page="${curPage + 1}" ${(curPage >= totalPages || isLoadingPage) ? "disabled" : ""}>下一页</button>
          </div>
        </div>
      ` : "";

      detailArea.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:18px;">
          <button type="button" class="fnos-am-back" id="ch-detail-back">${SVG_BACK}<span>${discoverReturnToNative ? "返回歌手页" : "返回"}</span></button>
          <div class="fnos-am-hero">
            ${renderCoverBox({ src: proxyImgUrl(d.cover_url), cls: `fnos-am-art${d.is_artist ? " circle" : ""}`, circle: Boolean(d.is_artist) })}
            <div class="fnos-am-hero-body">
              <div class="fnos-am-title">${esc(d.name)}</div>
              ${subtitleText ? `<div class="fnos-am-sub">${esc(subtitleText)}</div>` : ""}
              <div class="fnos-am-actions">
                <button type="button" class="fnos-am-play-btn" id="ch-play-all">${SVG_PLAY}<span>${totalPages > 1 ? "播放本页" : "播放"}</span></button>
                <button type="button" class="fnos-am-sec-btn" id="ch-shuffle-all">${SVG_SHUFFLE}<span>${totalPages > 1 ? "本页随机" : "随机播放"}</span></button>
                <button type="button" class="fnos-am-icon-pill" id="ch-hero-more" aria-label="更多操作" title="更多操作">${SVG_MORE}</button>
              </div>
            </div>
          </div>
          <div class="fnos-am-sec-hdr" id="ch-tracks-hdr">
            <h3>${d.is_artist ? (curPage > 1 ? "全部曲目" : "热门歌曲") : "曲目列表"}</h3>
            <span>${esc(headerCountText)}</span>
          </div>
          <div class="fnos-am-list" style="opacity:${isLoadingPage ? "0.55" : "1"};transition:opacity 0.16s ease;">
            ${tracks.map((t, idx) => {
              const trackId = (t.in_library && t.local_guid) ? t.local_guid : t.vguid;
              const isPlaying = Boolean(activeId && trackId && activeId === trackId);
              const metaSub = d.is_artist
                ? (t.album || t.artist || "")
                : [t.artist, t.album].filter(Boolean).join(" · ");
              const rankLabel = String(t.rank || ((curPage - 1) * pageSize + idx + 1));
              return `
                <div class="fnos-am-row ${isPlaying ? "playing" : ""}" data-idx="${idx}">
                  <span class="fnos-am-rank">${isPlaying ? "♫" : rankLabel}</span>
                  <div class="fnos-am-thumb">
                    ${renderCoverBox({ src: proxyImgUrl(t.cover_url), cls: "fnos-m-cover" })}
                    <span class="fnos-am-thumb-play">${SVG_PLAY}</span>
                  </div>
                  <div class="fnos-am-info">
                    <div class="fnos-am-name">${esc(t.title)}</div>
                    ${metaSub ? `<div class="fnos-am-meta">${esc(metaSub)}</div>` : ""}
                  </div>
                  <span class="fnos-am-dur">${t.duration_ms ? fmtMs(t.duration_ms) : ""}</span>
                  <div class="fnos-am-row-actions">
                    <button type="button" class="fnos-am-icon-btn ch-tr-ver" data-idx="${idx}" title="切换版本" aria-label="切换版本">${SVG_VERSIONS}</button>
                    <button type="button" class="fnos-am-icon-btn ch-tr-dl ${t.in_library ? "in-lib" : ""}" data-idx="${idx}" title="${t.in_library ? "已在曲库中" : "下载入库"}" aria-label="${t.in_library ? "已在曲库中" : "下载入库"}">
                      ${t.in_library ? SVG_CHECK : SVG_CLOUD_DL}
                    </button>
                    <button type="button" class="fnos-am-icon-btn ch-tr-more" data-idx="${idx}" title="更多选项" aria-label="更多选项">${SVG_MORE}</button>
                  </div>
                </div>
              `;
            }).join("")}
          </div>
          ${pagerHtml}
        </div>
      `;

      detailArea.querySelector("#ch-detail-back")?.addEventListener("click", () => {
        closeChannelMenu();
        if (discoverReturnToNative) {
          closeFullPage();
          return;
        }
        ++channelDetailReqId;
        channelDetailLoading = false;
        channelDetail = null;
        detailArea.innerHTML = "";
        if (shelves && !lastSearchResults.length) shelves.style.display = "flex";
      });
      detailArea.querySelectorAll("#ch-pager .fnos-am-page-btn[data-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const targetPage = Number(btn.dataset.page);
          if (!targetPage || targetPage === curPage || targetPage < 1 || targetPage > totalPages) return;
          goToChannelPage(targetPage);
        });
      });
      detailArea.querySelector("#ch-play-all")?.addEventListener("click", () => {
        playChannelList(tracks, 0, false);
        renderChannelDetailView();
      });
      detailArea.querySelector("#ch-shuffle-all")?.addEventListener("click", () => {
        const startIdx = Math.floor(Math.random() * Math.max(1, tracks.length));
        playChannelList(tracks, startIdx, true);
        renderChannelDetailView();
      });
      detailArea.querySelector("#ch-hero-more")?.addEventListener("click", (e) => {
        e.stopPropagation();
        const items = [
          { icon: SVG_QUEUE_ADD, label: totalPages > 1 ? "本页全部添加到待播队列" : "全部添加到待播队列", action: () => queueAllChannelTracks(tracks) },
        ];
        if (d.is_artist) {
          items.push({
            icon: SVG_SEARCH,
            label: `全网搜索更多「${d.name}」作品`,
            action: () => {
              discoverReturnToNative = false;
              channelDetail = null;
              detailArea.innerHTML = "";
              runSearch(d.name || "");
            },
          });
          if (discoverReturnToNative) {
            items.push({
              icon: SVG_COMPASS,
              label: "浏览「发现」线上频道",
              action: () => {
                discoverReturnToNative = false;
                channelDetail = null;
                detailArea.innerHTML = "";
                if (shelves) shelves.style.display = "flex";
              },
            });
          }
        }
        openChannelMenu(e.currentTarget, items);
      });
      detailArea.querySelectorAll(".fnos-am-row").forEach((row) => {
        row.addEventListener("click", (e) => {
          if (e.target.closest(".fnos-am-row-actions")) return;
          const idx = Number(row.dataset.idx);
          playChannelList(tracks, idx, false, true);
          renderChannelDetailView();
        });
      });
      const downloadChannelItem = async (t, btnEl, forceResearch = false) => {
        if (!t) return;
        if (!t.vguid || forceResearch) {
          await quickResolveAndDownload(t.title, t.artist, btnEl, root);
          return;
        }
        const origHtml = btnEl ? btnEl.innerHTML : "";
        const target_dir = root?.querySelector("#ol-dir")?.value || selectedDownloadDir || "";
        const new_subdir = root?.querySelector("#ol-subdir")?.value.trim() || selectedDownloadSubdir || "";
        if (btnEl) {
          btnEl.disabled = true;
          btnEl.title = "正在匹配并下载入库...";
        }
        try {
          const dl = await api("/music/api/ext/online/download", {
            method: "POST",
            body: JSON.stringify({ vguid: t.vguid, target_dir, new_subdir }),
          });
          if (dl.indexed || dl.already_in_library) {
            t.in_library = true;
            if (dl.guid) t.local_guid = dl.guid;
            if (t.vguid) boundedSetAdd(downloadedVguids, t.vguid, CACHE_VGUID_MAX);
            renderChannelDetailView();
          } else if (btnEl) {
            btnEl.innerHTML = origHtml;
            btnEl.disabled = false;
            btnEl.title = "等待飞牛曲库扫描索引";
          }
          toast(
            dl.already_in_library
              ? `《${dl.title || t.title}》已在曲库中`
              : (dl.indexed ? `已下载《${dl.title || t.title}》至 ${dl.dir}` : `已下载《${dl.title || t.title}》至 ${dl.dir}，飞牛正在建立索引`)
          );
          auditCache = null;
          loadQualityMap();
          await loadDirs();
        } catch (err) {
          if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = origHtml;
            btnEl.title = "下载入库";
          }
          toast("下载失败: " + err.message, true);
        }
      };
      detailArea.querySelectorAll(".ch-tr-ver").forEach((b) => {
        b.addEventListener("click", (e) => {
          e.stopPropagation();
          const t = tracks[Number(b.dataset.idx)];
          if (!t) return;
          const useLocal = Boolean(t.in_library && t.local_guid);
          const vguid = String(t.vguid || "");
          openTrackVersionModal({
            id: useLocal ? String(t.local_guid) : (vguid || String(t.local_guid || "")),
            isVirtual: !useLocal && Boolean(vguid),
            title: t.title || "",
            artist: t.artist || "",
            album: t.album || "",
          }, b);
        });
      });
      detailArea.querySelectorAll(".ch-tr-dl").forEach((b) => {
        b.addEventListener("click", (e) => {
          e.stopPropagation();
          const t = tracks[Number(b.dataset.idx)];
          if (t) downloadChannelItem(t, b, false);
        });
      });
      detailArea.querySelectorAll(".ch-tr-more").forEach((b) => {
        b.addEventListener("click", (e) => {
          e.stopPropagation();
          const idx = Number(b.dataset.idx);
          const t = tracks[idx];
          if (!t) return;
          const dlBtn = b.parentElement?.querySelector(".ch-tr-dl");
          const firstArt = (t.artist || "").split(/[/,&、]/)[0].trim();
          openChannelMenu(b, [
            { icon: SVG_QUEUE_NEXT, label: "下一首播放", action: () => queueChannelTrack(t, true) },
            { icon: SVG_QUEUE_ADD, label: "添加到待播队列", action: () => queueChannelTrack(t, false) },
            { icon: SVG_CLOUD_DL, label: t.in_library ? "重新下载入库" : "下载入库", action: () => downloadChannelItem(t, dlBtn, Boolean(t.in_library)) },
            { icon: SVG_SPARK, label: "查找类似音乐", action: () => openSimilarTracksModal({ id: String((t.in_library && t.local_guid) ? t.local_guid : (t.vguid || "")), isVirtual: !(t.in_library && t.local_guid), title: t.title || "", artist: t.artist || "", album: t.album || "" }) },
            { icon: SVG_SEARCH, label: "查看全网音源版本", action: () => { channelDetail = null; detailArea.innerHTML = ""; runSearch(`${t.title} ${firstArt}`.trim()); } },
          ]);
        });
      });
    };
    activeChannelRefreshFn = () => {
      if (detailArea.isConnected && channelDetail) renderChannelDetailView();
    };

    const showDetailError = (msg, retryFn, fallbackQuery = "") => {
      detailArea.innerHTML = `
        <div class="fnos-err-pill">
          <div style="font-size:13px;color:var(--fnos-txt-1,rgba(255,255,255,0.78));">${esc(msg)}</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" class="fnos-m-btn primary" id="ch-err-retry">重新加载</button>
            ${fallbackQuery ? `<button type="button" class="fnos-m-btn" id="ch-err-search">${SVG_SEARCH}<span>改用全网搜索</span></button>` : ""}
            <button type="button" class="fnos-m-btn" id="ch-err-back">返回</button>
          </div>
        </div>
      `;
      detailArea.querySelector("#ch-err-retry")?.addEventListener("click", retryFn);
      detailArea.querySelector("#ch-err-search")?.addEventListener("click", () => {
        channelDetail = null;
        detailArea.innerHTML = "";
        runSearch(fallbackQuery);
      });
      detailArea.querySelector("#ch-err-back")?.addEventListener("click", () => {
        if (discoverReturnToNative) {
          closeFullPage();
          return;
        }
        channelDetail = null;
        detailArea.innerHTML = "";
        if (shelves) shelves.style.display = "flex";
      });
    };

    const openChannelPlaylist = async (source, id, page = 1, keepHero = false) => {
      ++searchRequest;
      const reqId = ++channelDetailReqId;
      channelDetailLoading = true;
      const targetPage = Math.max(1, Number(page || 1));
      if (shelves) shelves.style.display = "none";
      searchArea.innerHTML = "";
      if (keepHero && channelDetail) {
        channelDetail = { ...channelDetail, _loadingPage: targetPage };
        renderChannelDetailView();
      } else {
        channelDetail = null;
        detailArea.innerHTML = renderDetailSkeletonHtml(false);
      }
      try {
        const res = await api(`/music/api/ext/channels/playlist?source=${encodeURIComponent(source)}&id=${encodeURIComponent(id)}&page=${targetPage}&limit=${CHANNEL_PAGE_SIZE}`);
        if (reqId !== channelDetailReqId || !detailArea.isConnected) return;
        channelDetailLoading = false;
        channelDetail = {
          ...res,
          page: targetPage,
          limit: res.limit || CHANNEL_PAGE_SIZE,
          _loadingPage: 0,
          _ctx: { kind: "playlist", source, id },
        };
        renderChannelDetailView();
        if (keepHero) {
          detailArea.querySelector("#ch-tracks-hdr")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      } catch (e) {
        if (reqId !== channelDetailReqId || !detailArea.isConnected) return;
        channelDetailLoading = false;
        if (keepHero && channelDetail) {
          channelDetail = { ...channelDetail, _loadingPage: 0 };
          renderChannelDetailView();
          toast("翻页加载失败: " + (e.message || "请重试"), true);
        } else {
          showDetailError(e.message || "歌单暂时无法加载", () => openChannelPlaylist(source, id, targetPage, false));
        }
      }
    };

    const openArtistChannel = async (id, name, cover, page = 1, keepHero = false) => {
      ++searchRequest;
      const reqId = ++channelDetailReqId;
      channelDetailLoading = true;
      const targetPage = Math.max(1, Number(page || 1));
      if (shelves) shelves.style.display = "none";
      searchArea.innerHTML = "";
      if (keepHero && channelDetail) {
        channelDetail = { ...channelDetail, _loadingPage: targetPage };
        renderChannelDetailView();
      } else {
        channelDetail = null;
        detailArea.innerHTML = renderDetailSkeletonHtml(true);
      }
      try {
        const params = new URLSearchParams({
          name: name || "",
          cover: cover || "",
          page: String(targetPage),
          limit: String(CHANNEL_PAGE_SIZE),
        });
        if (id) params.set("id", id);
        const res = await api(`/music/api/ext/channels/artist?${params.toString()}`);
        if (reqId !== channelDetailReqId || !detailArea.isConnected) return;
        channelDetailLoading = false;
        channelDetail = {
          ...res,
          page: targetPage,
          limit: res.limit || CHANNEL_PAGE_SIZE,
          _loadingPage: 0,
          _ctx: { kind: "artist", id: res.id || id, name: name || res.name, cover: cover || res.cover_url },
        };
        renderChannelDetailView();
        if (keepHero) {
          detailArea.querySelector("#ch-tracks-hdr")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      } catch (e) {
        if (reqId !== channelDetailReqId || !detailArea.isConnected) return;
        channelDetailLoading = false;
        if (keepHero && channelDetail) {
          channelDetail = { ...channelDetail, _loadingPage: 0 };
          renderChannelDetailView();
          toast("翻页加载失败: " + (e.message || "请重试"), true);
        } else {
          showDetailError(e.message || "歌手热门曲目暂时无法加载", () => openArtistChannel(id, name, cover, targetPage, false), name || "");
        }
      }
    };

    const runSearch = async (queryOverride = null) => {
      const q = String(queryOverride !== null ? queryOverride : (lastSearchQuery || "")).trim();
      if (!q) return;
      ++channelDetailReqId; channelDetailLoading = false; channelDetail = null;
      const request = ++searchRequest;
      lastSearchQuery = q;
      const src = "KuwoMusicClient,NeteaseMusicClient,KugouMusicClient";
      if (shelves) shelves.style.display = "none";
      detailArea.innerHTML = "";
      searchArea.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:8px;">
          ${Array.from({ length: 6 }).map(() => `
            <div class="fnos-skel-row">
              <div class="fnos-skel" style="width:46px;height:46px;border-radius:8px;flex-shrink:0;"></div>
              <div style="flex:1;display:flex;flex-direction:column;gap:6px;">
                <div class="fnos-skel" style="width:40%;height:14px;"></div>
                <div class="fnos-skel" style="width:28%;height:11px;"></div>
              </div>
              <div class="fnos-skel" style="width:120px;height:28px;border-radius:8px;"></div>
            </div>
          `).join("")}
        </div>
      `;
      try {
        const params = new URLSearchParams({ q, sources: src });
        if (replaceTarget) {
          params.set("prefer_original", "1");
          params.set("target_title", replaceTarget.title || "");
          params.set("target_artist", replaceTarget.artist || "");
        }
        const res = await api(`/music/api/ext/online/search?${params.toString()}`);
        if (request !== searchRequest || !searchArea.isConnected) return;
        lastSearchResults = res.results || [];
        const hasTimeout = (res.errors || []).some((err) => err?.error === "timeout");
        searchArea.innerHTML = `
          <div class="fnos-m-row" style="margin-bottom:10px;">
            <span style="font-size:13.5px;font-weight:600;">检索结果（${lastSearchResults.length} 条${hasTimeout ? " · 部分音源超时" : ""}）</span>
            <button type="button" class="fnos-m-btn" id="ol-back-discover">${SVG_BACK}<span>${channelDetail ? "返回详情" : "返回发现"}</span></button>
          </div>
          ${!lastSearchResults.length && hasTimeout
            ? `<div class="fnos-err-pill"><span style="font-size:13px;color:var(--fnos-red-txt,#fca5a5);">音源响应超时，暂未返回结果，请重试</span><button type="button" class="fnos-m-btn" id="ol-srch-timeout-retry">重试</button></div>`
            : renderOnlineResultCards(lastSearchResults, replaceTarget)}
        `;
        searchArea.querySelector("#ol-srch-timeout-retry")?.addEventListener("click", () => runSearch(q));
        searchArea.querySelector("#ol-back-discover")?.addEventListener("click", () => {
          lastSearchResults = [];
          lastSearchQuery = "";
          searchArea.innerHTML = "";
          if (channelDetail) renderChannelDetailView();
          else if (shelves) shelves.style.display = "flex";
        });
        bindOnlineResultActions(searchArea, lastSearchResults, replaceTarget, root);
      } catch (e) {
        if (request !== searchRequest || !searchArea.isConnected) return;
        searchArea.innerHTML = `<div class="fnos-err-pill"><span style="font-size:13px;color:var(--fnos-red-txt,#fca5a5);">检索失败：${esc(e.message)}</span><button type="button" class="fnos-m-btn" id="ol-srch-retry">重试</button></div>`;
        searchArea.querySelector("#ol-srch-retry")?.addEventListener("click", () => runSearch(q));
      }
    };

    if (!isLoadingHome) {
      renderNewSongsGrid(home.new_songs || []);
      renderArtistsGrid(home.artists || []);
      renderPlaylistsGrid(home.playlists || []);
    }

    root.querySelectorAll("#ol-discover-shelves .open-pl-btn").forEach((el) => {
      el.addEventListener("click", () => openChannelPlaylist(el.dataset.source, el.dataset.id));
    });

    let newSongReqSeq = 0;
    let artistRegionReqSeq = 0;
    let plCatReqSeq = 0;

    root.querySelectorAll("#ch-newsong-pills .fnos-sub-pill").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const reqId = ++newSongReqSeq;
        const targetArea = btn.dataset.area;
        activeNewSongArea = targetArea;
        root.querySelectorAll("#ch-newsong-pills .fnos-sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        const grid = root.querySelector("#ch-newsong-grid");
        if (grid) grid.innerHTML = renderGridSkeletonHtml(6, false);
        try {
          const res = await api(`/music/api/ext/channels/new-songs?area=${encodeURIComponent(targetArea)}`);
          if (reqId !== newSongReqSeq || !root.isConnected) return;
          home.new_songs = res.items || [];
          renderNewSongsGrid(home.new_songs);
        } catch (e) {
          if (reqId !== newSongReqSeq || !root.isConnected) return;
          renderNewSongsGrid(home.new_songs || []);
          toast("加载新歌频道失败: " + e.message, true);
        }
      });
    });

    root.querySelectorAll("#ch-artist-pills .fnos-sub-pill").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const reqId = ++artistRegionReqSeq;
        const targetRegion = btn.dataset.region;
        activeArtistRegion = targetRegion;
        root.querySelectorAll("#ch-artist-pills .fnos-sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        const grid = root.querySelector("#ch-artist-grid");
        if (grid) grid.innerHTML = renderGridSkeletonHtml(8, true);
        try {
          const res = await api(`/music/api/ext/channels/artists?region=${encodeURIComponent(targetRegion)}`);
          if (reqId !== artistRegionReqSeq || !root.isConnected) return;
          home.artists = res.items || [];
          renderArtistsGrid(home.artists);
        } catch (e) {
          if (reqId !== artistRegionReqSeq || !root.isConnected) return;
          renderArtistsGrid(home.artists || []);
          toast("加载歌手频道失败: " + e.message, true);
        }
      });
    });

    root.querySelectorAll("#ch-plcat-pills .fnos-sub-pill").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const reqId = ++plCatReqSeq;
        const targetCat = btn.dataset.cat;
        activePlaylistCat = targetCat;
        root.querySelectorAll("#ch-plcat-pills .fnos-sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        const grid = root.querySelector("#ch-pl-grid");
        if (grid) grid.innerHTML = renderGridSkeletonHtml(6, false);
        try {
          const res = await api(`/music/api/ext/channels/playlists?cat=${encodeURIComponent(targetCat)}`);
          if (reqId !== plCatReqSeq || !root.isConnected) return;
          home.playlists = res.items || [];
          renderPlaylistsGrid(home.playlists);
        } catch (e) {
          if (reqId !== plCatReqSeq || !root.isConnected) return;
          renderPlaylistsGrid(home.playlists || []);
          toast("加载歌单频道失败: " + e.message, true);
        }
      });
    });

    root.querySelector("#ol-exit-replace")?.addEventListener("click", () => {
      replaceTarget = null;
      openFullPage({ tab: "discover" });
    });

    if (pendingArtistName) {
      const targetArtist = pendingArtistName;
      pendingArtistName = null;
      openArtistChannel("", targetArtist, "");
    } else if (initialQuery) {
      await runSearch(initialQuery);
    } else if (lastSearchResults.length) {
      searchArea.innerHTML = `
        <div class="fnos-m-row" style="margin-bottom:10px;">
          <span style="font-size:13.5px;font-weight:600;">上次检索结果（${lastSearchResults.length} 条）</span>
          <button type="button" class="fnos-m-btn" id="ol-back-discover">${SVG_BACK}<span>返回在线频道</span></button>
        </div>
        ${renderOnlineResultCards(lastSearchResults, replaceTarget)}
      `;
      searchArea.querySelector("#ol-back-discover")?.addEventListener("click", () => {
        lastSearchResults = [];
        lastSearchQuery = "";
        searchArea.innerHTML = "";
        if (channelDetail) renderChannelDetailView();
        else if (shelves) shelves.style.display = "flex";
      });
      bindOnlineResultActions(searchArea, lastSearchResults, replaceTarget, root);
    } else if (channelDetail) {
      renderChannelDetailView();
    }
  }

  // ---- Tab 2: Official Origin Verification, Live/Cover Separation & Side-by-Side Compare ----
  async function renderVersionsTab(root) {
    const a = auditCache || { tracks: [], issues: {} };
    const flagged = a.issues?.version_warnings || [];
    const liveCovers = a.issues?.live_covers || [];
    const verified = a.issues?.verified_overrides || [];
    const ignored = a.issues?.ignored_overrides || [];
    const allTracks = a.tracks || [];

    if (compareState?.guid) {
      root.innerHTML = renderDetailSkeletonHtml(false);
      if (compareState.loading) {
        const requested = compareState;
        try {
          const res = await api(`/music/api/ext/online/compare?guid=${encodeURIComponent(requested.guid)}`);
          if (compareState !== requested || !root.isConnected) return;
          compareState = { ...res, loading: false, guid: requested.guid };
        } catch (e) {
          root.innerHTML = `<div class="fnos-m-card" style="color:var(--fnos-red-txt,#f87171);">比对失败: ${esc(e.message)} <button class="fnos-m-btn" id="cmp-back">返回列表</button></div>`;
          upgradeCustomSelect(root.querySelector("#ol-dir"), { variant: "form" });
      root.querySelector("#cmp-back")?.addEventListener("click", () => { compareState = null; renderVersionsTab(root); });
          return;
        }
      }
      const loc = compareState.local;
      const sims = compareState.similar || [];
      const locVa = (allTracks.find((x) => x.guid === loc.guid)?.version) || {};

      root.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:18px;">
          <div class="fnos-m-row">
            <div style="font-size:16px;font-weight:700;">原版比对与相似推荐：${esc(loc.title)} — ${esc(loc.artist_str)}</div>
            <button type="button" class="fnos-m-btn" id="cmp-back">${SVG_BACK}<span>返回清单</span></button>
          </div>

          <div class="fnos-compare-grid">
            <div class="fnos-m-card">
              ${renderCoverBox({
                src: localCoverUrl(loc.cover_guid, "track", 400),
                cls: "fnos-album-art",
              })}
              <div style="font-size:12px;color:var(--fnos-txt-2,#9ca3af);margin-top:12px;">当前曲库版本</div>
              <div style="font-size:15px;font-weight:700;margin-top:4px;">${esc(loc.title)}</div>
              <div style="font-size:12.5px;color:var(--fnos-txt-1,#d1d5db);margin-top:3px;">${esc(loc.artist_str || "未知歌手")}</div>
              <div style="font-size:12px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;">专辑：${esc(loc.album || "未知")} ${loc.year ? `(${esc(loc.year)})` : ""}</div>
              <div style="font-size:12px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;">${fmtMs(loc.duration_ms)} · ${esc((loc.suffix || "").toUpperCase())} ${loc.bit_depth || 16}bit/${Math.round((loc.sample_rate || 0) / 100) / 10}kHz</div>
              <div style="font-size:11px;color:var(--fnos-txt-muted,rgba(255,255,255,0.42));margin-top:4px;word-break:break-all;">${esc(loc.file_name)}</div>

              <button type="button" class="fnos-m-btn primary" id="cmp-play-local" style="margin-top:12px;">${SVG_PLAY}<span>试听当前版本</span></button>
              <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--fnos-border-soft,rgba(255,255,255,0.08));">
                <div style="font-size:11.5px;color:var(--fnos-amber-txt,#fcd34d);font-weight:600;margin-bottom:5px;">识别依据</div>
                ${(locVa.reasons || []).length ? locVa.reasons.map((r) => `
                  <div style="font-size:11.5px;color:var(--fnos-txt-1,#e5e7eb);margin-bottom:3px;">• ${esc(r.label)}：${esc(r.detail)}</div>
                `).join("") : `<div style="font-size:11.5px;color:var(--fnos-green-txt,#34d399);">未触发非原版特征，可核对右侧原版或探索相似曲目。</div>`}
              </div>

              ${(compareState.origin_info?.original_artists?.length || compareState.official_ref?.canonical_album || compareState.official_ref?.canonical_date) ? `
              <div style="margin-top:10px;padding:9px 10px;border-radius:10px;background:rgba(16,185,129,0.08);border:1px solid rgba(16,185,129,0.28);">
                <div style="font-size:11px;color:var(--fnos-green-bright,#6ee7b7);font-weight:600;margin-bottom:3px;">原唱与发行资料</div>
                ${compareState.origin_info?.original_artists?.length ? `<div style="font-size:11.5px;color:var(--fnos-txt-0,#ecfdf5);">官方原唱：${esc(compareState.origin_info.original_artists.join(" / "))}《${esc(compareState.origin_info.original_song || loc.title)}》</div>` : ""}
                ${compareState.official_ref?.canonical_album ? `<div style="font-size:11.5px;color:var(--fnos-txt-0,#ecfdf5);margin-top:2px;">发行专辑：《${esc(compareState.official_ref.canonical_album)}》</div>` : ""}
                ${compareState.official_ref?.canonical_date ? `<div style="font-size:11px;color:var(--fnos-green-txt,#a7f3d0);margin-top:2px;">首发行日期：${esc(compareState.official_ref.canonical_date)}</div>` : ""}
              </div>` : ""}

              <div style="display:flex;flex-direction:column;gap:8px;margin-top:12px;">
                <label style="display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--fnos-txt-1,#d1d5db);cursor:pointer;">
                  <input type="checkbox" id="ol-trash-old" checked style="accent-color:#fa2d48;" />
                  替换时旧文件移入飞牛回收站
                </label>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  <button type="button" class="fnos-m-btn green" id="cmp-mark-ok">${SVG_CHECK}<span>确认为原版</span></button>
                  <button type="button" class="fnos-m-btn" id="cmp-ignore">${SVG_EYE_OFF}<span>忽略提醒</span></button>
                  <button type="button" class="fnos-m-btn danger" id="cmp-del-old">${SVG_TRASH}<span>仅删除</span></button>
                </div>
              </div>
            </div>

            <div style="display:flex;flex-direction:column;gap:18px;">
              <div>
                <div class="fnos-sec-title" style="font-size:15px;margin-bottom:10px;">
                  <span>线上版本候选</span>
                  <span class="fnos-sec-sub">下载入库可保留当前版本</span>
                </div>
                <form id="cmp-search" class="fnos-dir-strip" style="margin-bottom:12px;flex-wrap:wrap;">
                  <input id="cmp-keywords" class="fnos-m-input" aria-label="版本比对关键词" style="flex:1;min-width:140px;" value="${esc(compareState.search_query || "")}" maxlength="160" />
                  <button type="submit" class="fnos-m-btn primary">${SVG_SEARCH}<span>搜索版本</span></button>
                  <button type="button" class="fnos-m-btn" id="cmp-reset-query">恢复默认</button>
                </form>
                <div class="fnos-dir-strip" style="margin-bottom:12px;">
                  <label for="ol-dir" style="display:inline-flex;align-items:center;gap:5px;">${SVG_FOLDER}<span>下载目录</span></label>
                  <div class="fnos-select-wrap" style="flex:1;min-width:140px;">
                    <select id="ol-dir" class="fnos-m-select" style="width:100%;">
                      ${dirCache.map((d) => `<option value="${esc(d.path)}" ${d.path === selectedDownloadDir ? "selected" : ""}>${esc(d.path)}</option>`).join("")}
                    </select>
                  </div>
                  <input type="text" id="ol-subdir" class="fnos-m-input" aria-label="下载子目录" placeholder="可选子目录" style="width:140px;" />
                </div>
                <div id="cmp-cands-box" aria-live="polite"></div>
              </div>

              <div>
                <div class="fnos-sec-title" style="font-size:15px;margin-bottom:10px;">
                  <span>相似音乐 & 同歌手推荐</span>
                </div>
                <div id="cmp-sim-box">${renderOnlineResultCards(sims, null)}</div>
              </div>
            </div>
          </div>
        </div>
      `;

      root.querySelector("#cmp-back")?.addEventListener("click", () => { compareState = null; renderVersionsTab(root); });
      root.querySelector("#cmp-mark-ok")?.addEventListener("click", async () => {
        await api("/music/api/ext/library/version-mark", { method: "POST", body: JSON.stringify({ guid: loc.guid, mark: "verified" }) });
        toast("已手动标为原版，不再提醒");
        compareState = null;
        auditCache = await api("/music/api/ext/library/audit").catch(() => null);
        renderFullPage();
      });
      root.querySelector("#cmp-ignore")?.addEventListener("click", async () => {
        await api("/music/api/ext/library/version-mark", { method: "POST", body: JSON.stringify({ guid: loc.guid, mark: "ignored" }) });
        toast("已忽略该提醒");
        compareState = null;
        auditCache = await api("/music/api/ext/library/audit").catch(() => null);
        renderFullPage();
      });
      root.querySelector("#cmp-del-old")?.addEventListener("click", async () => {
        if (!confirm(`将《${loc.file_name}》和独占的同名歌词移入飞牛回收站？`)) return;
        await api("/music/api/ext/library/delete", { method: "POST", body: JSON.stringify({ guid: loc.guid, permanent: false }) });
        toast("已删除并触发曲库刷新");
        compareState = null;
        auditCache = await api("/music/api/ext/library/audit").catch(() => null);
        loadQualityMap();
        renderFullPage();
      });
      root.querySelector("#cmp-play-local")?.addEventListener("click", () => playComparisonLocal(loc));
      const compare = compareState;
      const box = root.querySelector("#cmp-cands-box");
      const keywords = root.querySelector("#cmp-keywords");
      const paintCandidates = () => {
        const candidates = compare.candidates || [];
        const other = compare.other_matches || [];
        box.innerHTML = `
          <div id="cmp-matching-results">${candidates.length ? renderOnlineResultCards(candidates, loc)
            : `<div class="fnos-m-card">${compare.search_timed_out
              ? "有音源响应超时，暂未找到同一首歌。可重试或调整关键词。"
              : "没有找到同一首歌的候选，可以调整上方关键词。"}</div>`}</div>
          ${other.length ? `<div class="fnos-sec-title" style="font-size:13px;margin:12px 0 8px;">关键词的其他结果</div>
            <div id="cmp-other-results">${renderOnlineResultCards(other, null)}</div>` : ""}
        `;
        bindOnlineResultActions(box.querySelector("#cmp-matching-results"), candidates, loc, root);
        if (other.length) bindOnlineResultActions(box.querySelector("#cmp-other-results"), other, null, root);
      };
      let revision = 0;
      const searchVersions = async () => {
        const request = ++revision;
        const q = keywords.value.trim() || compare.default_query;
        keywords.value = q;
        box.innerHTML = renderDetailSkeletonHtml(false);
        try {
          const params = new URLSearchParams({ guid: loc.guid, q });
          const res = await api(`/music/api/ext/online/compare?${params}`);
          if (request !== revision || compareState !== compare || !box.isConnected) return;
          compare.search_query = res.search_query;
          compare.candidates = res.candidates;
          compare.other_matches = res.other_matches;
          compare.search_timed_out = res.search_timed_out;
          paintCandidates();
        } catch (error) {
          if (request === revision && compareState === compare && box.isConnected) box.textContent = error.message;
        }
      };
      root.querySelector("#cmp-search")?.addEventListener("submit", (event) => {
        event.preventDefault();
        searchVersions();
      });
      root.querySelector("#cmp-reset-query")?.addEventListener("click", () => {
        keywords.value = compare.default_query;
        searchVersions();
      });
      paintCandidates();
      bindOnlineResultActions(root.querySelector("#cmp-sim-box"), sims, null, root);
      return;
    }

    root.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:22px;">
        <div class="fnos-m-card" style="padding:11px 14px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
          <div style="font-size:12px;color:var(--fnos-txt-1,rgba(255,255,255,0.72));line-height:1.5;">
            <b>官方原唱核验：</b>接入网易云官方 <code>originCoverType</code> 原唱标识 + MusicBrainz / iTunes 首版档案，区分「重录/混音/伴奏」与「舞台 Live / 翻唱」；官方认证原唱（含精选集、原生 Live）不再误报。
          </div>
          <button type="button" class="fnos-m-btn" id="ver-rescan-btn">${SVG_REPLACE}<span>重新核验</span></button>
        </div>

        <section>
          <div class="fnos-sec-title" style="font-size:16px;">
            <span>建议换原版 · 重录 / 伴奏 / 混音 / 重复（${flagged.length} 首）</span>
          </div>
          ${flagged.length ? `
            <div style="display:flex;flex-direction:column;gap:8px;">
              ${flagged.map((t) => {
                const va = t.version || {};
                return `
                  <div class="fnos-m-track" style="flex-wrap:wrap;">
                    ${renderCoverBox({
                      src: localCoverUrl(t.cover_guid, "track", 160),
                      cls: "fnos-m-cover",
                    })}
                    <div style="flex:1;min-width:220px;">
                      <div style="font-size:13px;font-weight:600;">${esc(t.title)} — ${esc(t.artist)}</div>
                      <div style="font-size:11.5px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;">专辑：${esc(t.album || "未知")} · ${esc(t.file_name)}</div>
                      <div style="margin-top:5px;display:flex;flex-wrap:wrap;gap:4px;">
                        ${(va.reasons || []).map((r) => `<span class="fnos-m-tag warn" title="${esc(r.detail)}">${esc(r.label)}：${esc(r.detail)}</span>`).join("")}
                      </div>
                    </div>
                    <div style="display:flex;gap:6px;flex-wrap:wrap;">
                      <button type="button" class="fnos-m-btn amber ver-compare-btn" data-guid="${esc(t.guid)}">${SVG_SEARCH}<span>线上比对 & 换原版</span></button>
                      <button type="button" class="fnos-m-btn green ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="verified">${SVG_CHECK}<span>保留此版</span></button>
                      <button type="button" class="fnos-m-btn ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="ignored">${SVG_EYE_OFF}<span>忽略</span></button>
                      <button type="button" class="fnos-m-btn danger ver-del-btn" data-guid="${esc(t.guid)}" data-name="${esc(t.file_name)}">${SVG_TRASH}</button>
                    </div>
                  </div>
                `;
              }).join("")}
            </div>
          ` : `<div class="fnos-m-card" style="color:var(--fnos-green-txt,#34d399);font-size:13px;">没有检测到重录 / 伴奏 / 混音或重复曲目。</div>`}
        </section>

        ${liveCovers.length ? `
        <section>
          <div class="fnos-sec-title" style="font-size:15px;">
            <span>舞台 Live / 翻唱版本（${liveCovers.length} 首）</span>
            <span class="fnos-sec-sub">并非错误版本，可按个人喜好保留，或点「对比原唱」直达官方原唱录音室版</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px;">
            ${liveCovers.map((t) => {
              const va = t.version || {};
              const origLabel = va.original_artists?.length
                ? `官方原唱：${va.original_artists.join(" / ")}《${va.original_song || t.title}》`
                : (va.origin_summary || "现场 / 舞台版本");
              return `
                <div class="fnos-m-track" style="flex-wrap:wrap;">
                  ${renderCoverBox({
                    src: localCoverUrl(t.cover_guid, "track", 160),
                    cls: "fnos-m-cover",
                  })}
                  <div style="flex:1;min-width:220px;">
                    <div style="font-size:13px;font-weight:600;">${esc(t.title)} — ${esc(t.artist)}</div>
                    <div style="font-size:11.5px;color:var(--fnos-txt-2,#9ca3af);margin-top:2px;">专辑：${esc(t.album || "未知")} · ${esc(t.file_name)}</div>
                    <div style="margin-top:5px;display:flex;flex-wrap:wrap;gap:4px;">
                      <span class="fnos-m-tag info">${esc(origLabel)}</span>
                    </div>
                  </div>
                  <div style="display:flex;gap:6px;flex-wrap:wrap;">
                    <button type="button" class="fnos-m-btn ver-compare-btn" data-guid="${esc(t.guid)}">${SVG_SEARCH}<span>对比原唱</span></button>
                    <button type="button" class="fnos-m-btn green ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="verified">${SVG_CHECK}<span>保留此版</span></button>
                    <button type="button" class="fnos-m-btn ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="ignored">${SVG_EYE_OFF}<span>忽略</span></button>
                  </div>
                </div>
              `;
            }).join("")}
          </div>
        </section>` : ""}

        ${verified.length ? `
        <section>
          <div class="fnos-sec-title" style="font-size:14px;"><span>已手动确认保留（${verified.length} 首）</span></div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;">
            ${verified.map((t) => `
              <div class="fnos-chip">
                <span>${esc(t.title)} — ${esc(t.artist)}</span>
                <button type="button" class="ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="auto" style="background:none;border:none;color:var(--fnos-txt-2,#9ca3af);cursor:pointer;font-size:11px;">取消保留</button>
              </div>
            `).join("")}
          </div>
        </section>` : ""}

        ${ignored.length ? `
        <section>
          <div class="fnos-sec-title" style="font-size:14px;"><span>已忽略提醒（${ignored.length} 首）</span></div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;">
            ${ignored.map((t) => `
              <div class="fnos-chip">
                <span>${esc(t.title)} — ${esc(t.artist)}</span>
                <button type="button" class="ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="auto" style="background:none;border:none;color:var(--fnos-txt-2,#9ca3af);cursor:pointer;font-size:11px;">取消忽略</button>
              </div>
            `).join("")}
          </div>
        </section>` : ""}

        <section>
          <div class="fnos-m-row" style="margin-bottom:10px;flex-wrap:wrap;">
            <span style="font-size:15px;font-weight:700;">全部本地曲库（手动标记 / 找相似音乐）</span>
            <input type="text" id="ver-filter" class="fnos-m-input" placeholder="筛选歌名 / 歌手 / 文件名..." style="width:240px;" />
          </div>
          <div id="ver-all-list" style="display:flex;flex-direction:column;gap:6px;"></div>
        </section>
      </div>
    `;

    root.querySelector("#ver-rescan-btn")?.addEventListener("click", async (e) => {
      e.target.disabled = true;
      await api("/music/api/ext/library/scan", { method: "POST", body: "{}" }).catch(() => {});
      setTimeout(async () => {
        auditCache = await api("/music/api/ext/library/audit?refresh=1").catch(() => null);
        renderFullPage();
        toast("已完成官方原唱重新核验");
      }, 1500);
    });

    const bindVersionEvents = (scope) => {
      scope.querySelectorAll(".ver-compare-btn").forEach((b) => {
        b.addEventListener("click", () => {
          compareState = { loading: true, guid: b.dataset.guid };
          renderVersionsTab(root);
        });
      });
      scope.querySelectorAll(".ver-mark-btn").forEach((b) => {
        b.addEventListener("click", async () => {
          await api("/music/api/ext/library/version-mark", {
            method: "POST",
            body: JSON.stringify({ guid: b.dataset.guid, mark: b.dataset.mark }),
          });
          auditCache = await api("/music/api/ext/library/audit").catch(() => null);
          renderFullPage();
          toast(b.dataset.mark === "verified" ? "已确认保留并移出提醒" : b.dataset.mark === "ignored" ? "已忽略该版本提醒" : b.dataset.mark === "flagged" ? "已手动标为非原版待换" : "已恢复自动识别");
        });
      });
      scope.querySelectorAll(".ver-del-btn").forEach((b) => {
        b.addEventListener("click", async () => {
          if (!confirm(`确定删除本地文件《${b.dataset.name}》吗？（将移入飞牛回收站）`)) return;
          await api("/music/api/ext/library/delete", {
            method: "POST",
            body: JSON.stringify({ guid: b.dataset.guid, permanent: false }),
          });
          toast("已移入飞牛回收站并刷新曲库");
          auditCache = await api("/music/api/ext/library/audit").catch(() => null);
          loadQualityMap();
          renderFullPage();
        });
      });
    };

    const allBox = root.querySelector("#ver-all-list");
    const renderAll = (kw = "") => {
      const q = kw.trim().toLowerCase();
      const rows = q
        ? allTracks.filter((t) => `${t.title} ${t.artist} ${t.album} ${t.file_name}`.toLowerCase().includes(q))
        : allTracks.slice(0, 30);
      allBox.innerHTML = rows.map((t) => {
        const va = t.version || {};
        const isFlagged = va.is_flagged;
        return `
          <div class="fnos-m-track" style="padding:8px 10px;">
            ${renderCoverBox({
              src: localCoverUrl(t.cover_guid, "track", 160),
              cls: "fnos-m-cover",
            })}
            <div style="flex:1;min-width:0;">
              <div style="font-size:12.5px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                ${esc(t.title)} — ${esc(t.artist)}
              </div>
              <div style="font-size:11px;color:var(--fnos-txt-2,#9ca3af);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                ${esc((t.suffix || "").toUpperCase())} ${t.bit_depth || 16}bit · ${esc(t.album || "")} · ${esc(t.file_name)}
              </div>
            </div>
            <button type="button" class="fnos-m-btn ver-compare-btn" data-guid="${esc(t.guid)}">${SVG_SEARCH}<span>比对 / 相似</span></button>
            ${va.manual_mark === "ignored" ? `
              <button type="button" class="fnos-m-btn ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="auto">${SVG_EYE_OFF}<span>取消忽略</span></button>
            ` : `
              <button type="button" class="fnos-m-btn ${isFlagged ? "green" : "amber"} ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="${isFlagged ? "verified" : "flagged"}">
                ${isFlagged ? `${SVG_CHECK}<span>标为原版</span>` : `${SVG_FLAG}<span>标为非原版</span>`}
              </button>
              ${isFlagged ? `<button type="button" class="fnos-m-btn ver-mark-btn" data-guid="${esc(t.guid)}" data-mark="ignored">${SVG_EYE_OFF}<span>忽略</span></button>` : ""}
            `}
          </div>
        `;
      }).join("") + (!q && allTracks.length > 30 ? `<div style="font-size:11.5px;color:var(--fnos-txt-2,#9ca3af);text-align:center;padding:6px;">展示前 30 首，输入关键词可筛选全部 ${allTracks.length} 首</div>` : "");
      bindVersionEvents(allBox);
    };

    renderAll("");
    bindVersionEvents(root);
    root.querySelector("#ver-filter")?.addEventListener("input", (e) => renderAll(e.target.value));
  }

  // ---- Tab 3: Cover (1200px HD) & Clean Lyric Upgrade Scanner ----
  function isUpgradeActive() {
    return upgradeStarting || ["upgrading", "scanning"].includes(upgradeJob?.phase);
  }

  function paintUpgradeNavigation() {
    const btn = document.getElementById("fnos-nav-organize-btn");
    const label = btn?.querySelector(".fnos-nav-label");
    if (!label) return;
    let badge = btn.querySelector(".fnos-nav-upgrade");
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "fnos-nav-upgrade";
      badge.setAttribute("aria-hidden", "true");
      label.after(badge);
    }
    const active = isUpgradeActive();
    const text = upgradeStarting ? "启动中" : upgradeJob?.phase === "scanning" ? "扫描中"
      : active ? `${upgradeJob.done}/${upgradeJob.total}` : "";
    if (badge.textContent !== text) badge.textContent = text;
    badge.hidden = !active || label.style.opacity === "0";
    btn.title = active ? `曲库整理 · ${text}` : "曲库整理";
  }

  function paintUpgradeProgress(root = document.getElementById("fnos-pg-content")) {
    paintUpgradeNavigation();
    if (!root || pageTab !== "audit") return;
    const active = isUpgradeActive();
    const status = root.querySelector("#au-job-status");
    const job = upgradeJob;
    if (status) {
      const text = upgradeStarting ? "正在启动升级…" : !job ? "" :
        job.phase === "upgrading" ? `正在升级 · 已处理 ${job.done} / ${job.total} 首` :
        job.phase === "scanning" ? `已处理 ${job.total} 首，正在请求飞牛扫描…` :
        ["failed", "interrupted"].includes(job.phase) ? `任务中断 · 已处理 ${job.done} / ${job.total} 首，请重新扫描确认剩余曲目` :
        `本次升级 · ${job.complete} 首完成${job.total > job.complete ? `，${job.total - job.complete} 首未全部更新` : ""}${job.scan?.fnos ? "，已请求飞牛扫描" : job.scan ? "，飞牛扫描请求未成功" : ""}`;
      if (status.textContent !== text) status.textContent = text;
      status.hidden = !text;
    }
    const results = root.querySelector("#au-job-results");
    if (results) {
      const items = upgradeStarting ? [] : job?.results || [];
      const html = items.map((item) => `
        <li style="display:flex;align-items:baseline;flex-wrap:wrap;gap:6px;">
          <strong style="font-size:12px;">${esc(item.title)}</strong>
          ${item.checks.map((check) => `<span class="fnos-m-tag ${check.ok ? "flac" : "warn"}">${esc(check.message)}</span>`).join("")}
        </li>
      `).join("");
      if (results.dataset.rendered !== html) {
        results.dataset.rendered = html;
        results.innerHTML = html;
      }
      results.hidden = !items.length;
    }
    const handled = new Set(job?.results?.map((item) => item.guid));
    for (const button of root.querySelectorAll(".au-enrich, #au-enrich-all, #au-scan-now, #au-scan-upgrades")) {
      button.disabled = active;
      if (button.matches(".au-enrich")) {
        const label = button.querySelector("span");
        if (label) {
          label.dataset.idle ||= label.textContent;
          const text = active && job?.current === button.dataset.guid ? "升级中…" :
            active && handled.has(button.dataset.guid) ? "已处理" : label.dataset.idle;
          if (label.textContent !== text) label.textContent = text;
        }
      }
    }
  }

  async function syncUpgradeJob() {
    if (upgradePoll) return upgradePoll;
    if (upgradeStarting) return;
    const observed = upgradeJob;
    upgradePoll = (async () => {
      try {
        const { job } = await api("/music/api/ext/library/upgrade-job");
        if (upgradeStarting || upgradeJob !== observed) return;
        upgradeJob = job;
        paintUpgradeProgress();
        if (job && ["finished", "interrupted", "failed"].includes(job.phase) && lastFinishedUpgrade !== job.id) {
          lastFinishedUpgrade = job.id;
          try {
            const refreshed = await api("/music/api/ext/library/scan-upgrades");
            if (upgradeStarting || upgradeJob?.id !== job.id) return;
            upgradeScanCache = refreshed;
            auditCache = null;
            const root = document.getElementById("fnos-pg-content");
            if (pageOpen && pageTab === "audit" && root) await renderAuditTab(root);
          } catch {
            if (lastFinishedUpgrade === job.id) lastFinishedUpgrade = null;
          }
        }
      } finally {
        upgradePoll = null;
      }
    })();
    return upgradePoll;
  }

  async function startUpgradeJob(items) {
    if (isUpgradeActive()) return;
    upgradeStarting = true;
    organizerTab = "audit";
    paintUpgradeProgress();
    try {
      const data = await api("/music/api/ext/library/upgrade-job", {
        method: "POST", body: JSON.stringify({ items }),
      });
      upgradeJob = data.job;
    } catch (error) {
      toast(`无法启动升级：${error.message}`, true);
    } finally {
      upgradeStarting = false;
      paintUpgradeProgress();
      syncUpgradeJob().catch(() => {});
    }
  }

  async function renderAuditTab(root) {
    const a = auditCache || await api("/music/api/ext/library/audit").catch(() => null);
    if (!root.isConnected || !pageOpen || pageTab !== "audit") return;
    if (!a) { root.innerHTML = `<div class="fnos-err-pill"><span>读取曲库统计失败</span></div>`; return; }

    const up = upgradeScanCache;
    const upItems = up?.items || [];

    root.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:18px;">
        <div class="fnos-m-card">
          <div class="fnos-m-row" style="flex-wrap:wrap;gap:10px;">
            <div>
              <span class="fnos-m-tag">总曲目 ${a.total}</span>
              <span class="fnos-m-tag hires">Hi-Res 24bit ${a.hires_count}</span>
              <span class="fnos-m-tag flac">无损 ${a.lossless_count}</span>
              ${up ? `<span class="fnos-m-tag warn">可升级高清封面 ${up.cover_upgradable_count}</span>` : `<span class="fnos-m-tag warn">缺封面 ${a.missing_cover_count}</span>`}
              ${up ? `<span class="fnos-m-tag info">可清洗/升级歌词 ${up.lyric_upgradable_count}</span>` : `<span class="fnos-m-tag warn">缺歌词 ${a.missing_lyric_count}</span>`}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="fnos-m-btn primary" id="au-scan-upgrades">${SVG_SEARCH}<span>${up ? "重新扫描海报与歌词" : "扫描海报与歌词更新"}</span></button>
              ${upItems.length ? `<button type="button" class="fnos-m-btn green" id="au-enrich-all">${SVG_SPARK}<span>一键升级全部 (${upItems.length})</span></button>` : ""}
              <button type="button" class="fnos-m-btn" id="au-scan-now">触发飞牛扫描</button>
            </div>
          </div>
          <div id="au-job-status" role="status" hidden style="font-size:13px;margin-top:12px;"></div>
          <ul id="au-job-results" aria-label="本次升级结果" hidden style="list-style:none;padding:0;margin:8px 0 0;max-height:180px;overflow-y:auto;"></ul>
          <div style="font-size:11.5px;color:var(--fnos-txt-muted,rgba(255,255,255,0.52));margin-top:9px;line-height:1.5;">
            手动扫描本地所有音频的内嵌封面分辨率（检测缺失 / 低清 / 非方形缩略图）与歌词质量（检测平台广告水印 / 缺时间轴），优先查找 <b>Apple iTunes 高清封面</b> 与 <b>LRCLIB 同步歌词</b>。
          </div>
        </div>

        <div id="au-upgrade-list">
          ${!up ? `
            <div class="fnos-m-card" style="text-align:center;padding:30px 18px;color:var(--fnos-txt-2,rgba(255,255,255,0.62));font-size:13px;">
              点击上方「<b>扫描海报与歌词更新</b>」，即可全面体检现有曲库的低清封面、非方形缩略图与带广告歌词。
            </div>
          ` : (upItems.length ? `
            <div style="font-size:15px;font-weight:700;margin-bottom:10px;">检测到可升级曲目（${upItems.length} 首）</div>
            <div style="display:flex;flex-direction:column;gap:8px;">
              ${upItems.map((t) => `
                <div class="fnos-m-track">
                  ${renderCoverBox({
                    src: localCoverUrl(t.cover_guid, "track", 160),
                    cls: "fnos-m-cover",
                  })}
                  <div style="flex:1;min-width:0;overflow-wrap:anywhere;">
                    <div style="font-size:13px;font-weight:600;">${esc(t.title)} — ${esc(t.artist)}</div>
                    <div style="margin-top:4px;display:flex;flex-wrap:wrap;gap:4px;">
                      ${t.need_cover ? `<span class="fnos-m-tag warn fnos-cover-status">${esc(t.cover_label)}</span>` : `<span class="fnos-m-tag flac">${esc(t.cover_label)}</span>`}
                      ${t.need_lyric ? `<span class="fnos-m-tag info fnos-lyric-status" title="${esc(t.ad_sample || "")}">${esc(t.lyric_label)}</span>` : ""}
                    </div>
                    ${t.ad_sample ? `<div class="fnos-lyric-sample" style="font-size:11px;color:var(--fnos-red-txt,#fca5a5);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">检测到杂质行：${esc(t.ad_sample)}</div>` : ""}
                  </div>
                  <div style="display:flex;gap:6px;flex-wrap:wrap;flex-shrink:0;">
                    ${t.need_cover ? `<button type="button" class="fnos-m-btn green au-enrich" data-guid="${esc(t.guid)}" data-c="true" data-l="${t.need_lyric}" data-fc="true" data-fl="${t.need_lyric}">${SVG_SPARK}<span>${t.need_lyric ? "升级封面+歌词" : "升级高清封面"}</span></button>` : `<button type="button" class="fnos-m-btn green au-enrich" data-guid="${esc(t.guid)}" data-c="false" data-l="true" data-fc="false" data-fl="true">${SVG_SPARK}<span>清洗/换纯净歌词</span></button>`}
                  </div>
                </div>
              `).join("")}
            </div>
          ` : `<div class="fnos-m-card" style="color:var(--fnos-green-txt,#34d399);font-size:13px;">全部 ${up.total_scanned} 首曲目均已是高清方形封面与纯净同步歌词！</div>`)}
        </div>
      </div>
    `;

    root.querySelector("#au-scan-upgrades")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      const listEl = root.querySelector("#au-upgrade-list");
      if (listEl) listEl.innerHTML = renderDetailSkeletonHtml(false);
      try {
        upgradeScanCache = await api("/music/api/ext/library/scan-upgrades");
        renderAuditTab(root);
        toast(`扫描完成：发现 ${upgradeScanCache.cover_upgradable_count} 首可升级高清封面，${upgradeScanCache.lyric_upgradable_count} 首可优化歌词`);
      } catch (err) {
        btn.disabled = false;
        toast("扫描失败: " + err.message, true);
      }
    });

    root.querySelector("#au-scan-now")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const result = await api("/music/api/ext/library/scan", { method: "POST", body: "{}" });
        if (!result.ok) throw new Error("至少一个曲库未接受扫描请求");
        toast("飞牛音乐与 OwnTone 已接受扫描请求");
      } catch (error) {
        toast(`扫描请求失败：${error.message}`, true);
      } finally {
        button.disabled = false;
      }
    });

    const toItem = (button) => ({
      guid: button.dataset.guid,
      cover: button.dataset.c === "true",
      lyric: button.dataset.l === "true",
    });
    const buttons = Array.from(root.querySelectorAll(".au-enrich"));
    for (const button of buttons) {
      button.addEventListener("click", () => startUpgradeJob([toItem(button)]));
    }
    root.querySelector("#au-enrich-all")?.addEventListener("click", () => startUpgradeJob(buttons.map(toItem)));
    paintUpgradeProgress(root);
    syncUpgradeJob().catch(() => {});
  }

  function boot() {
    ensureMounted();
    const obs = new MutationObserver(() => scheduleMount());
    obs.observe(document.body, { childList: true, subtree: true });
    loadQualityMap();
    refreshAirPlayState({ init: true });
    void listenForChanges();
    async function health() {
      let warnings;
      try {
        const res = await fetch("/music/api/ext/health", {signal: AbortSignal.timeout(6000)});
        if (res.status === 401) warnings = [];
        else if (res.ok) warnings = (await res.json()).warnings || [];
        else throw Error();
      } catch { warnings = ["暂时无法连接音乐服务，请检查 NAS 和网络"]; }
      let banner = document.getElementById("fnos-health");
      if (!warnings.length) { banner?.remove(); return; }
      if (!banner) {
        banner = document.createElement("div");
        banner.id = "fnos-health";
        banner.setAttribute("role","alert");
        banner.style.cssText = "position:fixed;top:8px;left:50%;transform:translateX(-50%);z-index:2147483647;padding:8px 15px;background:#702715;color:white;border-radius:9px;font-size:13px;pointer-events:none";
        document.body.append(banner);
      }
      const message = warnings.join(" · ") + "。数据可能不完整";
      if (banner.textContent !== message) banner.textContent = message;
    }
    void health();
    setInterval(() => { if (!document.hidden || relayEnabled) void health(); }, 45000);
    window.addEventListener("online", health);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) void health(); });
    syncUpgradeJob().catch(() => {});
    // Pre-warm online channels & directories in background so clicking 「发现」 opens in 0ms
    setTimeout(() => {
      api("/music/api/ext/channels/home").then((d) => { if (d) { channelsHomeCache = d; channelsHomeFetchedAt = Date.now(); } }).catch(() => {});
      loadDirs();
    }, 600);
    let exitPauseSentAt = 0;
    const stopAirPlayOnExit = () => {
      if (!relayEnabled && airplayState.player?.state !== "play" && relayInFlightCount === 0) return;
      if (Date.now() - exitPauseSentAt < 400) return;
      exitPauseSentAt = Date.now();
      desiredPausedAt = Date.now();
      relayRequest++;
      const body = JSON.stringify({ cmd: "pause" });
      try {
        if (navigator.sendBeacon) {
          const ok = navigator.sendBeacon("/music/api/ext/airplay/cmd", new Blob([body], { type: "application/json" }));
          if (ok) return;
        }
      } catch {}
      try {
        origFetch("/music/api/ext/airplay/cmd", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body,
          keepalive: true,
        }).catch(() => {});
      } catch {}
    };
    const syncNativeWindowTheme = () => {
      try {
        const mode = document.body?.getAttribute("theme-mode") || document.documentElement.getAttribute("data-theme") || "dark";
        window.webkit?.messageHandlers?.fnosTheme?.postMessage?.(mode);
      } catch {}
    };
    syncNativeWindowTheme();
    try {
      const themeObs = new MutationObserver(syncNativeWindowTheme);
      if (document.body) themeObs.observe(document.body, { attributes: true, attributeFilter: ["theme-mode"] });
    } catch {}
    window.__fnosPrepareAppQuit = () => {
      const airplayWasActive = Boolean(relayEnabled || airplayState.player?.state === "play" || relayInFlightCount > 0);
      try {
        desiredPausedAt = Date.now();
        relayRequest++;
        const st = getTrimPlayerStore()?.getState?.();
        if (typeof st?.setIsPlaying === "function") st.setIsPlaying(false);
      } catch {}
      try {
        document.querySelectorAll("audio, video").forEach((m) => {
          try { origPause.call(m); } catch { try { m.pause(); } catch {} }
        });
        if (currentAudioEl && !currentAudioEl.paused) {
          try { origPause.call(currentAudioEl); } catch {}
        }
      } catch {}
      stopAirPlayOnExit();
      return airplayWasActive;
    };
    window.addEventListener("pagehide", stopAirPlayOnExit);
    window.addEventListener("beforeunload", stopAirPlayOnExit);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && (airplayOpen || relayEnabled)) {
        refreshAirPlayState().then(() => {
          if (!desiredPausedAt && getTrimPlayerStore()?.getState()?.isPlaying && relayEnabled && airplayState.player?.state === "play" && currentAudioEl && currentAudioEl.paused && !currentAudioEl.ended) {
            const targetPos = Number(airplayState.player?.item_progress_ms || 0);
            if (targetPos > 0) resumeLocalFromHandoff(currentAudioEl, targetPos);
            origPlay.call(currentAudioEl).catch(() => {});
          }
        });
      }
    });
    let airplayPollInFlight = false;
    let lastSync = 0;
    let upgradePollInFlight = false;
    setInterval(() => {
      ensureTrimStoreSubscription();
      const stPlaying = Boolean(getTrimPlayerStore()?.getState()?.isPlaying);
      const needAirPlayPoll = (
        (!document.hidden && airplayOpen) ||
        airplayState.player?.state === "play" ||
        (relayEnabled && (stPlaying || isBrowserProgressing() || (desiredPausedAt > 0 && Date.now() - desiredPausedAt < 10000)))
      );
      const nearEnd = Number(airplayState.player?.item_length_ms || 0) - Number(airplayState.player?.item_progress_ms || 0) < 9000;
      if (!airplayPollInFlight && needAirPlayPoll && (!eventsReady || nearEnd || desiredPausedAt || Date.now() - lastSync >= 6000)) {
        lastSync = Date.now();
        airplayPollInFlight = true;
        Promise.resolve(refreshAirPlayState()).finally(() => { airplayPollInFlight = false; });
      }
      // Local playback truth watchdog (runs even when main window is hidden in mini-player mode)
      if (!relayEnabled) {
        const stLive = getTrimPlayerStore()?.getState?.();
        const el = currentAudioEl;
        const sg = String(stLive?.currentTrack?.id || "").trim();
        if (!stLive?.isPlaying || !el || !sg) {
          localPausedDriftCount = 0;
          localStallCheck = { guid: sg, time: el?.currentTime ?? -1, count: 0, recovered: false, notified: false };
        } else {
          if (el.muted && !stLive.isMuted) {
            console.warn("[fnos-sync] Local <audio> unexpectedly muted; unmuting", sg);
            el.muted = false;
            restoreLocalVolume();
          }
          const nowMs = Date.now();
          const inTransition = isTrackSwitchPause(el) || Boolean(stLive.isPlaybackBuffering) || nowMs - lastPlayInvokeAt < 2500 || nowMs - currentTrackChangedAt < 3000;
          if (el.paused && !el.ended && !inTransition) {
            localPausedDriftCount += 1;
            if (localPausedDriftCount >= 2 && typeof stLive.setIsPlaying === "function") {
              console.warn("[fnos-sync] Local <audio> stayed paused while store isPlaying=true; syncing false", sg);
              localPausedDriftCount = 0;
              stLive.setIsPlaying(false);
            }
          } else {
            localPausedDriftCount = 0;
          }
          if (!el.paused && !el.ended && !inTransition && el.readyState >= 2) {
            if (localStallCheck.guid !== sg || Math.abs(el.currentTime - localStallCheck.time) >= 0.05) {
              localStallCheck = { guid: sg, time: el.currentTime, count: 0, recovered: false, notified: false };
            } else {
              localStallCheck.count += 1;
              if (localStallCheck.count === 4 && !localStallCheck.recovered) {
                localStallCheck.recovered = true;
                const resumeAt = el.currentTime;
                console.warn("[fnos-sync] Local <audio> stalled; attempting soft recovery", sg, resumeAt);
                try {
                  origPause.call(el);
                  if (Number.isFinite(resumeAt) && resumeAt > 0) el.currentTime = resumeAt;
                  origPlay.call(el).catch(() => {});
                } catch {}
              } else if (localStallCheck.count >= 8 && !localStallCheck.notified) {
                localStallCheck.notified = true;
                console.warn("[fnos-sync] Local <audio> stayed stalled after recovery; flipping store isPlaying -> false", sg);
                if (typeof stLive.setIsPlaying === "function") stLive.setIsPlaying(false);
                toast("播放已卡住，已暂停，点击播放可重试", true);
              }
            }
          } else {
            localStallCheck = { guid: sg, time: el.currentTime, count: 0, recovered: false, notified: false };
          }
        }
      } else {
        localPausedDriftCount = 0;
      }
      if (!document.hidden && !upgradePollInFlight && (isUpgradeActive() || (pageOpen && pageTab === "audit"))) {
        upgradePollInFlight = true;
        syncUpgradeJob().catch(() => {}).finally(() => { upgradePollInFlight = false; });
      }
    }, 1500);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
