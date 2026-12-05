/* ==========================================================================
   SOFC — Modern Win11 WebView2 Frontend Controller
   Zero build step · Native ES2022 · Strict XSS-safe rendering
   ========================================================================== */
"use strict";

(() => {
  // -------------------------------------------------------------------------
  // Constants & Update Method Metadata
  // -------------------------------------------------------------------------

  const CONFIRM_ONLY_OWNERS = new Set(["nvm", "fnm", "volta", "pyenv", "conda"]);
  const ARCHIVE_EXTS = new Set([".zip", ".7z", ".cab"]);

  const OWNER_LABELS = {
    nvm: "NVM 托管",
    fnm: "fnm 托管",
    volta: "Volta 托管",
    uv: "uv 托管",
    bun: "Bun 自管",
    deno: "Deno 自管",
    rustup: "rustup 托管",
    npm: "npm 全局",
    pnpm: "pnpm 全局",
    pip: "pip 工具",
    scoop: "Scoop",
    choco: "Chocolatey",
    msstore: "MSIX 商店",
    self: "自维护",
    portable: "便携监控",
    vswhere: "VS Installer",
    dotnet: ".NET SDK",
    java: "JDK 环境",
    cuda: "CUDA 工具包",
    wsl: "WSL",
    git: "Git 随附",
  };

  const CATEGORY_LABELS = {
    all: "全部",
    desktop: "桌面应用",
    dev_env: "开发环境",
    cli_tool: "CLI 工具",
    system: "系统组件",
  };

  const GLOBAL_METHOD_OPTIONS = [
    "auto",
    "silent",
    "interactive",
    "download",
    "github_asset",
    "open_release",
  ];

  const DEFAULT_METHOD_META = {
    auto: {
      label: "智能推荐",
      shortLabel: "智能推荐",
      description: "按各软件最安全、高效的方式自动选择",
      tone: "silent",
    },
    silent: {
      label: "静默升级",
      shortLabel: "静默升级",
      description: "后台静默完成升级，无需手动点击向导",
      tone: "silent",
    },
    interactive: {
      label: "向导升级",
      shortLabel: "向导升级",
      description: "弹出官方安装向导，可自选路径与选项",
      tone: "interactive",
    },
    download: {
      label: "仅下载安装包",
      shortLabel: "下载安装包",
      description: "下载并校验安装包到本地，由您手动安装",
      tone: "download",
    },
    github_asset: {
      label: "GitHub 直装",
      shortLabel: "GitHub 直装",
      description: "自动匹配 GitHub Releases 的 Windows 安装包并安装",
      tone: "github_asset",
    },
    owner_command: {
      label: "原生命令",
      shortLabel: "原生命令",
      description: "使用包管理器或版本管理器自带命令更新",
      tone: "owner_command",
    },
    open_release: {
      label: "打开发布页",
      shortLabel: "打开发布页",
      description: "在默认浏览器中打开官方发布页面",
      tone: "open_release",
    },
    open_store: {
      label: "微软商店",
      shortLabel: "微软商店",
      description: "前往 Microsoft Store 检查并更新应用",
      tone: "open_store",
    },
    self_managed: {
      label: "应用内更新",
      shortLabel: "应用内",
      description: "由软件自带更新机制在应用内自动更新",
      tone: "self_managed",
    },
    read_only: {
      label: "仅提醒",
      shortLabel: "仅提醒",
      description: "只读环境或安全隔离，仅展示状态不自动覆盖",
      tone: "read_only",
    },
  };

  // Lucide-style 1.75px stroke inline SVGs
  const ICONS = {
    sparkles:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"/></svg>',
    zap: '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8Z"/></svg>',
    sliders:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/><path d="M9 14h6"/></svg>',
    download:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 20h14"/></svg>',
    package:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M12 2 3 7v10l9 5 9-5V7l-9-5Z"/><path d="m3 7 9 5 9-5"/><path d="M12 22V12"/></svg>',
    terminal:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" x2="20" y1="19" y2="19"/></svg>',
    external:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>',
    store:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4Z"/><path d="M3 6h18"/><path d="M16 10a4 4 0 0 1-8 0"/></svg>',
    refresh:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
    shieldAlert:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>',
    shieldCheck:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><path d="m9 12 2 2 4-4"/></svg>',
    info: '<svg class="icon icon-xs" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg>',
    alertTriangle:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>',
    check:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
    minus:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M5 12h14"/></svg>',
    chevronDown:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>',
    chevronUp:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="m18 15-6-6-6 6"/></svg>',
    more: '<svg class="icon icon-sm" viewBox="0 0 24 24"><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/></svg>',
    copy: '<svg class="icon icon-xs" viewBox="0 0 24 24"><rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>',
    link: '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>',
    eyeOff:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" x2="22" y1="2" y2="22"/></svg>',
    rotateCcw:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>',
    plus: '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    folder:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg>',
    spinner:
      '<svg class="icon icon-xs icon-spin" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>',
    xCircle:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m15 9-6 6M9 9l6 6"/></svg>',
    checkCircle:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m9 12 2 2 4-4"/></svg>',
    skipForward:
      '<svg class="icon icon-xs" viewBox="0 0 24 24"><polygon points="5 4 15 12 5 20 5 4"/><line x1="19" x2="19" y1="5" y2="19"/></svg>',
  };

  function getMethodIcon(method, isBlocked = false) {
    if (isBlocked) return ICONS.shieldAlert;
    switch (method) {
      case "auto":
        return ICONS.sparkles;
      case "silent":
        return ICONS.zap;
      case "interactive":
        return ICONS.sliders;
      case "download":
        return ICONS.download;
      case "github_asset":
        return ICONS.package;
      case "owner_command":
        return ICONS.terminal;
      case "open_release":
        return ICONS.external;
      case "open_store":
        return ICONS.store;
      case "self_managed":
        return ICONS.refresh;
      case "read_only":
      default:
        return ICONS.info;
    }
  }

  // -------------------------------------------------------------------------
  // Application State
  // -------------------------------------------------------------------------

  const state = {
    bridgeReady: false,
    items: [],
    itemMap: new Map(),
    checkedKeys: new Set(),
    selectedKey: null,
    activeTab: "updatable", // updatable | all | review | ignored
    categoryFilter: "all",
    searchQuery: "",
    sortField: null, // null | 'name' | 'status' | 'source'
    sortDir: "asc",
    scannedAt: null,
    warnings: [],
    watchError: "",
    warningDismissed: false,
    systemDark: false,
    effectiveDark: false,
    settings: {
      theme: "auto",
      show_noise: false,
      auto_refresh_on_start: true,
      default_update_method: "auto",
      package_update_methods: {},
      pane_ratio: 0.66,
    },
    methodMeta: { ...DEFAULT_METHOD_META },

    // Live tasks
    isScanning: false,
    isExecuting: false,
    isInstalling: false,
    progress: { visible: false, indeterminate: false, fraction: 0, text: "" },

    // Inspector async caches + stale-response guard
    notesCache: new Map(),
    assetCache: new Map(),
    inspectorTimer: null,
    inspectorReqSeq: 0,
    inspectorNotesLoading: false,
    inspectorAssetLoading: false,

    // Log drawer
    logOpen: false,
    logs: [],
    unreadLogs: 0,
    logState: "idle", // idle | running | success | error

    // Active popover & modals
    activePopoverAnchor: null,
    activePopoverType: null,
    bindTargetKey: null,
    downloadSession: null, // { results: [...], rows: Map<path, rowState>, installing: bool }
  };

  // DOM Cache
  const dom = {};

  // -------------------------------------------------------------------------
  // Security & Formatting Helpers
  // -------------------------------------------------------------------------

  const ESC_MAP = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  };

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value).replace(/[&<>"']/g, (ch) => ESC_MAP[ch]);
  }

  function isSafeHttpUrl(url) {
    if (typeof url !== "string") return false;
    const trimmed = url.trim();
    if (!trimmed || /[\s\x00-\x1f]/.test(trimmed)) return false;
    try {
      const parsed = new URL(trimmed);
      return (
        (parsed.protocol === "http:" || parsed.protocol === "https:") &&
        Boolean(parsed.hostname) &&
        !parsed.hostname.startsWith(".")
      );
    } catch {
      return false;
    }
  }

  function normalizeGitHubRepoInput(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    // Try extracting from URL
    const urlMatch = text.match(
      /(?:https?:\/\/)?(?:www\.)?github\.com\/([A-Za-z0-9][A-Za-z0-9._-]{0,38})\/([A-Za-z0-9._-]{1,100})/i
    );
    let candidate = "";
    if (urlMatch) {
      candidate = `${urlMatch[1]}/${urlMatch[2]}`;
    } else {
      candidate = text.replace(/^\/+|\/+$/g, "");
    }
    if (candidate.toLowerCase().endsWith(".git") && candidate.length > 4) {
      candidate = candidate.slice(0, -4);
    }
    if (
      !/^[A-Za-z0-9][A-Za-z0-9._-]{0,38}\/[A-Za-z0-9._-]{1,100}$/.test(candidate) ||
      candidate.includes("..")
    ) {
      return "";
    }
    if (candidate.toLowerCase() === "microsoft/winget-pkgs") {
      return "";
    }
    return candidate;
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatRelativeTime(ts) {
    if (!ts || ts <= 0) return "";
    const diff = Math.max(0, Date.now() / 1000 - Number(ts));
    if (diff < 60) return "刚刚检测";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前检测`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前检测`;
    return `${Math.floor(diff / 86400)} 天前检测`;
  }

  function formatLogTime(date = new Date()) {
    const pad = (v) => String(v).padStart(2, "0");
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function getBasename(filePath) {
    const s = String(filePath || "");
    const parts = s.split(/[\\/]/);
    return parts[parts.length - 1] || s;
  }

  function getFileExt(filePath) {
    const base = getBasename(filePath).toLowerCase();
    const dot = base.lastIndexOf(".");
    return dot >= 0 ? base.slice(dot) : "";
  }

  // -------------------------------------------------------------------------
  // Domain & Method Resolution Helpers
  // -------------------------------------------------------------------------

  function getMethodInfo(method) {
    const base = DEFAULT_METHOD_META[method] || DEFAULT_METHOD_META.read_only;
    const remote = state.methodMeta && state.methodMeta[method];
    return {
      label: (remote && remote.label) || base.label,
      shortLabel: base.shortLabel || (remote && remote.label) || base.label,
      description: (remote && remote.description) || base.description,
      tone: (remote && remote.tone) || base.tone || method,
    };
  }

  function isConfirmOnlyOwner(item) {
    if (!item) return false;
    const owner = String(item.owner || "").trim().toLowerCase();
    if (CONFIRM_ONLY_OWNERS.has(owner)) return true;
    const cmd = Array.isArray(item.upgrade_command) ? item.upgrade_command : [];
    if (cmd.length > 0) {
      const exe = getBasename(cmd[0]).replace(/\.exe$/i, "").toLowerCase();
      if (CONFIRM_ONLY_OWNERS.has(exe)) return true;
    }
    if (
      item.action_kind === "owner_command" &&
      Array.isArray(item.supported_methods) &&
      item.supported_methods.length > 0 &&
      !item.supported_methods.includes("silent")
    ) {
      return true;
    }
    return false;
  }

  function isMismatchBlocked(item) {
    if (!item) return false;
    if (item.status === "mismatch_blocked") return true;
    return Boolean(
      item.metadata &&
        String(item.metadata._orig_status || "").trim().toLowerCase() === "mismatch_blocked"
    );
  }

  function getEffectiveMethod(item) {
    if (!item) return "read_only";
    if (isMismatchBlocked(item)) return "read_only";
    if (item.preferred_method) return item.preferred_method;
    if (Array.isArray(item.supported_methods) && item.supported_methods.length > 0) {
      return item.supported_methods[0];
    }
    switch (item.action_kind) {
      case "winget_upgrade":
        return "silent";
      case "owner_command":
        return "owner_command";
      case "open_release":
        return "open_release";
      case "open_store":
        return "open_store";
      case "self_managed":
        return "self_managed";
      default:
        return "read_only";
    }
  }

  function isItemSelectable(item) {
    if (!item) return false;
    if (isMismatchBlocked(item)) return false;
    if (typeof item.selectable === "boolean") return item.selectable;
    return (
      item.status === "updatable" &&
      !item.is_pinned &&
      ["winget_upgrade", "owner_command", "open_release", "open_store"].includes(
        item.action_kind
      )
    );
  }

  function isItemAutoSelectable(item) {
    if (!item) return false;
    if (item.status !== "updatable" || item.is_major_upgrade || item.is_pinned) {
      return false;
    }
    if (isConfirmOnlyOwner(item)) return false;
    if (typeof item.auto_selectable === "boolean") return item.auto_selectable;
    return ["winget_upgrade", "owner_command"].includes(item.action_kind);
  }

  function formatSourceMeta(item) {
    if (!item) return "";
    if (item.display_facts) {
      const facts = item.display_facts;
      return ["类型：" + facts.type, "发布者：" + facts.publisher, "更新来源：" + facts.update_source].join(" · ");
    }
    const parts = [];
    const ownerLow = String(item.owner || "").trim().toLowerCase();
    const provLow = String(item.provider || "").trim().toLowerCase();
    const srcLow = String(item.source || "").trim().toLowerCase();

    let primary = "";
    if (item.via_github) {
      primary = "GitHub 新版";
    } else if (OWNER_LABELS[ownerLow]) {
      primary = OWNER_LABELS[ownerLow];
    } else if (OWNER_LABELS[provLow]) {
      primary = OWNER_LABELS[provLow];
    } else if (srcLow === "msstore") {
      primary = "MSIX 商店";
    } else if (srcLow === "winget") {
      primary = "winget";
    } else if (item.source) {
      primary = item.source;
    } else if (String(item.id || "").startsWith("MSIX\\")) {
      primary = "MSIX 应用";
    } else if (String(item.id || "").startsWith("ARP\\")) {
      primary = "本地安装";
    } else if (item.action_kind === "self_managed") {
      primary = "自维护";
    } else {
      primary = item.provider || "本地";
    }
    parts.push(primary);

    if (item.github_repo && !isMismatchBlocked(item)) {
      parts.push(item.github_repo);
    } else if (item.publisher && item.publisher.toLowerCase() !== primary.toLowerCase()) {
      parts.push(item.publisher);
    }

    return parts.join(" · ");
  }

  function getRowActionSpec(item) {
    if (!item) return { label: "—", kind: "none", actionable: false };
    if (item.status === "mismatch_blocked") {
      return { label: "查看", kind: "inspect", actionable: false };
    }
    if (item.status === "ignored") {
      return { label: "恢复", kind: "unignore", actionable: false };
    }
    if (item.status === "needs_review") {
      if (isSafeHttpUrl(item.release_url)) {
        return { label: "发布页", kind: "open_release", actionable: false };
      }
      return { label: "查看", kind: "inspect", actionable: false };
    }
    if (item.status === "updatable") {
      if (item.is_pinned) {
        return { label: "已锁定", kind: "inspect", actionable: false };
      }
      const method = getEffectiveMethod(item);
      switch (method) {
        case "silent":
          return { label: "更新", kind: "execute", actionable: true };
        case "interactive":
          return { label: "向导", kind: "execute", actionable: true };
        case "github_asset":
          return { label: "直装", kind: "execute", actionable: true };
        case "download":
          return { label: "下载", kind: "execute", actionable: true };
        case "owner_command":
          if (isConfirmOnlyOwner(item)) {
            return { label: "复制", kind: "copy_cmd", actionable: false };
          }
          return { label: "执行", kind: "execute", actionable: true };
        case "open_release":
          return { label: "发布页", kind: "open_release", actionable: true };
        case "open_store":
          return { label: "商店", kind: "open_store", actionable: true };
        case "self_managed":
          return { label: "应用内", kind: "inspect", actionable: false };
        default:
          return { label: "查看", kind: "inspect", actionable: false };
      }
    }
    if (isSafeHttpUrl(item.release_url)) {
      return { label: "发布页", kind: "open_release", actionable: false };
    }
    return { label: "—", kind: "none", actionable: false };
  }

  function getInspectorPrimaryLabel(item) {
    const method = getEffectiveMethod(item);
    switch (method) {
      case "silent":
        return "静默升级";
      case "interactive":
        return "向导升级";
      case "github_asset":
        return "GitHub 直装";
      case "download":
        return "下载安装包";
      case "owner_command":
        return isConfirmOnlyOwner(item) ? "复制终端命令" : "执行原生命令";
      case "open_release":
        return "打开发布页";
      case "open_store":
        return "打开微软商店";
      case "self_managed":
        return "应用内更新";
      default:
        return "查看详情";
    }
  }

  // -------------------------------------------------------------------------
  // Pure JS XSS-Safe Markdown Cleaner & Renderer
  // -------------------------------------------------------------------------

  const HTML_ENTITY_MAP = {
    amp: "&",
    lt: "<",
    gt: ">",
    quot: '"',
    apos: "'",
    nbsp: " ",
    mdash: "—",
    ndash: "–",
    bull: "•",
    hellip: "…",
    copy: "©",
  };

  function decodeHtmlEntities(str) {
    return str.replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, (full, body) => {
      if (body[0] === "#") {
        const isHex = body[1] === "x" || body[1] === "X";
        const code = parseInt(isHex ? body.slice(2) : body.slice(1), isHex ? 16 : 10);
        if (Number.isFinite(code) && code >= 32 && code <= 0x10ffff) {
          try {
            return String.fromCodePoint(code);
          } catch {
            return "";
          }
        }
        return "";
      }
      return HTML_ENTITY_MAP[body.toLowerCase()] ?? full;
    });
  }

  function trimUrlTrailing(rawUrl) {
    let url = rawUrl;
    let trailing = "";
    while (url.length > 0) {
      const last = url[url.length - 1];
      if (".,;:!?'\"`".includes(last)) {
        trailing = last + trailing;
        url = url.slice(0, -1);
        continue;
      }
      if (last === ")" && (url.match(/\)/g) || []).length > (url.match(/\(/g) || []).length) {
        trailing = last + trailing;
        url = url.slice(0, -1);
        continue;
      }
      if (last === "]" && (url.match(/\]/g) || []).length > (url.match(/\[/g) || []).length) {
        trailing = last + trailing;
        url = url.slice(0, -1);
        continue;
      }
      break;
    }
    return [url, trailing];
  }

  function renderInlineMarkdown(text, githubRepo) {
    if (!text) return "";
    const repo = normalizeGitHubRepoInput(githubRepo);
    const tokenRe =
      /(`[^`\n]+`)|(\[([^\]\n]+)\]\(((?:[^()\s]+|\([^()\s]*\))+)(?:\s+"[^"]*")?\))|(\*\*([^*\n]+?)\*\*)|(\*([^*\n]+?)\*)|(https?:\/\/[^\s<>]+)|((?<![A-Za-z0-9_/&#])#(\d{1,7})\b)/g;

    let out = "";
    let lastIndex = 0;
    let match;

    while ((match = tokenRe.exec(text)) !== null) {
      if (match.index > lastIndex) {
        out += escapeHtml(text.slice(lastIndex, match.index));
      }

      if (match[1]) {
        // Inline code
        out += `<code class="md-inline-code">${escapeHtml(match[1].slice(1, -1))}</code>`;
      } else if (match[2]) {
        // Markdown link [label](href)
        let label = match[3].trim();
        if (label.length > 4 && label.startsWith("**") && label.endsWith("**")) {
          label = label.slice(2, -2);
        }
        const href = match[4].trim();
        if (isSafeHttpUrl(href)) {
          out += `<a class="md-link" href="#" data-external-url="${escapeHtml(href)}" title="${escapeHtml(href)}">${escapeHtml(label)}</a>`;
        } else {
          out += escapeHtml(label);
        }
      } else if (match[5]) {
        // Bold
        const inner = match[6];
        if (/[`[#]|https?:\/\//.test(inner)) {
          out += `<strong>${renderInlineMarkdown(inner, githubRepo)}</strong>`;
        } else {
          out += `<strong>${escapeHtml(inner)}</strong>`;
        }
      } else if (match[7]) {
        // Italic
        out += `<em>${escapeHtml(match[8])}</em>`;
      } else if (match[9]) {
        // Bare URL
        const [cleanUrl, trailing] = trimUrlTrailing(match[9]);
        if (isSafeHttpUrl(cleanUrl)) {
          out += `<a class="md-link" href="#" data-external-url="${escapeHtml(cleanUrl)}" title="${escapeHtml(cleanUrl)}">${escapeHtml(cleanUrl)}</a>`;
        } else {
          out += escapeHtml(cleanUrl);
        }
        if (trailing) out += escapeHtml(trailing);
      } else if (match[10]) {
        // #PR / Issue
        const num = match[11];
        if (repo) {
          const href = `https://github.com/${repo}/issues/${num}`;
          out += `<a class="md-link" href="#" data-external-url="${escapeHtml(href)}" title="${escapeHtml(href)}">#${escapeHtml(num)}</a>`;
        } else {
          out += `#${escapeHtml(num)}`;
        }
      }
      lastIndex = tokenRe.lastIndex;
    }

    if (lastIndex < text.length) {
      out += escapeHtml(text.slice(lastIndex));
    }
    return out;
  }

  function cleanNonCodeMarkdown(rawText) {
    let text = rawText;

    // Mask inline code spans first so backticked HTML like `<div>` is never stripped
    const masked = [];
    const maskCode = (span) => {
      const id = masked.length;
      masked.push(span);
      return `\u0000CODE${id}\u0000`;
    };
    text = text.replace(/`[^`\n]+`/g, maskCode);

    // Strip HTML comments, scripts, styles
    text = text.replace(/<!--[\s\S]*?-->/g, "");
    text = text.replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, "");

    // Strip Markdown badges & images
    text = text.replace(
      /\[\s*!\[[^\]]*\]\((?:[^()\s]+|\([^()\s]*\))*\)\s*\]\((?:[^()\s]+|\([^()\s]*\))*\)/g,
      ""
    );
    text = text.replace(/\[\s*!\[[^\]]*\]\[[^\]]*\]\s*\]\[[^\]]*\]/g, "");
    text = text.replace(/!\[[^\]]*\]\((?:[^()\s]+|\([^()\s]*\))*\)/g, "");
    text = text.replace(/!\[[^\]]*\]\[[^\]]*\]/g, "");

    // Convert safe HTML anchors to Markdown links
    text = text.replace(
      /<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>([\s\S]*?)<\/a>/gi,
      (_m, h1, h2, h3, body) => {
        const href = (h1 || h2 || h3 || "").trim();
        const label = body
          .replace(/<img\b[^>]*>/gi, "")
          .replace(/<[^>]+>/g, "")
          .replace(/\s+/g, " ")
          .trim();
        if (!label) return "";
        return isSafeHttpUrl(href) ? `[${label}](${href})` : label;
      }
    );

    // Strip <img> and normalize basic HTML tags
    text = text.replace(/<img\b[^>]*>/gi, "");
    text = text.replace(/<h([1-6])\b[^>]*>([\s\S]*?)<\/h\1>/gi, (_m, lvl, inner) => {
      const hashes = "#".repeat(Math.min(3, Number(lvl) || 2));
      const clean = inner.replace(/<[^>]+>/g, "").replace(/\s+/g, " ").trim();
      return clean ? `\n\n${hashes} ${clean}\n\n` : "\n";
    });
    text = text.replace(/<summary\b[^>]*>([\s\S]*?)<\/summary>/gi, (_m, inner) => {
      const clean = inner.replace(/<[^>]+>/g, "").replace(/\s+/g, " ").trim();
      return clean ? `\n\n**${clean}**\n\n` : "\n";
    });
    text = text.replace(/<code\b[^>]*>([^<\n]*?)<\/code>/gi, (_m, inner) =>
      maskCode(`\`${decodeHtmlEntities(inner)}\``)
    );
    text = text.replace(/<(?:strong|b)\b[^>]*>([^<\n]+?)<\/(?:strong|b)>/gi, "**$1**");
    text = text.replace(/<br\s*\/?>/gi, "\n");
    text = text.replace(/<hr\b[^>]*\/?>/gi, "\n\n---\n\n");
    text = text.replace(/<li\b[^>]*>\s*/gi, "\n- ");
    text = text.replace(/<\/t[dh]\s*>/gi, " | ");
    text = text.replace(
      /<\/?(?:p|div|section|article|header|footer|details|ul|ol|table|thead|tbody|tr|blockquote|summary|li|h[1-6])\b[^>]*>/gi,
      "\n"
    );

    text = text.replace(/<\/?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*?)?\/?>/g, "");
    text = decodeHtmlEntities(text);

    // Resolve reference-style link definitions
    const refDefs = new Map();
    const lines = text.split("\n").filter((line) => {
      const refM = line.match(/^[ \t]*\[([^\]]+)\]:[ \t]*(\S+)(?:[ \t]+"[^"]*")?[ \t]*$/);
      if (refM) {
        refDefs.set(refM[1].trim().toLowerCase(), refM[2].trim());
        return false;
      }
      return true;
    });
    text = lines.join("\n");

    if (refDefs.size > 0) {
      text = text.replace(/\[([^\]\n]+)\]\[([^\]\n]*)\]/g, (full, label, key) => {
        const lookup = (key || label).trim().toLowerCase();
        const url = refDefs.get(lookup);
        if (url && isSafeHttpUrl(url)) {
          return `[${label}](${url})`;
        }
        return label;
      });
    }

    // Restore masked inline code
    text = text.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => masked[Number(idx)] || "");
    return text;
  }

  function renderMarkdown(raw, githubRepo = "") {
    if (!raw || !String(raw).trim()) return "";

    // Convert <pre><code> blocks into fenced blocks first
    const normalized = String(raw)
      .replace(/\r\n?/g, "\n")
      .replace(
        /<pre\b[^>]*>\s*<code\b[^>]*>([\s\S]*?)<\/code>\s*<\/pre>/gi,
        (_m, body) => `\n\`\`\`\n${decodeHtmlEntities(body).trim()}\n\`\`\`\n`
      );

    // Split into text and fenced code segments
    const segments = [];
    const rawLines = normalized.split("\n");
    let textBuf = [];
    let inFence = false;
    let fenceChar = "";
    let fenceLen = 0;
    let fenceLang = "";
    let codeBuf = [];

    for (const line of rawLines) {
      if (!inFence) {
        const openM = line.match(/^[ \t]*(`{3,}|~{3,})\s*([A-Za-z0-9_+.#-]*)\s*$/);
        if (openM) {
          if (textBuf.length > 0) {
            segments.push({ kind: "text", content: textBuf.join("\n") });
            textBuf = [];
          }
          inFence = true;
          fenceChar = openM[1][0];
          fenceLen = openM[1].length;
          fenceLang = openM[2] || "";
          codeBuf = [];
        } else {
          textBuf.push(line);
        }
      } else {
        const closeRe = new RegExp(`^[ \\t]*${fenceChar}{${fenceLen},}[ \\t]*$`);
        if (closeRe.test(line)) {
          segments.push({ kind: "code", lang: fenceLang, content: codeBuf.join("\n") });
          inFence = false;
          codeBuf = [];
        } else {
          codeBuf.push(line);
        }
      }
    }
    if (inFence) {
      segments.push({ kind: "code", lang: fenceLang, content: codeBuf.join("\n") });
    } else if (textBuf.length > 0) {
      segments.push({ kind: "text", content: textBuf.join("\n") });
    }

    const htmlParts = [];

    for (const seg of segments) {
      if (seg.kind === "code") {
        const codeStr = seg.content.replace(/^\n+|\n+$/g, "");
        if (!codeStr) continue;
        const langLabel = seg.lang ? escapeHtml(seg.lang) : "code";
        htmlParts.push(
          `<div class="md-code-wrap">` +
            `<div class="md-code-head">` +
              `<span>${langLabel}</span>` +
              `<button type="button" class="btn-ghost-xs md-copy-code" data-copy-text="${escapeHtml(codeStr)}">${ICONS.copy}<span>复制</span></button>` +
            `</div>` +
            `<pre><code>${escapeHtml(codeStr)}</code></pre>` +
          `</div>`
        );
        continue;
      }

      const cleaned = cleanNonCodeMarkdown(seg.content);
      const lines = cleaned.split("\n");
      let i = 0;

      while (i < lines.length) {
        const line = lines[i];
        const trimmed = line.trim();

        if (!trimmed) {
          i++;
          continue;
        }

        // Horizontal rule
        if (/^(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(trimmed)) {
          htmlParts.push("<hr />");
          i++;
          continue;
        }

        // Heading
        const headM = line.match(/^[ \t]*(#{1,6})\s+(.*?)\s*#*\s*$/);
        if (headM) {
          const level = Math.min(3, headM[1].length);
          htmlParts.push(`<h${level}>${renderInlineMarkdown(headM[2], githubRepo)}</h${level}>`);
          i++;
          continue;
        }

        // Blockquote
        if (/^[ \t]*>\s?/.test(line)) {
          const qLines = [];
          while (i < lines.length && /^[ \t]*>\s?/.test(lines[i])) {
            qLines.push(lines[i].replace(/^[ \t]*>\s?/, ""));
            i++;
          }
          const qText = qLines.join("\n").trim();
          if (qText) {
            htmlParts.push(
              `<blockquote>${qText
                .split("\n")
                .map((l) => renderInlineMarkdown(l, githubRepo))
                .join("<br />")}</blockquote>`
            );
          }
          continue;
        }

        // Unordered list
        if (/^[ \t]*[-*+]\s+/.test(line)) {
          const items = [];
          while (i < lines.length && /^[ \t]*[-*+]\s+/.test(lines[i])) {
            const body = lines[i].replace(/^[ \t]*[-*+]\s+/, "");
            const taskM = body.match(/^\[([ xX])\]\s+(.*)$/);
            if (taskM) {
              const checked = taskM[1].toLowerCase() === "x";
              items.push(
                `<li class="md-task"><span class="md-task-box">${checked ? "☑" : "☐"}</span>${renderInlineMarkdown(taskM[2], githubRepo)}</li>`
              );
            } else {
              items.push(`<li>${renderInlineMarkdown(body, githubRepo)}</li>`);
            }
            i++;
          }
          htmlParts.push(`<ul>${items.join("")}</ul>`);
          continue;
        }

        // Ordered list
        if (/^[ \t]*\d+[.)]\s+/.test(line)) {
          const items = [];
          while (i < lines.length && /^[ \t]*\d+[.)]\s+/.test(lines[i])) {
            const body = lines[i].replace(/^[ \t]*\d+[.)]\s+/, "");
            items.push(`<li>${renderInlineMarkdown(body, githubRepo)}</li>`);
            i++;
          }
          htmlParts.push(`<ol>${items.join("")}</ol>`);
          continue;
        }

        // Paragraph (group contiguous plain lines)
        const pLines = [];
        while (
          i < lines.length &&
          lines[i].trim() &&
          !/^[ \t]*(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+|(?:-\s*){3,}$|(?:\*\s*){3,}$|(?:_\s*){3,}$)/.test(
            lines[i]
          )
        ) {
          pLines.push(lines[i].trim());
          i++;
        }
        if (pLines.length > 0) {
          htmlParts.push(
            `<p>${pLines.map((l) => renderInlineMarkdown(l, githubRepo)).join("<br />")}</p>`
          );
        }
      }
    }

    return htmlParts.join("");
  }

  // -------------------------------------------------------------------------
  // Filtering, Counting & Sorting
  // -------------------------------------------------------------------------

  function computeStatusCounts() {
    let hiddenNoise = 0;
    let updatable = 0;
    let all = 0;
    let review = 0;
    let ignored = 0;
    const showNoise = Boolean(state.settings.show_noise);

    for (const it of state.items) {
      if (it.is_noise && !showNoise) {
        hiddenNoise++;
        continue;
      }
      all++;
      if (it.status === "updatable") {
        updatable++;
      } else if (it.status === "needs_review" || it.status === "mismatch_blocked") {
        review++;
      } else if (it.status === "ignored") {
        ignored++;
      }
    }
    return { updatable, all, review, ignored, hiddenNoise };
  }

  function computeAvailableCategories() {
    const showNoise = Boolean(state.settings.show_noise);
    const present = new Set();
    for (const it of state.items) {
      if (it.is_noise && !showNoise) continue;
      const cat = it.category || "desktop";
      if (cat === "system" && !showNoise) continue;
      present.add(cat);
    }
    return ["desktop", "dev_env", "cli_tool", "system"].filter((c) => present.has(c));
  }

  const STATUS_RANK = {
    mismatch_blocked: 0,
    updatable: 1,
    needs_review: 2,
    up_to_date: 3,
    untracked: 4,
    ignored: 5,
  };

  function getVisibleItems() {
    const showNoise = Boolean(state.settings.show_noise);
    const needle = state.searchQuery.trim().toLowerCase();
    const out = [];

    for (const it of state.items) {
      if (it.is_noise && !showNoise) continue;

      if (state.activeTab === "updatable" && it.status !== "updatable") continue;
      if (
        state.activeTab === "review" &&
        it.status !== "needs_review" &&
        it.status !== "mismatch_blocked"
      ) {
        continue;
      }
      if (state.activeTab === "ignored" && it.status !== "ignored") continue;

      if (state.categoryFilter !== "all" && (it.category || "desktop") !== state.categoryFilter) {
        continue;
      }

      if (needle) {
        const hay = [
          it.name,
          it.id,
          it.source,
          it.owner,
          it.provider,
          it.publisher,
          it.github_repo,
          it.status_detail,
          getMethodInfo(getEffectiveMethod(it)).label,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!hay.includes(needle)) continue;
      }

      out.push(it);
    }

    const dir = state.sortDir === "desc" ? -1 : 1;
    out.sort((a, b) => {
      if (state.sortField === "name") {
        return dir * String(a.name || a.id).localeCompare(String(b.name || b.id), "zh-CN");
      }
      if (state.sortField === "status") {
        const ra = STATUS_RANK[a.status] ?? 9;
        const rb = STATUS_RANK[b.status] ?? 9;
        if (ra !== rb) return dir * (ra - rb);
        return String(a.name || a.id).localeCompare(String(b.name || b.id), "zh-CN");
      }
      if (state.sortField === "source") {
        const ma = getMethodInfo(getEffectiveMethod(a)).shortLabel + " " + formatSourceMeta(a);
        const mb = getMethodInfo(getEffectiveMethod(b)).shortLabel + " " + formatSourceMeta(b);
        const cmp = ma.localeCompare(mb, "zh-CN");
        if (cmp !== 0) return dir * cmp;
        return String(a.name || a.id).localeCompare(String(b.name || b.id), "zh-CN");
      }
      // Default ergonomic ordering: critical alerts/security/updatable first, then alphabetical
      const ra = STATUS_RANK[a.status] ?? 9;
      const rb = STATUS_RANK[b.status] ?? 9;
      if (ra !== rb) return ra - rb;
      if (a.status === "updatable" && b.status === "updatable") {
        if (Boolean(a.is_security_update) !== Boolean(b.is_security_update)) {
          return a.is_security_update ? -1 : 1;
        }
        if (Boolean(a.is_major_upgrade) !== Boolean(b.is_major_upgrade)) {
          return a.is_major_upgrade ? 1 : -1;
        }
      }
      return String(a.name || a.id).localeCompare(String(b.name || b.id), "zh-CN");
    });

    return out;
  }

  function syncItems(newItems) {
    const list = Array.isArray(newItems) ? newItems : [];
    state.items = list;
    state.itemMap = new Map();
    for (const it of list) {
      if (it && it.key) {
        state.itemMap.set(it.key, it);
      }
    }
    // Prune checked keys to existing selectable items
    for (const k of Array.from(state.checkedKeys)) {
      const it = state.itemMap.get(k);
      if (!it || !isItemSelectable(it)) {
        state.checkedKeys.delete(k);
      }
    }
    if (state.selectedKey && !state.itemMap.has(state.selectedKey)) {
      state.selectedKey = null;
    }
  }

  function upsertSingleItem(item) {
    if (!item || !item.key) return;
    const idx = state.items.findIndex((x) => x.key === item.key);
    if (idx >= 0) {
      state.items[idx] = item;
    } else {
      state.items.push(item);
    }
    state.itemMap.set(item.key, item);
    if (!isItemSelectable(item)) {
      state.checkedKeys.delete(item.key);
    }
  }

  // -------------------------------------------------------------------------
  // Python Bridge RPC Wrapper
  // -------------------------------------------------------------------------

  async function callApi(method, ...args) {
    const api = window.pywebview && window.pywebview.api;
    if (!api || typeof api[method] !== "function") {
      return null;
    }
    try {
      return await api[method](...args);
    } catch (err) {
      console.error(`[SOFC bridge] ${method} failed:`, err);
      showToast(`操作失败：${err && err.message ? err.message : String(err)}`, "danger");
      return null;
    }
  }

  async function openExternalUrl(url) {
    if (!isSafeHttpUrl(url)) return;
    if (window.pywebview && window.pywebview.api && window.pywebview.api.open_url) {
      await callApi("open_url", url);
    } else {
      window.open(url, "_blank", "noopener,noreferrer");
    }
  }

  async function copyToClipboard(text, successMsg = "已复制到剪贴板") {
    if (!text) return;
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.copy_text === "function") {
      const res = await callApi("copy_text", String(text));
      if (res && res.ok === false) {
        showToast(res.error || "复制失败，请手动选中复制", "danger");
        return;
      }
      if (res !== null) {
        showToast(successMsg, "success");
        return;
      }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(String(text));
        showToast(successMsg, "success");
        return;
      } catch {
        // fall through to failure toast
      }
    }
    showToast("复制失败，请手动选中复制", "danger");
  }

  // -------------------------------------------------------------------------
  // Theme & Layout Persistence
  // -------------------------------------------------------------------------

  function applyTheme(effectiveDark) {
    state.effectiveDark = Boolean(effectiveDark);
    document.documentElement.dataset.theme = state.effectiveDark ? "dark" : "light";
  }

  function applyPaneRatio(ratio) {
    const clamped = Math.max(0.45, Math.min(0.78, Number(ratio) || 0.66));
    state.settings.pane_ratio = clamped;
    document.documentElement.style.setProperty("--pane-ratio", `${(clamped * 100).toFixed(2)}%`);
  }

  // -------------------------------------------------------------------------
  // Rendering: Topbar, List, Inspector, Statusbar, Logs
  // -------------------------------------------------------------------------

  function renderAll() {
    renderTopbar();
    renderWarningBanner();
    renderList();
    renderInspector();
    renderStatusbar();
  }

  function renderTopbar() {
    const counts = computeStatusCounts();
    dom.countUpdatable.textContent = String(counts.updatable);
    dom.countAll.textContent = String(counts.all);
    dom.countReview.textContent = String(counts.review);
    dom.countIgnored.textContent = String(counts.ignored);

    for (const btn of dom.tabBtns) {
      const active = btn.dataset.tab === state.activeTab;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }

    // Category pill
    dom.categoryLabel.textContent = CATEGORY_LABELS[state.categoryFilter] || "全部";
    dom.btnCategory.classList.toggle("is-filtered", state.categoryFilter !== "all");

    // Global default update method pill
    const gMethod = state.settings.default_update_method || "auto";
    const gMeta = getMethodInfo(gMethod);
    dom.globalMethodIcon.innerHTML = getMethodIcon(gMethod);
    dom.globalMethodLabel.textContent = gMeta.shortLabel;
    dom.btnGlobalMethod.classList.toggle("is-filtered", gMethod !== "auto");

    // Scan / Cancel button
    const busy = state.isScanning || state.isExecuting;
    if (busy) {
      dom.btnScanIcon.innerHTML = ICONS.spinner;
      dom.btnScanLabel.textContent = "取消";
      dom.btnScan.classList.add("is-danger-subtle");
      dom.btnScan.title = "取消当前任务";
    } else {
      dom.btnScanIcon.innerHTML = ICONS.refresh;
      dom.btnScanLabel.textContent = "重新检测";
      dom.btnScan.classList.remove("is-danger-subtle");
      dom.btnScan.title = "重新检测本机软件更新 (F5)";
    }

    // Primary Split CTA
    const checkedCount = state.checkedKeys.size;
    dom.btnUpdatePrimary.disabled = checkedCount === 0 || busy;
    if (state.isExecuting) {
      dom.btnUpdateLabel.textContent = "执行中…";
    } else {
      dom.btnUpdateLabel.textContent = `一键更新 (${checkedCount})`;
    }
  }

  function renderWarningBanner() {
    const msgs = [];
    if (state.watchError) msgs.push(state.watchError);
    if (Array.isArray(state.warnings)) {
      for (const w of state.warnings) {
        if (w) msgs.push(String(w));
      }
    }
    if (msgs.length === 0 || state.warningDismissed) {
      dom.warningBanner.hidden = true;
      return;
    }
    dom.warningBannerText.textContent = msgs.join(" · ");
    dom.warningBanner.hidden = false;
  }

  function renderSortIndicators() {
    for (const head of dom.sortHeads) {
      const field = head.dataset.sort;
      const ind = head.querySelector(".sort-indicator");
      const sorted = state.sortField === field;
      head.classList.toggle("is-sorted", sorted);
      if (ind) {
        ind.innerHTML = sorted ? (state.sortDir === "asc" ? ICONS.chevronUp : ICONS.chevronDown) : "";
      }
    }
  }

  function renderHeaderCheckbox(visibleItems) {
    const autoKeys = visibleItems.filter(isItemAutoSelectable).map((it) => it.key);
    const btn = dom.selectAllBtn;
    const box = btn.querySelector(".checkbox-box");
    if (autoKeys.length === 0) {
      btn.setAttribute("aria-checked", "false");
      btn.disabled = true;
      box.innerHTML = "";
      return;
    }
    btn.disabled = false;
    const selectedCount = autoKeys.filter((k) => state.checkedKeys.has(k)).length;
    if (selectedCount === 0) {
      btn.setAttribute("aria-checked", "false");
      box.innerHTML = "";
    } else if (selectedCount === autoKeys.length) {
      btn.setAttribute("aria-checked", "true");
      box.innerHTML = ICONS.check;
    } else {
      btn.setAttribute("aria-checked", "mixed");
      box.innerHTML = ICONS.minus;
    }
  }

  function renderList() {
    const visible = getVisibleItems();
    renderSortIndicators();
    renderHeaderCheckbox(visible);

    if (visible.length === 0) {
      dom.listBody.innerHTML = "";
      dom.listEmpty.hidden = false;
      dom.listEmpty.innerHTML = buildEmptyStateHtml();
      return;
    }

    dom.listEmpty.hidden = true;
    const parts = [];

    for (const item of visible) {
      const selected = item.key === state.selectedKey;
      const selectable = isItemSelectable(item);
      const checked = selectable && state.checkedKeys.has(item.key);
      const isBlocked = item.status === "mismatch_blocked";
      const isSafetyBlocked = isMismatchBlocked(item);
      const isIgnored = item.status === "ignored";
      const isMuted = item.status === "up_to_date" || item.status === "untracked";

      const rowClasses = ["pkg-row"];
      if (selected) rowClasses.push("is-selected");
      if (isBlocked) rowClasses.push("is-blocked");
      if (isIgnored) rowClasses.push("is-ignored");
      if (isMuted) rowClasses.push("is-muted");

      // Col 1: Checkbox
      const checkHtml = selectable
        ? `<button type="button" class="checkbox-btn" data-action="toggle-check" data-key="${escapeHtml(item.key)}" role="checkbox" aria-checked="${checked ? "true" : "false"}" aria-label="选择 ${escapeHtml(item.name)}">` +
            `<span class="checkbox-box" aria-hidden="true">${checked ? ICONS.check : ""}</span>` +
          `</button>`
        : `<span class="check-dash" aria-hidden="true">—</span>`;

      // Col 2: Software Name + Critical Badges + Lightweight Source Subline
      const badges = [];
      if (isBlocked) {
        badges.push(`<span class="badge badge-danger">冲突</span>`);
      } else if (item.status === "needs_review") {
        badges.push(`<span class="badge badge-amber">待确认</span>`);
      } else if (isIgnored) {
        badges.push(`<span class="badge badge-neutral">已忽略</span>`);
      } else if (item.status === "updatable") {
        if (item.is_security_update) {
          badges.push(`<span class="badge badge-rose">安全</span>`);
        }
        if (item.is_major_upgrade) {
          badges.push(`<span class="badge badge-amber">主版本</span>`);
        }
        if (item.is_pinned) {
          badges.push(`<span class="badge badge-neutral">已锁定</span>`);
        }
      }

      const subMeta = formatSourceMeta(item);

      // Col 3: Version Micro-Typography
      const inst = String(item.installed || "").trim();
      const avail = String(item.available || "").trim();
      let versionHtml = "";
      if (
        avail &&
        (item.status === "updatable" ||
          item.status === "needs_review" ||
          item.status === "mismatch_blocked")
      ) {
        const newCls = isBlocked
          ? "ver-new is-blocked"
          : item.is_major_upgrade
            ? "ver-new is-major"
            : "ver-new";
        versionHtml =
          `<span class="ver-old">${escapeHtml(inst || "未知")}</span>` +
          `<span class="ver-target">` +
            `<span class="ver-arrow" aria-hidden="true">→</span>` +
            `<span class="${newCls}">${escapeHtml(avail)}</span>` +
          `</span>`;
      } else {
        versionHtml = `<span class="ver-current">${escapeHtml(inst || "未知")}</span>`;
      }

      // Col 4: Update Method Pill
      const method = getEffectiveMethod(item);
      const methodInfo = getMethodInfo(method);
      const supported = Array.isArray(item.supported_methods) ? item.supported_methods : [];
      const switchable = !isSafetyBlocked && supported.length > 1;
      const pillTone = isBlocked ? "blocked" : method;
      const pillLabel = isBlocked ? "已拦截" : methodInfo.shortLabel;
      const pillTitle = isBlocked
        ? item.status_detail || "检测到 Publisher 冲突，已拦截"
        : switchable
          ? item.method_overridden
            ? `已单独覆盖为「${methodInfo.label}」，点击可切换或恢复默认`
            : `${methodInfo.label}（点击切换更新方式）`
          : methodInfo.description;

      const pillInner =
        getMethodIcon(method, isBlocked) +
        `<span class="method-pill-label">${escapeHtml(pillLabel)}</span>` +
        (item.method_overridden && !isSafetyBlocked
          ? `<span class="method-override-dot" title="已覆盖默认方式"></span>`
          : "") +
        (switchable
          ? `<svg class="icon method-pill-chevron" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>`
          : "");

      const methodHtml = switchable
        ? `<button type="button" class="method-pill method-tone-${escapeHtml(pillTone)} is-switchable" data-action="open-method-menu" data-key="${escapeHtml(item.key)}" title="${escapeHtml(pillTitle)}">${pillInner}</button>`
        : `<span class="method-pill method-tone-${escapeHtml(pillTone)}" title="${escapeHtml(pillTitle)}">${pillInner}</span>`;

      // Col 5: Dynamic Primary Light Button + Hover Context Menu Button
      const act = getRowActionSpec(item);
      const actBtnHtml =
        act.kind === "none"
          ? `<span class="row-action-dash">—</span>`
          : `<button type="button" class="row-action-btn${act.actionable ? " is-actionable" : ""}" data-action="row-primary" data-act-kind="${escapeHtml(act.kind)}" data-key="${escapeHtml(item.key)}"${act.kind === "execute" && (state.isScanning || state.isExecuting) ? " disabled" : ""}>${escapeHtml(act.label)}</button>`;

      const moreHtml = `<button type="button" class="row-more-btn" data-action="open-row-menu" data-key="${escapeHtml(item.key)}" title="更多操作" aria-label="更多操作">${ICONS.more}</button>`;

      parts.push(
        `<div class="${rowClasses.join(" ")}" role="row" data-key="${escapeHtml(item.key)}">` +
          `<div class="col-check">${checkHtml}</div>` +
          `<div class="cell-software">` +
            `<div class="pkg-title-line">` +
              `<span class="pkg-name" title="${escapeHtml(item.name || item.id)}">${escapeHtml(item.name || item.id || "未知软件")}</span>` +
              badges.join("") +
            `</div>` +
            `<div class="pkg-subline" title="${escapeHtml(subMeta)}">${escapeHtml(subMeta)}</div>` +
          `</div>` +
          `<div class="cell-version">${versionHtml}</div>` +
          `<div class="cell-method">${methodHtml}</div>` +
          `<div class="cell-action">${actBtnHtml}${moreHtml}</div>` +
        `</div>`
      );
    }

    dom.listBody.innerHTML = parts.join("");
  }

  function buildEmptyStateHtml() {
    const counts = computeStatusCounts();
    if (state.isScanning && state.items.length === 0) {
      return (
        `<div class="empty-icon-ring">${ICONS.spinner}</div>` +
        `<p class="empty-title">正在检测本机软件与开发环境…</p>` +
        `<p class="empty-desc">正在并发检查 WinGet、GitHub Releases 与本机开发工具链，请稍候。</p>`
      );
    }
    if (state.searchQuery.trim() || state.categoryFilter !== "all") {
      return (
        `<div class="empty-icon-ring">${ICONS.info}</div>` +
        `<p class="empty-title">没有找到匹配的软件</p>` +
        `<p class="empty-desc">尝试调整搜索关键词或切换分类筛选条件。</p>` +
        `<button type="button" class="btn btn-subtle btn-sm" data-empty-action="reset-filters">清除筛选条件</button>`
      );
    }
    if (state.activeTab === "updatable") {
      if (counts.all > 0) {
        return (
          `<div class="empty-icon-ring is-success">${ICONS.shieldCheck}</div>` +
          `<p class="empty-title">所有已追踪软件均为最新版本</p>` +
          `<p class="empty-desc">共扫描到 ${counts.all} 项可见软件，当前没有待更新项。</p>` +
          `<button type="button" class="btn btn-subtle btn-sm" data-empty-action="view-all">查看全部 ${counts.all} 项</button>`
        );
      }
      return (
        `<div class="empty-icon-ring">${ICONS.refresh}</div>` +
        `<p class="empty-title">尚未获取软件清单</p>` +
        `<p class="empty-desc">点击「重新检测」扫描本机已安装软件与可用更新。</p>` +
        `<button type="button" class="btn btn-primary btn-sm" data-empty-action="rescan">立即检测</button>`
      );
    }
    if (state.activeTab === "review") {
      return (
        `<div class="empty-icon-ring is-success">${ICONS.shieldCheck}</div>` +
        `<p class="empty-title">暂无待确认或冲突项</p>` +
        `<p class="empty-desc">未知本地版本或 Publisher 冲突的软件会在此集中展示，保障升级安全。</p>`
      );
    }
    if (state.activeTab === "ignored") {
      return (
        `<div class="empty-icon-ring">${ICONS.eyeOff}</div>` +
        `<p class="empty-title">暂无已忽略软件</p>` +
        `<p class="empty-desc">在软件行右键或右侧面板中选择「跳过此版本」或「永久忽略」即可归入此处。</p>`
      );
    }
    return (
      `<div class="empty-icon-ring">${ICONS.info}</div>` +
      `<p class="empty-title">列表为空</p>` +
      `<p class="empty-desc">点击右上角「重新检测」开始扫描。</p>`
    );
  }

  // -------------------------------------------------------------------------
  // Rendering: Right Inspector Pane
  // -------------------------------------------------------------------------

  function renderInspector() {
    const item = state.selectedKey ? state.itemMap.get(state.selectedKey) : null;
    if (!item) {
      dom.inspectorContent.innerHTML = buildOverviewInspectorHtml();
      return;
    }
    dom.inspectorContent.innerHTML = buildItemInspectorHtml(item);
  }

  function buildOverviewInspectorHtml() {
    const counts = computeStatusCounts();
    const gMethod = state.settings.default_update_method || "auto";
    const gMeta = getMethodInfo(gMethod);
    const relTime = formatRelativeTime(state.scannedAt) || "等待检测";

    return (
      `<div class="inspector-card">` +
        `<div class="card-section-header">` +
          `<span class="card-section-title">本机软件概览</span>` +
          `<span class="badge badge-neutral">${escapeHtml(relTime)}</span>` +
        `</div>` +
        `<div class="overview-grid">` +
          `<button type="button" class="stat-tile" data-overview-tab="updatable">` +
            `<span class="stat-value${counts.updatable > 0 ? " is-accent" : ""}">${counts.updatable}</span>` +
            `<span class="stat-label">待更新软件</span>` +
          `</button>` +
          `<button type="button" class="stat-tile" data-overview-tab="review">` +
            `<span class="stat-value${counts.review > 0 ? " is-warning" : ""}">${counts.review}</span>` +
            `<span class="stat-label">待确认 / 拦截</span>` +
          `</button>` +
          `<button type="button" class="stat-tile" data-overview-tab="all">` +
            `<span class="stat-value">${counts.all}</span>` +
            `<span class="stat-label">可见软件总数</span>` +
          `</button>` +
          `<button type="button" class="stat-tile" data-overview-tab="ignored">` +
            `<span class="stat-value">${counts.ignored}</span>` +
            `<span class="stat-label">已忽略项</span>` +
          `</button>` +
        `</div>` +
        `<div class="callout callout-neutral">` +
          `<span class="callout-icon">${getMethodIcon(gMethod)}</span>` +
          `<div class="callout-body">` +
            `<div class="callout-title">全局默认更新方式：${escapeHtml(gMeta.label)}</div>` +
            `<div>${escapeHtml(gMeta.description)}。您也可以在左侧任意软件行单击「更新方式」胶囊单独定制。</div>` +
          `</div>` +
        `</div>` +
      `</div>` +
      `<div class="inspector-card">` +
        `<div class="card-section-header"><span class="card-section-title">快捷键与提示</span></div>` +
        `<ul class="shortcut-list">` +
          `<li class="shortcut-item"><span>聚焦搜索框</span><span class="kbd-chip">Ctrl + F</span></li>` +
          `<li class="shortcut-item"><span>上下切换查看软件详情</span><span class="kbd-chip">↑ / ↓</span></li>` +
          `<li class="shortcut-item"><span>勾选 / 取消勾选当前软件</span><span class="kbd-chip">Space</span></li>` +
          `<li class="shortcut-item"><span>重新检测更新</span><span class="kbd-chip">F5</span></li>` +
          `<li class="shortcut-item"><span>关闭弹窗或菜单</span><span class="kbd-chip">Esc</span></li>` +
        `</ul>` +
      `</div>`
    );
  }

  function buildItemInspectorHtml(item) {
    const isBlocked = item.status === "mismatch_blocked";
    const isSafetyBlocked = isMismatchBlocked(item);
    const method = getEffectiveMethod(item);
    const methodInfo = getMethodInfo(method);
    const supported = Array.isArray(item.supported_methods) ? item.supported_methods : [];
    const switchable = !isSafetyBlocked && supported.length > 1;
    const busy = state.isScanning || state.isExecuting;

    const inst = String(item.installed || "").trim();
    const avail = String(item.available || "").trim();
    const hasTransition =
      avail &&
      (item.status === "updatable" ||
        item.status === "needs_review" ||
        item.status === "mismatch_blocked");

    // Version bar
    let verBarHtml = "";
    if (hasTransition) {
      const newCls = isBlocked
        ? "ver-new is-blocked"
        : item.is_major_upgrade
          ? "ver-new is-major"
          : "ver-new";
      verBarHtml =
        `<span class="detail-version-label">版本</span>` +
        `<span class="mono ver-old">${escapeHtml(inst || "未知")}</span>` +
        `<span class="ver-arrow">→</span>` +
        `<span class="mono ${newCls}">${escapeHtml(avail)}</span>`;
    } else {
      verBarHtml =
        `<span class="detail-version-label">当前版本</span>` +
        `<span class="mono ver-current">${escapeHtml(inst || "未知")}</span>`;
    }

    if (item.is_security_update && item.status === "updatable") {
      verBarHtml += `<span class="badge badge-rose">安全更新</span>`;
    }
    if (item.is_major_upgrade && item.status === "updatable") {
      verBarHtml += `<span class="badge badge-amber">跨主版本</span>`;
    }
    if (item.is_pinned) {
      verBarHtml += `<span class="badge badge-neutral">已锁定 (pin)</span>`;
    }

    // Meta chips
    const metaChips = [];
    if (item.id) {
      metaChips.push(
        `<button type="button" class="meta-chip copyable mono" data-inspector-action="copy-id" title="点击复制软件包 ID">${escapeHtml(item.id)}</button>`
      );
    }
    const facts = item.display_facts || {};
    [
      ["类型", facts.type || (item.is_noise || item.category === "system" ? "系统组件" : "普通应用")],
      ["发布者", facts.publisher || item.publisher || "未知"],
      ["更新来源", facts.update_source || "未知"],
    ].forEach(([label, value]) => {
      metaChips.push('<span class="meta-chip"><span class="meta-chip-label">' +
        escapeHtml(label) + '：</span>' + escapeHtml(value) + '</span>');
    });

    // Safety Callouts
    const callouts = [];
    if (isBlocked) {
      callouts.push(
        `<div class="callout callout-danger">` +
          `<span class="callout-icon">${ICONS.shieldAlert}</span>` +
          `<div class="callout-body">` +
            `<div class="callout-title">安全拦截：Publisher 冲突</div>` +
            `<div>${escapeHtml(item.status_detail || "检测到本地安装项与上游源发布者不一致，已禁止自动升级并屏蔽冲突链接以防错装。")}</div>` +
          `</div>` +
        `</div>`
      );
    } else {
      if (item.is_major_upgrade && item.status === "updatable") {
        callouts.push(
          `<div class="callout callout-warning">` +
            `<span class="callout-icon">${ICONS.alertTriangle}</span>` +
            `<div class="callout-body">` +
              `<div class="callout-title">跨主版本升级提示</div>` +
              `<div>主版本号变更可能引入不兼容改动，已自动从「全选」排除。建议先查阅下方更新日志后再手动升级。</div>` +
            `</div>` +
          `</div>`
        );
      }
      if (isConfirmOnlyOwner(item) && item.status === "updatable") {
        callouts.push(
          `<div class="callout callout-warning">` +
            `<span class="callout-icon">${ICONS.terminal}</span>` +
            `<div class="callout-body">` +
              `<div class="callout-title">版本管理器受控运行时</div>` +
              `<div>该环境由 ${escapeHtml((item.owner || "版本管理器").toUpperCase())} 托管，禁止直接静默覆盖安装。请复制下方原生命令在终端确认执行。</div>` +
            `</div>` +
          `</div>`
        );
      }
      if (item.status === "needs_review") {
        callouts.push(
          `<div class="callout callout-warning">` +
            `<span class="callout-icon">${ICONS.alertTriangle}</span>` +
            `<div class="callout-body">` +
              `<div class="callout-title">待确认版本</div>` +
              `<div>${escapeHtml(item.status_detail || "无法精确识别本地安装版本，建议前往官方发布页核对后再更新。")}</div>` +
            `</div>` +
          `</div>`
        );
      }
      if (item.status === "ignored") {
        const origConflictDetail =
          isSafetyBlocked && item.metadata && item.metadata._orig_status_detail
            ? String(item.metadata._orig_status_detail)
            : "";
        const ignoredDesc = origConflictDetail
          ? `${item.status_detail || "已永久忽略该冲突项。"}（${origConflictDetail}）`
          : item.status_detail || "当前处于忽略状态，不会计入待更新提醒。";
        callouts.push(
          `<div class="callout callout-neutral">` +
            `<span class="callout-icon">${ICONS.eyeOff}</span>` +
            `<div class="callout-body">` +
              `<div class="callout-title">已忽略此软件更新</div>` +
              `<div>${escapeHtml(ignoredDesc)}</div>` +
            `</div>` +
          `</div>`
        );
      }
    }

    // Header Card
    const headerCard =
      `<div class="inspector-card">` +
        `<div class="detail-top">` +
          `<div>` +
            `<h2 class="detail-title">${escapeHtml(item.name || item.id || "未知软件")}</h2>` +
            `<div class="detail-meta-row">${metaChips.join("")}</div>` +
          `</div>` +
        `</div>` +
        `<div class="detail-version-bar">${verBarHtml}</div>` +
        callouts.join("") +
      `</div>`;

    // Update Method & Action Card
    const shouldShowAssetPreview =
      !isSafetyBlocked &&
      Boolean(item.github_repo) &&
      (method === "github_asset" || (method === "download" && (item.via_github || item.provider !== "winget")));

    let assetPreviewHtml = "";
    if (shouldShowAssetPreview) {
      assetPreviewHtml = buildAssetPreviewHtml(item);
    }

    const cmdArr = Array.isArray(item.upgrade_command) ? item.upgrade_command : [];
    const cmdStr = cmdArr.join(" ").trim();
    let cmdBoxHtml = "";
    if (cmdStr && !isSafetyBlocked) {
      const isAltCmd = shouldShowAssetPreview || (method !== "owner_command" && method !== "silent");
      const box =
        `<div class="cmd-box${isAltCmd ? " is-alt" : ""}">` +
          `<code class="cmd-code">$ ${escapeHtml(cmdStr)}</code>` +
          `<button type="button" class="btn-ghost-xs" data-inspector-action="copy-cmd" title="复制命令">${ICONS.copy}<span>复制</span></button>` +
        `</div>`;
      cmdBoxHtml = isAltCmd
        ? `<div class="cmd-alt-wrap"><span class="cmd-alt-label">备选终端命令</span>${box}</div>`
        : box;
    }

    const hintHtml =
      item.upgrade_hint && !isSafetyBlocked && method !== "github_asset"
        ? `<p class="method-desc">${escapeHtml(item.upgrade_hint)}</p>`
        : "";

    const primaryActionHtml = buildInspectorPrimaryButton(item, busy);

    const secondaryBtns = [];
    if (item.status === "ignored") {
      secondaryBtns.push(
        `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="unignore">${ICONS.rotateCcw}<span>取消忽略</span></button>`
      );
    } else if (isBlocked) {
      secondaryBtns.push(
        `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="ignore-forever">${ICONS.eyeOff}<span>永久忽略</span></button>`
      );
    } else {
      if (item.status === "updatable" && avail) {
        secondaryBtns.push(
          `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="ignore-version">${ICONS.skipForward}<span>跳过此版本</span></button>`
        );
      }
      secondaryBtns.push(
        `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="ignore-forever">${ICONS.eyeOff}<span>忽略</span></button>`
      );
    }
    if (!isSafetyBlocked) {
      secondaryBtns.push(
        `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="bind-github">${ICONS.link}<span>${item.github_repo ? "更改 GitHub" : "关联 GitHub"}</span></button>`
      );
      if (isSafeHttpUrl(item.release_url)) {
        secondaryBtns.push(
          `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="open-release">${ICONS.external}<span>发布页</span></button>`
        );
      }
    }

    const methodCard =
      `<div class="inspector-card">` +
        `<div class="card-section-header">` +
          `<span class="card-section-title">更新方式</span>` +
          (item.method_overridden && !isSafetyBlocked
            ? `<button type="button" class="btn-ghost-xs" data-inspector-action="reset-method">${ICONS.rotateCcw}<span>恢复默认</span></button>`
            : "") +
        `</div>` +
        `<div class="method-control-row">` +
          `<button type="button" class="method-select-btn" id="inspector-method-btn" data-inspector-action="open-method-menu"${switchable ? "" : " disabled"}>` +
            `<span class="method-select-left">` +
              getMethodIcon(method, isBlocked) +
              `<span>${escapeHtml(isBlocked ? "已拦截（只读隔离）" : isSafetyBlocked ? "已忽略（只读隔离）" : methodInfo.label)}</span>` +
              (item.method_overridden && !isSafetyBlocked ? `<span class="badge badge-accent">已定制</span>` : "") +
            `</span>` +
            (switchable ? ICONS.chevronDown : "") +
          `</button>` +
        `</div>` +
        `<p class="method-desc">${escapeHtml(isSafetyBlocked ? "检测到发布者冲突，禁止自动覆盖或下载安装。" : methodInfo.description)}</p>` +
        assetPreviewHtml +
        cmdBoxHtml +
        hintHtml +
        `<div class="detail-actions-bar">` +
          primaryActionHtml +
          secondaryBtns.join("") +
        `</div>` +
      `</div>`;

    // Release Notes Card
    const notesCard = buildNotesCardHtml(item, isSafetyBlocked);

    return headerCard + methodCard + notesCard;
  }

  function buildInspectorPrimaryButton(item, busy) {
    if (item.status === "mismatch_blocked" || item.status === "ignored" || item.is_pinned) {
      return "";
    }
    const method = getEffectiveMethod(item);
    if (item.status !== "updatable") {
      if (method === "open_release" && isSafeHttpUrl(item.release_url)) {
        return `<button type="button" class="btn btn-subtle btn-sm" data-inspector-action="open-release">${ICONS.external}<span>打开发布页</span></button>`;
      }
      return "";
    }
    if (method === "read_only" || method === "self_managed") {
      return "";
    }
    const label = getInspectorPrimaryLabel(item);
    if (method === "owner_command" && isConfirmOnlyOwner(item)) {
      return `<button type="button" class="btn btn-primary btn-sm" data-inspector-action="copy-cmd">${ICONS.copy}<span>${escapeHtml(label)}</span></button>`;
    }
    if (method === "open_release") {
      return `<button type="button" class="btn btn-primary btn-sm" data-inspector-action="open-release">${ICONS.external}<span>${escapeHtml(label)}</span></button>`;
    }
    if (method === "open_store") {
      return `<button type="button" class="btn btn-primary btn-sm" data-inspector-action="open-store">${ICONS.store}<span>${escapeHtml(label)}</span></button>`;
    }
    return `<button type="button" class="btn btn-primary btn-sm" data-inspector-action="execute-single"${busy ? " disabled" : ""}>${getMethodIcon(method)}<span>${escapeHtml(label)}</span></button>`;
  }

  function buildAssetPreviewHtml(item) {
    const cached = state.assetCache.get(item.key);
    if (state.inspectorAssetLoading && !cached) {
      return (
        `<div class="asset-preview">` +
          `<span class="asset-preview-icon">${ICONS.spinner}</span>` +
          `<div class="asset-preview-info">` +
            `<div class="asset-preview-name">正在匹配 GitHub Releases Windows 安装包…</div>` +
            `<div class="asset-preview-meta">${escapeHtml(item.github_repo)}</div>` +
          `</div>` +
        `</div>`
      );
    }
    if (cached && cached.ok && cached.asset_name) {
      const metaParts = [];
      const sizeStr = formatBytes(cached.asset_size);
      if (sizeStr) metaParts.push(sizeStr);
      metaParts.push(
        cached.sha256_available
          ? `<span class="badge badge-success">含 SHA256</span>`
          : `<span class="badge badge-neutral">无校验哈希</span>`
      );
      return (
        `<div class="asset-preview">` +
          `<span class="asset-preview-icon">${ICONS.package}</span>` +
          `<div class="asset-preview-info">` +
            `<div class="asset-preview-name" title="${escapeHtml(cached.asset_name)}">${escapeHtml(cached.asset_name)}</div>` +
            `<div class="asset-preview-meta">${metaParts.join(" · ")}</div>` +
          `</div>` +
        `</div>`
      );
    }
    if (cached && !cached.ok) {
      return (
        `<div class="asset-preview is-error">` +
          `<span class="asset-preview-icon">${ICONS.alertTriangle}</span>` +
          `<div class="asset-preview-info">` +
            `<div class="asset-preview-name">未匹配到可直接安装的 Windows 资产</div>` +
            `<div class="asset-preview-meta">${escapeHtml(cached.error || "可切换为「打开发布页」手动下载")}</div>` +
          `</div>` +
        `</div>`
      );
    }
    if (item.github_asset_name) {
      return (
        `<div class="asset-preview">` +
          `<span class="asset-preview-icon">${ICONS.package}</span>` +
          `<div class="asset-preview-info">` +
            `<div class="asset-preview-name">${escapeHtml(item.github_asset_name)}</div>` +
            `<div class="asset-preview-meta">${escapeHtml(item.github_repo)}</div>` +
          `</div>` +
        `</div>`
      );
    }
    return "";
  }

  function buildNotesCardHtml(item, isBlocked) {
    const notes = state.notesCache.get(item.key);
    const sourceBadgeMap = {
      github: "GitHub Releases",
      winget: "winget 清单",
      cache: "本地缓存",
      hint: "状态说明",
    };

    let sourceTag = "";
    let versionTag = "";
    let externalBtn = "";
    let bodyHtml = "";

    if (isBlocked) {
      bodyHtml =
        `<div class="notes-empty">` +
        `因检测到本地软件与上游源发布者不一致，已自动拦截更新日志与外部下载链接，避免误导安装错误软件。` +
        `如需监控该软件的真实开源版本，可手动添加便携监控或确认来源。` +
        `</div>`;
    } else if (state.inspectorNotesLoading && !notes) {
      bodyHtml =
        `<div class="notes-skeleton" aria-label="正在加载更新日志">` +
          `<div class="skeleton-line" style="width: 48%"></div>` +
          `<div class="skeleton-line" style="width: 92%"></div>` +
          `<div class="skeleton-line" style="width: 84%"></div>` +
          `<div class="skeleton-line" style="width: 68%"></div>` +
        `</div>`;
    } else if (notes && notes.text && notes.text.trim()) {
      const srcName = sourceBadgeMap[notes.source] || notes.source || "";
      if (srcName) sourceTag = `<span class="badge badge-neutral">${escapeHtml(srcName)}</span>`;
      if (notes.version) versionTag = `<span class="badge badge-accent mono">${escapeHtml(notes.version)}</span>`;

      const releaseUrl = notes.release_url || item.release_url || notes.homepage || "";
      if (isSafeHttpUrl(releaseUrl)) {
        externalBtn = `<button type="button" class="icon-btn icon-btn-xs" data-external-url="${escapeHtml(releaseUrl)}" title="在浏览器中打开发布页">${ICONS.external}</button>`;
      }

      const rendered = renderMarkdown(notes.text, notes.github_repo || item.github_repo || "");
      bodyHtml = rendered
        ? `<div class="markdown-body">${rendered}</div>`
        : `<div class="notes-empty">该版本未提供更新日志说明。</div>`;
    } else if (item.release_notes && item.release_notes.trim()) {
      const rendered = renderMarkdown(item.release_notes, item.github_repo || "");
      bodyHtml = `<div class="markdown-body">${rendered}</div>`;
    } else {
      bodyHtml = `<div class="notes-empty">暂无此版本的更新日志。${item.github_repo ? "" : "可点击上方「关联 GitHub」绑定仓库以获取 Release 说明。"}</div>`;
    }

    return (
      `<div class="inspector-card notes-card">` +
        `<div class="card-section-header">` +
          `<span class="card-section-title">更新日志</span>` +
          `<div class="notes-header-right">${versionTag}${sourceTag}${externalBtn}</div>` +
        `</div>` +
        bodyHtml +
      `</div>`
    );
  }

  // Debounced inspector data fetch (180ms + stale-sequence guard)
  function scheduleInspectorFetch(item) {
    if (state.inspectorTimer) {
      clearTimeout(state.inspectorTimer);
      state.inspectorTimer = null;
    }
    if (!item || isMismatchBlocked(item)) {
      state.inspectorNotesLoading = false;
      state.inspectorAssetLoading = false;
      return;
    }

    const key = item.key;
    const method = getEffectiveMethod(item);
    const needNotes = !state.notesCache.has(key);
    const needAsset =
      Boolean(item.github_repo) &&
      (method === "github_asset" ||
        (method === "download" && (item.via_github || item.provider !== "winget"))) &&
      !state.assetCache.has(key);

    state.inspectorNotesLoading = needNotes;
    state.inspectorAssetLoading = needAsset;

    if (!needNotes && !needAsset) return;

    const reqSeq = ++state.inspectorReqSeq;
    state.inspectorTimer = setTimeout(async () => {
      state.inspectorTimer = null;
      const tasks = [];

      if (needNotes) {
        tasks.push(
          callApi("fetch_notes", key).then((res) => {
            if (reqSeq !== state.inspectorReqSeq || state.selectedKey !== key) return;
            state.inspectorNotesLoading = false;
            if (res) {
              state.notesCache.set(key, res);
            } else {
              state.notesCache.set(key, { ok: false, text: "" });
            }
            renderInspector();
          })
        );
      }

      if (needAsset) {
        tasks.push(
          callApi("resolve_github_asset", key).then((res) => {
            if (reqSeq !== state.inspectorReqSeq || state.selectedKey !== key) return;
            state.inspectorAssetLoading = false;
            if (res) {
              state.assetCache.set(key, res);
            } else {
              state.assetCache.set(key, { ok: false, error: "暂无法解析安装包" });
            }
            renderInspector();
          })
        );
      }

      await Promise.all(tasks);
    }, 180);
  }

  // -------------------------------------------------------------------------
  // Rendering: Statusbar & Execution Log Drawer
  // -------------------------------------------------------------------------

  function renderStatusbar() {
    const counts = computeStatusCounts();
    const parts = [];

    if (counts.hiddenNoise > 0) {
      parts.push(`共 ${counts.all} 项（已折叠 ${counts.hiddenNoise} 项系统扩展）`);
    } else {
      parts.push(`共 ${counts.all} 项`);
    }

    if (counts.updatable > 0) {
      parts.push(`${counts.updatable} 个可更新`);
    } else if (counts.all > 0 && counts.review === 0) {
      parts.push("全部为最新");
    }

    if (counts.review > 0) {
      parts.push(`${counts.review} 个待确认`);
    }

    const rel = formatRelativeTime(state.scannedAt);
    if (rel) parts.push(rel);

    dom.statusSummary.textContent =
      state.items.length === 0 && state.isScanning ? "正在初始化检测…" : parts.join(" · ");

    // Progress bar
    const p = state.progress;
    if (p.visible) {
      dom.progressWrap.hidden = false;
      dom.progressTrack.classList.toggle("is-indeterminate", Boolean(p.indeterminate));
      if (!p.indeterminate) {
        const pct = Math.max(0, Math.min(100, Math.round((Number(p.fraction) || 0) * 100)));
        dom.progressFill.style.width = `${pct}%`;
      } else {
        dom.progressFill.style.width = "";
      }
      dom.progressLabel.textContent = p.text || "";
    } else {
      dom.progressWrap.hidden = true;
    }

    // Log pulse & unread badge
    const active = state.isExecuting || state.isInstalling;
    dom.statusPulseDot.classList.toggle("is-active", active);
    dom.logStatusDot.className = `log-status-dot${
      active
        ? " is-running"
        : state.logState === "success"
          ? " is-success"
          : state.logState === "error"
            ? " is-error"
            : ""
    }`;

    if (state.unreadLogs > 0 && !state.logOpen) {
      dom.logUnreadBadge.hidden = false;
      dom.logUnreadBadge.textContent = state.unreadLogs > 99 ? "99+" : String(state.unreadLogs);
    } else {
      dom.logUnreadBadge.hidden = true;
    }
  }

  function setLogDrawerOpen(open) {
    state.logOpen = Boolean(open);
    dom.logDrawer.classList.toggle("is-open", state.logOpen);
    dom.logDrawer.setAttribute("aria-hidden", state.logOpen ? "false" : "true");
    dom.btnLogToggle.setAttribute("aria-expanded", state.logOpen ? "true" : "false");
    if (dom.toastContainer) {
      dom.toastContainer.classList.toggle("is-log-open", state.logOpen);
    }
    if (state.logOpen) {
      state.unreadLogs = 0;
      renderStatusbar();
      requestAnimationFrame(() => {
        dom.logBody.scrollTop = dom.logBody.scrollHeight;
      });
    }
  }

  function appendLog(message, { level = "info", itemName = "" } = {}) {
    if (!message) return;
    const entry = {
      time: formatLogTime(),
      level: level === "warning" ? "warn" : level,
      itemName: itemName || "",
      message: String(message),
    };
    state.logs.push(entry);
    if (state.logs.length > 600) {
      state.logs.shift();
    }

    dom.logCountBadge.textContent = String(state.logs.length);
    if (!state.logOpen) {
      state.unreadLogs++;
    }

    // Check whether scrolled near bottom before appending
    const nearBottom =
      dom.logBody.scrollHeight - dom.logBody.scrollTop - dom.logBody.clientHeight < 36;

    // Remove empty placeholder if first entry
    const emptyEl = dom.logBody.querySelector(".log-empty");
    if (emptyEl) emptyEl.remove();

    const lineEl = document.createElement("div");
    lineEl.className = `log-line lvl-${entry.level}`;
    lineEl.innerHTML =
      `<span class="log-time">${escapeHtml(entry.time)}</span>` +
      (entry.itemName ? `<span class="log-pkg">[${escapeHtml(entry.itemName)}]</span>` : "") +
      `<span class="log-msg">${escapeHtml(entry.message)}</span>`;
    dom.logBody.appendChild(lineEl);

    while (dom.logBody.children.length > 600) {
      dom.logBody.removeChild(dom.logBody.firstChild);
    }

    if (nearBottom) {
      dom.logBody.scrollTop = dom.logBody.scrollHeight;
    }
    renderStatusbar();
  }

  function clearLogs() {
    state.logs = [];
    state.unreadLogs = 0;
    state.logState = "idle";
    dom.logCountBadge.textContent = "0";
    dom.logBody.innerHTML =
      `<div class="log-empty">暂无执行记录。点击「一键更新」或单行操作后将在此实时显示进度。</div>`;
    renderStatusbar();
  }

  // -------------------------------------------------------------------------
  // Floating Popover & Context Menu Engine (Viewport Collision-Safe)
  // -------------------------------------------------------------------------

  function closePopover() {
    dom.popoverLayer.hidden = true;
    dom.popoverLayer.innerHTML = "";
    if (state.activePopoverAnchor) {
      state.activePopoverAnchor.setAttribute("aria-expanded", "false");
    }
    state.activePopoverAnchor = null;
    state.activePopoverType = null;
  }

  function openPopover(html, { anchorEl = null, x = 0, y = 0, type = "", alignRight = false } = {}) {
    if (anchorEl && state.activePopoverAnchor === anchorEl && state.activePopoverType === type) {
      closePopover();
      return;
    }
    closePopover();
    state.activePopoverAnchor = anchorEl;
    state.activePopoverType = type;
    if (anchorEl) anchorEl.setAttribute("aria-expanded", "true");

    dom.popoverLayer.innerHTML = html;
    dom.popoverLayer.style.left = "-9999px";
    dom.popoverLayer.style.top = "-9999px";
    dom.popoverLayer.hidden = false;

    const popRect = dom.popoverLayer.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 8;

    let left = x;
    let top = y;
    if (anchorEl) {
      const rect = anchorEl.getBoundingClientRect();
      left = alignRight ? rect.right - popRect.width : rect.left;
      top = rect.bottom + 5;
      if (top + popRect.height > vh - margin) {
        top = Math.max(margin, rect.top - popRect.height - 5);
      }
    } else {
      if (top + popRect.height > vh - margin) {
        top = Math.max(margin, y - popRect.height);
      }
    }

    if (left + popRect.width > vw - margin) {
      left = Math.max(margin, vw - popRect.width - margin);
    }
    if (left < margin) left = margin;

    dom.popoverLayer.style.left = `${Math.round(left)}px`;
    dom.popoverLayer.style.top = `${Math.round(top)}px`;
  }

  function openCategoryMenu(anchorEl) {
    const cats = ["all", ...computeAvailableCategories()];
    const html =
      `<div class="menu-section-label">按分类筛选</div>` +
      cats
        .map((c) => {
          const active = state.categoryFilter === c;
          return (
            `<button type="button" class="menu-item${active ? " is-selected" : ""}" data-pop-action="set-category" data-val="${escapeHtml(c)}">` +
              `<span class="menu-item-text"><span class="menu-item-title">${escapeHtml(CATEGORY_LABELS[c] || c)}</span></span>` +
              `<span class="menu-item-check">${active ? ICONS.check : ""}</span>` +
            `</button>`
          );
        })
        .join("");
    openPopover(html, { anchorEl, type: "category" });
  }

  function openGlobalMethodMenu(anchorEl) {
    const current = state.settings.default_update_method || "auto";
    const html =
      `<div class="menu-section-label">全局默认更新方式</div>` +
      GLOBAL_METHOD_OPTIONS.map((m) => {
        const info = getMethodInfo(m);
        const active = current === m;
        return (
          `<button type="button" class="menu-item${active ? " is-selected" : ""}" data-pop-action="set-global-method" data-val="${escapeHtml(m)}">` +
            `<span class="menu-item-icon">${getMethodIcon(m)}</span>` +
            `<span class="menu-item-text">` +
              `<span class="menu-item-title">${escapeHtml(info.label)}</span>` +
              `<span class="menu-item-sub">${escapeHtml(info.description)}</span>` +
            `</span>` +
            `<span class="menu-item-check">${active ? ICONS.check : ""}</span>` +
          `</button>`
        );
      }).join("");
    openPopover(html, { anchorEl, type: "global-method" });
  }

  function openPackageMethodMenu(item, anchorEl) {
    if (!item || isMismatchBlocked(item)) return;
    const supported = Array.isArray(item.supported_methods) ? item.supported_methods : [];
    if (supported.length <= 1) return;
    const current = getEffectiveMethod(item);

    const rows = supported.map((m) => {
      const info = getMethodInfo(m);
      const active = current === m;
      return (
        `<button type="button" class="menu-item${active ? " is-selected" : ""}" data-pop-action="set-pkg-method" data-key="${escapeHtml(item.key)}" data-val="${escapeHtml(m)}">` +
          `<span class="menu-item-icon">${getMethodIcon(m)}</span>` +
          `<span class="menu-item-text">` +
            `<span class="menu-item-title">${escapeHtml(info.label)}</span>` +
            `<span class="menu-item-sub">${escapeHtml(info.description)}</span>` +
          `</span>` +
          `<span class="menu-item-check">${active ? ICONS.check : ""}</span>` +
        `</button>`
      );
    });

    if (item.method_overridden) {
      rows.push(`<div class="menu-divider"></div>`);
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="set-pkg-method" data-key="${escapeHtml(item.key)}" data-val="">` +
          `<span class="menu-item-icon">${ICONS.rotateCcw}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">恢复全局默认</span></span>` +
        `</button>`
      );
    }

    const html = `<div class="menu-section-label">为此软件选择更新方式</div>${rows.join("")}`;
    openPopover(html, { anchorEl, type: `pkg-method:${item.key}` });
  }

  function openMoreActionsMenu(anchorEl) {
    const counts = computeStatusCounts();
    const checkedCount = state.checkedKeys.size;
    const busy = state.isScanning || state.isExecuting;
    const showNoise = Boolean(state.settings.show_noise);
    const curTheme = state.settings.theme || "auto";

    const html =
      `<button type="button" class="menu-item" data-pop-action="batch-download"${checkedCount === 0 || busy ? " disabled" : ""}>` +
        `<span class="menu-item-icon">${ICONS.download}</span>` +
        `<span class="menu-item-text"><span class="menu-item-title">仅下载选中安装包 (${checkedCount})</span></span>` +
      `</button>` +
      `<button type="button" class="menu-item" data-pop-action="open-store">` +
        `<span class="menu-item-icon">${ICONS.store}</span>` +
        `<span class="menu-item-text"><span class="menu-item-title">打开微软商店更新</span></span>` +
      `</button>` +
      `<button type="button" class="menu-item" data-pop-action="add-standalone">` +
        `<span class="menu-item-icon">${ICONS.plus}</span>` +
        `<span class="menu-item-text"><span class="menu-item-title">添加便携软件监控…</span></span>` +
      `</button>` +
      `<div class="menu-divider"></div>` +
      `<button type="button" class="menu-item" data-pop-action="toggle-noise">` +
        `<span class="menu-item-text">` +
          `<span class="menu-item-title">显示系统扩展噪声</span>` +
          `<span class="menu-item-sub">${counts.hiddenNoise > 0 ? `已折叠 ${counts.hiddenNoise} 项框架与系统组件` : "显示运行库与 MSIX 系统扩展"}</span>` +
        `</span>` +
        `<span class="switch-track${showNoise ? " is-on" : ""}" aria-hidden="true"><span class="switch-thumb"></span></span>` +
      `</button>` +
      `<div class="menu-divider"></div>` +
      `<div class="menu-theme-row">` +
        `<div class="menu-section-label" style="padding: 2px 3px;">外观主题</div>` +
        `<div class="segmented" role="group" aria-label="外观主题">` +
          `<button type="button" class="segmented-btn${curTheme === "auto" ? " is-active" : ""}" data-pop-action="set-theme" data-val="auto">跟随系统</button>` +
          `<button type="button" class="segmented-btn${curTheme === "light" ? " is-active" : ""}" data-pop-action="set-theme" data-val="light">浅色</button>` +
          `<button type="button" class="segmented-btn${curTheme === "dark" ? " is-active" : ""}" data-pop-action="set-theme" data-val="dark">深色</button>` +
        `</div>` +
      `</div>`;

    openPopover(html, { anchorEl, type: "more-menu", alignRight: true });
  }

  function openRowContextMenu(item, { anchorEl = null, x = 0, y = 0 } = {}) {
    if (!item) return;
    const isBlocked = item.status === "mismatch_blocked";
    const isSafetyBlocked = isMismatchBlocked(item);
    const rows = [];

    if (item.status === "ignored") {
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="ctx-unignore" data-key="${escapeHtml(item.key)}">` +
          `<span class="menu-item-icon">${ICONS.rotateCcw}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">取消忽略</span></span>` +
        `</button>`
      );
    } else if (isBlocked) {
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="ctx-ignore-forever" data-key="${escapeHtml(item.key)}">` +
          `<span class="menu-item-icon">${ICONS.eyeOff}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">永久忽略更新</span></span>` +
        `</button>`
      );
    } else {
      if (item.status === "updatable" && item.available) {
        rows.push(
          `<button type="button" class="menu-item" data-pop-action="ctx-ignore-ver" data-key="${escapeHtml(item.key)}">` +
            `<span class="menu-item-icon">${ICONS.skipForward}</span>` +
            `<span class="menu-item-text"><span class="menu-item-title">跳过此版本 (${escapeHtml(item.available)})</span></span>` +
          `</button>`
        );
      }
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="ctx-ignore-forever" data-key="${escapeHtml(item.key)}">` +
          `<span class="menu-item-icon">${ICONS.eyeOff}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">永久忽略更新</span></span>` +
        `</button>`
      );
    }

    if (!isSafetyBlocked) {
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="ctx-bind-github" data-key="${escapeHtml(item.key)}">` +
          `<span class="menu-item-icon">${ICONS.link}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">${item.github_repo ? "修改 GitHub 仓库…" : "关联 GitHub 仓库…"}</span></span>` +
        `</button>`
      );
      if (isSafeHttpUrl(item.release_url)) {
        rows.push(
          `<button type="button" class="menu-item" data-pop-action="ctx-open-release" data-key="${escapeHtml(item.key)}">` +
            `<span class="menu-item-icon">${ICONS.external}</span>` +
            `<span class="menu-item-text"><span class="menu-item-title">打开发布页</span></span>` +
          `</button>`
        );
      }
    }

    if (rows.length > 0) rows.push(`<div class="menu-divider"></div>`);

    rows.push(
      `<button type="button" class="menu-item" data-pop-action="ctx-copy-info" data-key="${escapeHtml(item.key)}">` +
        `<span class="menu-item-icon">${ICONS.copy}</span>` +
        `<span class="menu-item-text"><span class="menu-item-title">复制名称与 ID</span></span>` +
      `</button>`
    );

    const cmdArr = Array.isArray(item.upgrade_command) ? item.upgrade_command : [];
    if (cmdArr.length > 0 && !isSafetyBlocked) {
      rows.push(
        `<button type="button" class="menu-item" data-pop-action="ctx-copy-cmd" data-key="${escapeHtml(item.key)}">` +
          `<span class="menu-item-icon">${ICONS.terminal}</span>` +
          `<span class="menu-item-text"><span class="menu-item-title">复制升级命令</span></span>` +
        `</button>`
      );
    }

    openPopover(rows.join(""), {
      anchorEl,
      x,
      y,
      type: `ctx:${item.key}`,
      alignRight: Boolean(anchorEl),
    });
  }

  // -------------------------------------------------------------------------
  // Modals: Downloads, Bind GitHub, Standalone Watch
  // -------------------------------------------------------------------------

  function closeAllModals() {
    dom.modalDownloads.hidden = true;
    dom.modalBindGithub.hidden = true;
    dom.modalStandalone.hidden = true;
  }

  function openModal(el) {
    closePopover();
    el.hidden = false;
  }

  // --- Modal 1: Download & Install Manager ---
  function openDownloadModal(results) {
    const rows = new Map();
    const list = (Array.isArray(results) ? results : []).map((r, idx) => {
      const path = r.output_path || r.downloaded_path || "";
      const ext = getFileExt(path);
      const isArchive = r.installer_kind === "zip" || ARCHIVE_EXTS.has(ext);
      const entry = {
        id: idx,
        itemKey: r.item_key || "",
        itemName: r.item_name || getBasename(path) || "未知软件",
        ok: Boolean(r.ok),
        message: r.message || "",
        path,
        sha256Verified: r.sha256_verified,
        isArchive,
        installStatus: path && r.ok ? "ready" : "failed", // ready | running | done | failed | cleaned
        installMessage: "",
      };
      if (path) rows.set(path.toLowerCase(), entry);
      return entry;
    });

    state.downloadSession = { list, rows };
    renderDownloadModal();
    openModal(dom.modalDownloads);
  }

  function renderDownloadModal() {
    const session = state.downloadSession;
    if (!session) return;

    const okCount = session.list.filter((r) => r.ok && r.path).length;
    const failCount = session.list.length - okCount;
    dom.dlModalSubtitle.textContent =
      `已下载 ${okCount} 个安装包` + (failCount > 0 ? `，失败或跳过 ${failCount} 项` : "");

    const installablePaths = session.list
      .filter((r) => r.ok && r.path && !r.isArchive && r.installStatus !== "done" && r.installStatus !== "cleaned")
      .map((r) => r.path);

    const installedPaths = session.list
      .filter((r) => r.path && r.installStatus === "done")
      .map((r) => r.path);

    dom.btnDlInstallAll.disabled = installablePaths.length === 0 || state.isInstalling;
    dom.btnDlInstallAll.textContent = state.isInstalling
      ? "正在顺序安装…"
      : `顺序全部安装 (${installablePaths.length})`;
    dom.btnDlCleanup.disabled = state.isInstalling;
    dom.btnDlCleanup.textContent =
      installedPaths.length > 0 ? `清理已安装包 (${installedPaths.length})` : "清理已安装包";

    dom.dlModalList.innerHTML = session.list
      .map((r) => {
        const item = state.itemMap.get(r.itemKey);
        const verStr =
          item && item.installed && item.available
            ? `${item.installed} → ${item.available}`
            : item && item.available
              ? item.available
              : "";

        // 3-state SHA256 badge
        let shaBadge = "";
        if (r.sha256Verified === true) {
          shaBadge = `<span class="badge badge-success">已校验 SHA256</span>`;
        } else if (r.sha256Verified === false) {
          shaBadge = `<span class="badge badge-danger">校验失败</span>`;
        } else if (r.ok && r.path) {
          shaBadge = `<span class="badge badge-amber">未提供哈希</span>`;
        } else {
          shaBadge = `<span class="badge badge-danger">下载失败</span>`;
        }

        // Install status text
        let statusLine = r.installMessage || r.message || "";
        let statusTone = "";
        if (r.installStatus === "running") {
          statusLine = r.installMessage || "正在运行安装程序…";
          statusTone = "color: var(--accent);";
        } else if (r.installStatus === "done") {
          statusLine = r.installMessage || "安装完成";
          statusTone = "color: var(--tone-success);";
        } else if (r.installStatus === "cleaned") {
          statusLine = "已清理安装包文件";
          statusTone = "color: var(--text-muted);";
        } else if (!r.ok || r.installStatus === "failed") {
          statusTone = "color: var(--tone-danger);";
        }

        const actionsHtml =
          r.ok && r.path && r.installStatus !== "cleaned"
            ? r.isArchive
              ? `<button type="button" class="btn btn-subtle btn-sm" data-dl-action="reveal" data-path="${escapeHtml(r.path)}">${ICONS.folder}<span>打开压缩包</span></button>`
              : `<button type="button" class="btn btn-subtle btn-sm" data-dl-action="install-one" data-path="${escapeHtml(r.path)}"${state.isInstalling || r.installStatus === "running" ? " disabled" : ""}>${r.installStatus === "done" ? "重新安装" : "安装"}</button>` +
                `<button type="button" class="icon-btn icon-btn-xs" data-dl-action="reveal" data-path="${escapeHtml(r.path)}" title="在资源管理器中定位">${ICONS.folder}</button>`
            : "";

        return (
          `<div class="dl-row">` +
            `<div class="dl-row-main">` +
              `<div class="dl-row-title">` +
                `<span>${escapeHtml(r.itemName)}</span>` +
                (verStr ? `<span class="mono" style="font-size:11.5px;color:var(--text-muted);font-weight:400;">${escapeHtml(verStr)}</span>` : "") +
              `</div>` +
              (r.path ? `<div class="dl-row-file">${escapeHtml(getBasename(r.path))}</div>` : "") +
              `<div class="dl-row-status">` +
                shaBadge +
                `<span style="${statusTone}">${escapeHtml(statusLine)}</span>` +
              `</div>` +
            `</div>` +
            `<div class="dl-row-actions">${actionsHtml}</div>` +
          `</div>`
        );
      })
      .join("");
  }

  // --- Modal 2: Bind GitHub Repository ---
  function openBindGitHubModal(item) {
    if (!item || isMismatchBlocked(item)) return;
    state.bindTargetKey = item.key;
    dom.bindModalSubtitle.textContent = `${item.name || item.id}（${item.id}）`;
    dom.bindRepoInput.value = item.github_repo || "";
    updateBindValidation();
    openModal(dom.modalBindGithub);
    requestAnimationFrame(() => {
      dom.bindRepoInput.focus();
      dom.bindRepoInput.select();
    });
  }

  function updateBindValidation() {
    const raw = dom.bindRepoInput.value.trim();
    if (!raw) {
      dom.bindRepoFeedback.textContent = "输入 owner/repo 或粘贴 GitHub 项目网址";
      dom.bindRepoFeedback.className = "form-feedback";
      dom.btnBindSubmit.disabled = true;
      return "";
    }
    const norm = normalizeGitHubRepoInput(raw);
    if (!norm) {
      dom.bindRepoFeedback.textContent = "格式无效（请填写如 owner/repo，且不可绑定 microsoft/winget-pkgs）";
      dom.bindRepoFeedback.className = "form-feedback is-error";
      dom.btnBindSubmit.disabled = true;
      return "";
    }
    dom.bindRepoFeedback.textContent = `已识别仓库：${norm}`;
    dom.bindRepoFeedback.className = "form-feedback is-ok";
    dom.btnBindSubmit.disabled = false;
    return norm;
  }

  // --- Modal 3: Add Portable / Standalone Watch ---
  function openStandaloneModal() {
    dom.swExeInput.value = "";
    dom.swNameInput.value = "";
    dom.swRepoInput.value = "";
    dom.swCmdInput.value = "";
    dom.swPeInfo.hidden = true;
    dom.swPeInfo.textContent = "";
    dom.swFormError.hidden = true;
    dom.swFormError.textContent = "";
    updateStandaloneRepoFeedback();
    openModal(dom.modalStandalone);
    requestAnimationFrame(() => dom.swNameInput.focus());
  }

  function updateStandaloneRepoFeedback() {
    const raw = dom.swRepoInput.value.trim();
    if (!raw) {
      dom.swRepoFeedback.textContent = "必填，用于检测新版本与匹配 Windows 安装包";
      dom.swRepoFeedback.className = "form-feedback";
      return "";
    }
    const norm = normalizeGitHubRepoInput(raw);
    if (!norm) {
      dom.swRepoFeedback.textContent = "格式无效，请填写 owner/repo 或 GitHub 链接";
      dom.swRepoFeedback.className = "form-feedback is-error";
      return "";
    }
    dom.swRepoFeedback.textContent = `已识别仓库：${norm}`;
    dom.swRepoFeedback.className = "form-feedback is-ok";
    return norm;
  }

  // -------------------------------------------------------------------------
  // Toast Notifications
  // -------------------------------------------------------------------------

  function showToast(message, tone = "info", { actionLabel = "", onAction = null, duration = 3000 } = {}) {
    if (!message) return;
    const icon =
      tone === "success"
        ? ICONS.checkCircle
        : tone === "danger"
          ? ICONS.xCircle
          : tone === "warning"
            ? ICONS.alertTriangle
            : ICONS.info;

    const el = document.createElement("div");
    el.className = `toast tone-${tone}`;
    el.innerHTML =
      `<span class="toast-icon">${icon}</span>` +
      `<span>${escapeHtml(message)}</span>` +
      (actionLabel ? `<button type="button" class="toast-action">${escapeHtml(actionLabel)}</button>` : "");

    if (actionLabel && typeof onAction === "function") {
      const btn = el.querySelector(".toast-action");
      if (btn) {
        btn.addEventListener("click", () => {
          el.remove();
          onAction();
        });
      }
    }

    dom.toastContainer.appendChild(el);
    while (dom.toastContainer.children.length > 4) {
      dom.toastContainer.removeChild(dom.toastContainer.firstChild);
    }

    setTimeout(() => {
      el.classList.add("is-leaving");
      setTimeout(() => el.remove(), 180);
    }, duration);
  }

  // -------------------------------------------------------------------------
  // User Actions & Commands
  // -------------------------------------------------------------------------

  async function startScan() {
    if (state.isScanning || state.isExecuting) return;
    state.isScanning = true;
    state.warningDismissed = false;
    state.progress = {
      visible: true,
      indeterminate: true,
      fraction: 0,
      text: "正在扫描本机软件…",
    };
    renderTopbar();
    renderStatusbar();
    if (state.items.length === 0) renderList();

    const res = await callApi("start_scan");
    if (!res || !res.started) {
      state.isScanning = false;
      state.progress.visible = false;
      renderTopbar();
      renderStatusbar();
    }
  }

  async function cancelCurrentTask() {
    await callApi("cancel_task");
    appendLog("已请求取消当前任务…", { level: "warn" });
  }

  async function setGlobalMethod(method) {
    closePopover();
    const res = await callApi("set_global_update_method", method);
    if (res && res.ok) {
      if (res.settings) state.settings = { ...state.settings, ...res.settings };
      if (Array.isArray(res.items)) syncItems(res.items);
      const info = getMethodInfo(method);
      showToast(`全局默认更新方式已设为「${info.label}」`, "success");
      if (state.selectedKey) {
        scheduleInspectorFetch(state.itemMap.get(state.selectedKey));
      }
      renderAll();
    }
  }

  async function setPackageMethod(key, method) {
    closePopover();
    const res = await callApi("set_package_update_method", key, method);
    if (res && res.ok) {
      if (res.settings) state.settings = { ...state.settings, ...res.settings };
      if (res.item) upsertSingleItem(res.item);
      const item = state.itemMap.get(key);
      const pkgName = item ? item.name || item.id : "";
      if (!method) {
        showToast(`已恢复 ${pkgName} 为全局默认更新方式`, "info");
      } else {
        showToast(`已将 ${pkgName} 切换为「${getMethodInfo(method).label}」`, "success");
      }
      if (state.selectedKey === key && item) {
        scheduleInspectorFetch(item);
      }
      renderAll();
    }
  }

  async function executeUpdates(keys, methodOverride = "") {
    if (!Array.isArray(keys) || keys.length === 0) return;
    if (state.isScanning || state.isExecuting) {
      showToast("当前已有任务正在运行，请等待完成或取消", "warning");
      return;
    }

    state.isExecuting = true;
    state.logState = "running";
    state.progress = {
      visible: true,
      indeterminate: true,
      fraction: 0,
      text: methodOverride === "download" ? "正在准备下载安装包…" : "正在执行更新任务…",
    };
    setLogDrawerOpen(true);
    appendLog(
      methodOverride === "download"
        ? `开始批量下载 ${keys.length} 项安装包…`
        : `开始执行 ${keys.length} 项软件更新…`,
      { level: "info" }
    );
    renderTopbar();
    renderList();
    renderInspector();
    renderStatusbar();

    const res = await callApi("execute_updates", keys, methodOverride || "");
    if (!res || !res.started) {
      state.isExecuting = false;
      state.logState = "error";
      state.progress.visible = false;
      if (res && res.error) {
        appendLog(res.error, { level: "error" });
        showToast(res.error, "danger");
      }
      renderAll();
    }
  }

  async function handleRowPrimaryAction(item, actKind) {
    if (!item) return;
    selectItem(item.key);
    switch (actKind) {
      case "execute":
        await executeUpdates([item.key], "");
        break;
      case "copy_cmd": {
        const cmd = Array.isArray(item.upgrade_command) ? item.upgrade_command.join(" ") : "";
        if (cmd) {
          await copyToClipboard(cmd, "已复制终端命令，请在终端中确认执行");
        }
        break;
      }
      case "open_release":
        if (isSafeHttpUrl(item.release_url)) {
          await openExternalUrl(item.release_url);
        }
        break;
      case "open_store":
        await callApi("open_store_updates");
        showToast("正在打开微软商店更新页面", "info");
        break;
      case "unignore":
        await unignoreItem(item.key);
        break;
      case "inspect":
      default:
        break;
    }
  }

  async function ignoreVersion(key) {
    const res = await callApi("ignore_version", key);
    if (res && res.ok) {
      if (Array.isArray(res.items)) syncItems(res.items);
      showToast("已跳过此版本更新提醒", "info");
      renderAll();
    }
  }

  async function ignoreForever(key) {
    const res = await callApi("ignore_forever", key);
    if (res && res.ok) {
      if (Array.isArray(res.items)) syncItems(res.items);
      showToast("已永久忽略该软件更新", "info");
      renderAll();
    }
  }

  async function unignoreItem(key) {
    const res = await callApi("unignore", key);
    if (res && res.ok) {
      if (Array.isArray(res.items)) syncItems(res.items);
      showToast("已恢复更新提醒", "success");
      renderAll();
    }
  }

  async function updateTheme(theme) {
    closePopover();
    const res = await callApi("update_settings", { theme });
    if (res && res.ok) {
      if (res.settings) state.settings = { ...state.settings, ...res.settings };
      if (typeof res.effective_dark === "boolean") {
        applyTheme(res.effective_dark);
      } else if (theme === "dark") {
        applyTheme(true);
      } else if (theme === "light") {
        applyTheme(false);
      } else {
        applyTheme(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
      }
    }
  }

  async function toggleShowNoise() {
    closePopover();
    const nextVal = !state.settings.show_noise;
    const res = await callApi("update_settings", { show_noise: nextVal });
    if (res && res.ok) {
      if (res.settings) state.settings = { ...state.settings, ...res.settings };
      else state.settings.show_noise = nextVal;
      if (!state.settings.show_noise && state.categoryFilter === "system") {
        state.categoryFilter = "all";
      }
      renderAll();
    }
  }

  function selectItem(key) {
    if (state.selectedKey === key) return;
    state.selectedKey = key;
    const item = key ? state.itemMap.get(key) : null;
    renderList();
    if (item) {
      scheduleInspectorFetch(item);
    }
    renderInspector();
  }

  function toggleRowCheck(key) {
    const item = state.itemMap.get(key);
    if (!item || !isItemSelectable(item)) return;
    if (state.checkedKeys.has(key)) {
      state.checkedKeys.delete(key);
    } else {
      state.checkedKeys.add(key);
    }
    renderTopbar();
    renderList();
  }

  function toggleSelectAllVisible() {
    const visible = getVisibleItems();
    const autoKeys = visible.filter(isItemAutoSelectable).map((it) => it.key);
    if (autoKeys.length === 0) return;
    const allChecked = autoKeys.every((k) => state.checkedKeys.has(k));
    if (allChecked) {
      for (const k of autoKeys) state.checkedKeys.delete(k);
    } else {
      for (const k of autoKeys) state.checkedKeys.add(k);
    }
    renderTopbar();
    renderList();
  }

  // -------------------------------------------------------------------------
  // Backend Push Event Receiver (`window.__sofcEmit`)
  // -------------------------------------------------------------------------

  function handleBackendEvent(ev) {
    if (!ev || typeof ev !== "object") return;

    switch (ev.type) {
      case "scan_progress": {
        state.isScanning = true;
        const frac = typeof ev.fraction === "number" ? ev.fraction : null;
        state.progress = {
          visible: true,
          indeterminate: frac === null,
          fraction: frac === null ? 0 : frac,
          text: ev.message || "正在检测更新…",
        };
        renderTopbar();
        renderStatusbar();
        break;
      }

      case "scan_partial": {
        if (Array.isArray(ev.items)) {
          syncItems(ev.items);
          renderTopbar();
          renderList();
          renderStatusbar();
        }
        break;
      }

      case "scan_done": {
        state.isScanning = false;
        state.progress.visible = false;
        if (Array.isArray(ev.items)) {
          syncItems(ev.items);
        }
        if (ev.scanned_at) state.scannedAt = ev.scanned_at;
        state.warnings = Array.isArray(ev.warnings) ? ev.warnings : [];
        state.watchError = ev.watch_error || "";
        // Invalidate caches on fresh scan so release notes reflect new available versions
        state.notesCache.clear();
        state.assetCache.clear();
        if (state.selectedKey) {
          scheduleInspectorFetch(state.itemMap.get(state.selectedKey));
        }
        renderAll();
        if (ev.cancelled) {
          showToast("已取消本次软件检测", "info");
        }
        break;
      }

      case "action_event": {
        const msg = ev.message || "";
        let level = ev.level || "";
        if (!level) {
          if (ev.error || ev.status === "failed" || ev.ok === false) level = "error";
          else if (ev.status === "success" || ev.ok === true) level = "success";
          else if (ev.status === "cancelled") level = "warn";
          else if (ev.status === "log") level = "dim";
          else level = "info";
        }
        if (msg) {
          appendLog(msg, { level, itemName: ev.item_name || "" });
        }

        const prog = ev.progress ?? ev.progress_done ?? 0;
        const total = ev.total ?? ev.progress_total ?? 0;
        if (total > 0) {
          const frac = Math.max(0, Math.min(1, prog / total));
          state.progress = {
            visible: true,
            indeterminate: false,
            fraction: frac,
            text: ev.item_name ? `${ev.item_name} · ${Math.round(frac * 100)}%` : msg,
          };
        } else if (msg) {
          state.progress = {
            visible: true,
            indeterminate: true,
            fraction: 0,
            text: ev.item_name ? `${ev.item_name}：${msg}` : msg,
          };
        }
        renderStatusbar();
        break;
      }

      case "action_done": {
        state.isExecuting = false;
        state.progress.visible = false;
        const results = Array.isArray(ev.results) ? ev.results : [];
        const okCount = results.filter((r) => r.ok).length;
        const total = results.length;

        if (ev.cancelled) {
          state.logState = "idle";
          appendLog(`操作已取消（已完成 ${okCount}/${total}）`, { level: "warn" });
          showToast("已取消剩余更新任务", "warning");
        } else {
          state.logState = okCount === total ? "success" : "error";
          appendLog(`批处理结束：成功 ${okCount}/${total}`, {
            level: okCount === total ? "success" : "warn",
          });
        }

        // Open Download/Install Manager when download results need user install or zip reveal
        const downloadableResults = results.filter((r) => {
          const path = r.output_path || r.downloaded_path || "";
          if (ev.mode === "download" || r.method === "download") return true;
          if (path && r.installer_kind === "zip") return true;
          if (path && r.method !== "github_asset") return true;
          if (path && !r.ok) return true;
          return false;
        });

        if (downloadableResults.length > 0) {
          openDownloadModal(downloadableResults);
        } else if (!ev.cancelled && total > 0) {
          showToast(
            okCount === total
              ? `更新完成：成功 ${okCount}/${total}`
              : `更新结束：成功 ${okCount}/${total}，请查看执行日志`,
            okCount === total ? "success" : "warning",
            {
              actionLabel: "重新检测",
              onAction: () => startScan(),
              duration: 4500,
            }
          );
        }

        renderTopbar();
        renderList();
        renderInspector();
        renderStatusbar();
        break;
      }

      case "install_progress": {
        const path = ev.path || "";
        const st = String(ev.status || "").toLowerCase();
        const msg = ev.message || "";
        const isDoneFlag = Boolean(ev.done);

        if (msg) {
          const lvl =
            st === "failed" || st === "error"
              ? "error"
              : st === "success" || st === "done"
                ? "success"
                : st === "cancelled"
                  ? "warn"
                  : "info";
          appendLog(msg, { level: lvl, itemName: path ? getBasename(path) : "安装器" });
        }

        if (state.downloadSession && path) {
          const row = state.downloadSession.rows.get(path.toLowerCase());
          if (row) {
            if (st === "running" || st === "installing" || st === "started") {
              row.installStatus = "running";
            } else if (st === "success" || st === "done") {
              row.installStatus = "done";
            } else if (st === "failed" || st === "error" || st === "cancelled") {
              row.installStatus = "failed";
            }
            if (msg) row.installMessage = msg;
          }
        }

        if (isDoneFlag) {
          state.isInstalling = false;
          state.progress.visible = false;
          if (state.downloadSession) {
            const anyRunning = state.downloadSession.list.some((r) => r.installStatus === "running");
            if (!anyRunning) state.logState = "success";
          }
        } else {
          state.isInstalling = true;
          state.progress = {
            visible: true,
            indeterminate: true,
            fraction: 0,
            text: msg || "正在安装…",
          };
        }

        if (state.downloadSession && !dom.modalDownloads.hidden) {
          renderDownloadModal();
        }
        renderStatusbar();
        break;
      }

      default:
        break;
    }
  }

  // Expose immediately so Python can emit as soon as bridge attaches
  window.__sofcEmit = handleBackendEvent;

  // -------------------------------------------------------------------------
  // Event Wiring & Keyboard Navigation
  // -------------------------------------------------------------------------

  function bindDomEvents() {
    // Tabs
    for (const btn of dom.tabBtns) {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        if (!tab || tab === state.activeTab) return;
        state.activeTab = tab;
        renderTopbar();
        renderList();
      });
    }

    // Search input
    dom.searchInput.addEventListener("input", () => {
      state.searchQuery = dom.searchInput.value;
      const hasVal = state.searchQuery.length > 0;
      dom.searchBox.classList.toggle("has-value", hasVal);
      dom.searchClear.hidden = !hasVal;
      renderList();
    });

    dom.searchClear.addEventListener("click", () => {
      dom.searchInput.value = "";
      state.searchQuery = "";
      dom.searchBox.classList.remove("has-value");
      dom.searchClear.hidden = true;
      dom.searchInput.focus();
      renderList();
    });

    // Topbar dropdown triggers
    dom.btnCategory.addEventListener("click", (e) => {
      e.stopPropagation();
      openCategoryMenu(dom.btnCategory);
    });

    dom.btnGlobalMethod.addEventListener("click", (e) => {
      e.stopPropagation();
      openGlobalMethodMenu(dom.btnGlobalMethod);
    });

    dom.btnMoreMenu.addEventListener("click", (e) => {
      e.stopPropagation();
      openMoreActionsMenu(dom.btnMoreMenu);
    });

    // Scan / Cancel button
    dom.btnScan.addEventListener("click", () => {
      if (state.isScanning || state.isExecuting) {
        cancelCurrentTask();
      } else {
        startScan();
      }
    });

    // Primary Split CTA: One-click update
    dom.btnUpdatePrimary.addEventListener("click", () => {
      const keys = Array.from(state.checkedKeys);
      if (keys.length > 0) executeUpdates(keys, "");
    });

    // Warning banner close
    dom.warningBannerClose.addEventListener("click", () => {
      state.warningDismissed = true;
      dom.warningBanner.hidden = true;
    });

    // Select-All tri-state checkbox
    dom.selectAllBtn.addEventListener("click", () => toggleSelectAllVisible());

    // Sortable list headers
    for (const head of dom.sortHeads) {
      head.addEventListener("click", () => {
        const field = head.dataset.sort;
        if (state.sortField === field) {
          if (state.sortDir === "asc") {
            state.sortDir = "desc";
          } else {
            state.sortField = null;
            state.sortDir = "asc";
          }
        } else {
          state.sortField = field;
          state.sortDir = "asc";
        }
        renderList();
      });
    }

    // List body click delegation
    dom.listBody.addEventListener("click", (e) => {
      const actionEl = e.target.closest("[data-action]");
      if (actionEl) {
        e.stopPropagation();
        const act = actionEl.dataset.action;
        const key = actionEl.dataset.key;
        const item = state.itemMap.get(key);
        if (act === "toggle-check") {
          toggleRowCheck(key);
          return;
        }
        if (act === "open-method-menu") {
          openPackageMethodMenu(item, actionEl);
          return;
        }
        if (act === "row-primary") {
          handleRowPrimaryAction(item, actionEl.dataset.actKind);
          return;
        }
        if (act === "open-row-menu") {
          openRowContextMenu(item, { anchorEl: actionEl });
          return;
        }
      }

      const rowEl = e.target.closest(".pkg-row");
      if (rowEl && rowEl.dataset.key) {
        selectItem(rowEl.dataset.key);
      }
    });

    // List empty state action buttons
    dom.listEmpty.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-empty-action]");
      if (!btn) return;
      const act = btn.dataset.emptyAction;
      if (act === "reset-filters") {
        state.searchQuery = "";
        state.categoryFilter = "all";
        dom.searchInput.value = "";
        dom.searchBox.classList.remove("has-value");
        dom.searchClear.hidden = true;
        renderTopbar();
        renderList();
      } else if (act === "view-all") {
        state.activeTab = "all";
        renderTopbar();
        renderList();
      } else if (act === "rescan") {
        startScan();
      }
    });

    // Global right-click handling: suppress default WebView2 menu, show custom menu on rows
    document.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const rowEl = e.target.closest(".pkg-row");
      if (rowEl && rowEl.dataset.key) {
        const item = state.itemMap.get(rowEl.dataset.key);
        selectItem(rowEl.dataset.key);
        openRowContextMenu(item, { x: e.clientX, y: e.clientY });
      }
    });

    // Inspector click delegation
    dom.inspectorContent.addEventListener("click", async (e) => {
      // Overview stat tile quick switch
      const tabTile = e.target.closest("[data-overview-tab]");
      if (tabTile) {
        state.activeTab = tabTile.dataset.overviewTab;
        renderTopbar();
        renderList();
        return;
      }

      // Markdown external links & external URL buttons
      const extEl = e.target.closest("[data-external-url]");
      if (extEl) {
        e.preventDefault();
        await openExternalUrl(extEl.dataset.externalUrl);
        return;
      }

      // Markdown fenced code copy button
      const copyCodeBtn = e.target.closest(".md-copy-code");
      if (copyCodeBtn) {
        await copyToClipboard(copyCodeBtn.dataset.copyText || "", "已复制代码片段");
        return;
      }

      // Inspector controls
      const btn = e.target.closest("[data-inspector-action]");
      if (!btn || !state.selectedKey) return;
      const item = state.itemMap.get(state.selectedKey);
      if (!item) return;

      const act = btn.dataset.inspectorAction;
      if (act === "open-method-menu") {
        e.stopPropagation();
        openPackageMethodMenu(item, btn);
      } else if (act === "reset-method") {
        await setPackageMethod(item.key, "");
      } else if (act === "copy-id") {
        await copyToClipboard(item.id, `已复制 ID：${item.id}`);
      } else if (act === "copy-cmd") {
        const cmd = Array.isArray(item.upgrade_command) ? item.upgrade_command.join(" ") : "";
        if (cmd) await copyToClipboard(cmd, "已复制升级命令");
      } else if (act === "execute-single") {
        await executeUpdates([item.key], "");
      } else if (act === "open-release") {
        await openExternalUrl(item.release_url);
      } else if (act === "open-store") {
        await callApi("open_store_updates");
        showToast("正在打开微软商店更新页面", "info");
      } else if (act === "ignore-version") {
        await ignoreVersion(item.key);
      } else if (act === "ignore-forever") {
        await ignoreForever(item.key);
      } else if (act === "unignore") {
        await unignoreItem(item.key);
      } else if (act === "bind-github") {
        openBindGitHubModal(item);
      }
    });

    // Popover menu click delegation
    dom.popoverLayer.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-pop-action]");
      if (!btn || btn.disabled) return;
      e.stopPropagation();
      const act = btn.dataset.popAction;
      const val = btn.dataset.val || "";
      const key = btn.dataset.key || "";
      const item = key ? state.itemMap.get(key) : null;

      switch (act) {
        case "set-category":
          state.categoryFilter = val || "all";
          closePopover();
          renderTopbar();
          renderList();
          break;
        case "set-global-method":
          await setGlobalMethod(val);
          break;
        case "set-pkg-method":
          await setPackageMethod(key, val);
          break;
        case "batch-download":
          closePopover();
          await executeUpdates(Array.from(state.checkedKeys), "download");
          break;
        case "open-store":
          closePopover();
          await callApi("open_store_updates");
          showToast("正在打开微软商店更新页面", "info");
          break;
        case "add-standalone":
          openStandaloneModal();
          break;
        case "toggle-noise":
          await toggleShowNoise();
          break;
        case "set-theme":
          await updateTheme(val);
          break;
        case "ctx-ignore-ver":
          closePopover();
          await ignoreVersion(key);
          break;
        case "ctx-ignore-forever":
          closePopover();
          await ignoreForever(key);
          break;
        case "ctx-unignore":
          closePopover();
          await unignoreItem(key);
          break;
        case "ctx-bind-github":
          closePopover();
          openBindGitHubModal(item);
          break;
        case "ctx-open-release":
          closePopover();
          if (item && isSafeHttpUrl(item.release_url)) {
            await openExternalUrl(item.release_url);
          }
          break;
        case "ctx-copy-info":
          closePopover();
          if (item) {
            await copyToClipboard(`${item.name} (${item.id})`, "已复制软件名称与 ID");
          }
          break;
        case "ctx-copy-cmd":
          closePopover();
          if (item && Array.isArray(item.upgrade_command)) {
            await copyToClipboard(item.upgrade_command.join(" "), "已复制升级命令");
          }
          break;
        default:
          closePopover();
          break;
      }
    });

    // Close popover when clicking outside or resizing window
    document.addEventListener("click", (e) => {
      if (!dom.popoverLayer.hidden && !dom.popoverLayer.contains(e.target)) {
        closePopover();
      }
    });
    window.addEventListener("resize", () => closePopover());

    // Log drawer controls
    dom.btnLogToggle.addEventListener("click", () => setLogDrawerOpen(!state.logOpen));
    dom.btnLogClose.addEventListener("click", () => setLogDrawerOpen(false));
    dom.btnLogClear.addEventListener("click", () => clearLogs());
    dom.btnLogCopy.addEventListener("click", async () => {
      if (state.logs.length === 0) {
        showToast("当前没有可复制的日志", "info");
        return;
      }
      const text = state.logs
        .map((l) => `${l.time} ${l.itemName ? `[${l.itemName}] ` : ""}${l.message}`)
        .join("\n");
      await copyToClipboard(text, "已复制全部执行日志");
    });

    // Modal close buttons & backdrop click
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = document.getElementById(btn.dataset.closeModal);
        if (target) target.hidden = true;
      });
    });

    [dom.modalDownloads, dom.modalBindGithub, dom.modalStandalone].forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.hidden = true;
      });
    });

    // Modal 1: Download Manager actions
    dom.dlModalList.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-dl-action]");
      if (!btn || btn.disabled) return;
      const act = btn.dataset.dlAction;
      const path = btn.dataset.path || "";
      if (!path) return;

      if (act === "reveal") {
        await callApi("reveal_file", path);
      } else if (act === "install-one") {
        state.isInstalling = true;
        renderDownloadModal();
        const res = await callApi("install_downloaded", [path], false);
        if (!res || !res.started) {
          state.isInstalling = false;
          renderDownloadModal();
        }
      }
    });

    dom.btnDlInstallAll.addEventListener("click", async () => {
      if (!state.downloadSession || state.isInstalling) return;
      const paths = state.downloadSession.list
        .filter(
          (r) =>
            r.ok &&
            r.path &&
            !r.isArchive &&
            r.installStatus !== "done" &&
            r.installStatus !== "cleaned"
        )
        .map((r) => r.path);
      if (paths.length === 0) return;

      state.isInstalling = true;
      renderDownloadModal();
      const res = await callApi("install_downloaded", paths, true);
      if (!res || !res.started) {
        state.isInstalling = false;
        renderDownloadModal();
      }
    });

    dom.btnDlCleanup.addEventListener("click", async () => {
      if (!state.downloadSession) return;
      const installed = state.downloadSession.list
        .filter((r) => r.path && r.installStatus === "done")
        .map((r) => r.path);
      const targets =
        installed.length > 0
          ? installed
          : state.downloadSession.list
              .filter((r) => r.ok && r.path && r.installStatus !== "cleaned")
              .map((r) => r.path);

      if (installed.length === 0) {
        showToast("尚未完成安装任何包；完成安装后再清理可避免误删", "info");
        return;
      }

      const res = await callApi("cleanup_downloaded", targets);
      if (res) {
        if (res.removed > 0) {
          for (const p of targets) {
            const row = state.downloadSession.rows.get(p.toLowerCase());
            if (row) row.installStatus = "cleaned";
          }
          renderDownloadModal();
        }
        showToast(res.message || `已清理 ${res.removed || 0} 个安装包`, res.failed > 0 ? "warning" : "success");
      }
    });

    dom.btnDlOpenDir.addEventListener("click", () => callApi("open_downloads_dir"));

    dom.btnDlRescan.addEventListener("click", () => {
      dom.modalDownloads.hidden = true;
      startScan();
    });

    // Modal 2: Bind GitHub form
    dom.bindRepoInput.addEventListener("input", () => updateBindValidation());
    dom.formBindGithub.addEventListener("submit", async (e) => {
      e.preventDefault();
      const norm = updateBindValidation();
      if (!norm || !state.bindTargetKey) return;
      dom.btnBindSubmit.disabled = true;
      const res = await callApi("bind_github_repo", state.bindTargetKey, norm);
      dom.btnBindSubmit.disabled = false;
      if (res && res.ok) {
        if (res.item) upsertSingleItem(res.item);
        state.notesCache.delete(state.bindTargetKey);
        state.assetCache.delete(state.bindTargetKey);
        dom.modalBindGithub.hidden = true;
        showToast(`已关联仓库 ${res.repo || norm}`, "success");
        if (state.selectedKey === state.bindTargetKey) {
          scheduleInspectorFetch(state.itemMap.get(state.selectedKey));
        }
        renderAll();
      } else {
        dom.bindRepoFeedback.textContent = (res && res.error) || "保存失败，请检查仓库格式";
        dom.bindRepoFeedback.className = "form-feedback is-error";
      }
    });

    // Modal 3: Standalone Watch form
    dom.swRepoInput.addEventListener("input", () => updateStandaloneRepoFeedback());
    dom.btnPickExe.addEventListener("click", async () => {
      dom.btnPickExe.disabled = true;
      const res = await callApi("pick_executable_file");
      dom.btnPickExe.disabled = false;
      if (res && res.ok && res.path) {
        dom.swExeInput.value = res.path;
        if (!dom.swNameInput.value.trim()) {
          const stem = getBasename(res.path).replace(/\.exe$/i, "");
          dom.swNameInput.value = stem;
        }
        const metaParts = [];
        if (res.version) metaParts.push(`识别到 PE 版本：${res.version}`);
        if (res.company) metaParts.push(`发布者：${res.company}`);
        if (metaParts.length > 0) {
          dom.swPeInfo.textContent = metaParts.join(" · ");
          dom.swPeInfo.hidden = false;
        } else {
          dom.swPeInfo.textContent = "未能读取文件 PE 版本信息，可补充填写下方版本检测命令";
          dom.swPeInfo.hidden = false;
        }
      }
    });

    dom.formStandalone.addEventListener("submit", async (e) => {
      e.preventDefault();
      dom.swFormError.hidden = true;
      const name = dom.swNameInput.value.trim();
      const exePath = dom.swExeInput.value.trim();
      const repo = updateStandaloneRepoFeedback();
      const versionCmd = dom.swCmdInput.value.trim();

      if (!name) {
        dom.swFormError.textContent = "请填写软件名称";
        dom.swFormError.hidden = false;
        dom.swNameInput.focus();
        return;
      }
      if (!exePath) {
        dom.swFormError.textContent = "请选择或填写可执行文件（.exe）路径";
        dom.swFormError.hidden = false;
        dom.swExeInput.focus();
        return;
      }
      if (!repo) {
        dom.swFormError.textContent = "请填写有效的 GitHub 仓库（owner/repo）";
        dom.swFormError.hidden = false;
        dom.swRepoInput.focus();
        return;
      }

      dom.btnStandaloneSubmit.disabled = true;
      const res = await callApi("add_standalone_watch", name, exePath, repo, versionCmd);
      dom.btnStandaloneSubmit.disabled = false;
      if (res && res.ok) {
        dom.modalStandalone.hidden = true;
        showToast(`已添加便携监控「${name}」，正在重新检测…`, "success");
        startScan();
      } else {
        dom.swFormError.textContent = (res && res.error) || "添加失败，请检查输入信息";
        dom.swFormError.hidden = false;
      }
    });

    // Resizable Splitter (pointer capture, double-click resets to 66%)
    let dragging = false;
    dom.splitter.addEventListener("pointerdown", (e) => {
      dragging = true;
      dom.splitter.classList.add("is-dragging");
      document.body.classList.add("is-resizing");
      dom.splitter.setPointerCapture(e.pointerId);
    });

    dom.splitter.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const rect = dom.workspace.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = (e.clientX - rect.left) / rect.width;
      applyPaneRatio(ratio);
    });

    const endDrag = (e) => {
      if (!dragging) return;
      dragging = false;
      dom.splitter.classList.remove("is-dragging");
      document.body.classList.remove("is-resizing");
      try {
        dom.splitter.releasePointerCapture(e.pointerId);
      } catch {
        // ignore
      }
      callApi("update_settings", { pane_ratio: Number(state.settings.pane_ratio.toFixed(4)) });
    };

    dom.splitter.addEventListener("pointerup", endDrag);
    dom.splitter.addEventListener("pointercancel", endDrag);
    dom.splitter.addEventListener("dblclick", () => {
      applyPaneRatio(0.66);
      callApi("update_settings", { pane_ratio: 0.66 });
    });

    // Block accidental drag-and-drop file navigation in WebView2
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", (e) => e.preventDefault());

    // Keyboard Shortcuts
    document.addEventListener("keydown", (e) => {
      const tag = (e.target && e.target.tagName) || "";
      const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      const modalOpen =
        !dom.modalDownloads.hidden ||
        !dom.modalBindGithub.hidden ||
        !dom.modalStandalone.hidden;

      // Ctrl+F -> Focus search box
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") {
        e.preventDefault();
        if (!modalOpen) {
          dom.searchInput.focus();
          dom.searchInput.select();
        }
        return;
      }

      // F5 or Ctrl+R -> Rescan (never reload WebView)
      if (e.key === "F5" || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "r")) {
        e.preventDefault();
        if (!modalOpen && !state.isScanning && !state.isExecuting) {
          startScan();
        }
        return;
      }

      // Escape -> Close popover -> modal -> blur search
      if (e.key === "Escape") {
        if (!dom.popoverLayer.hidden) {
          e.preventDefault();
          closePopover();
        } else if (modalOpen) {
          e.preventDefault();
          closeAllModals();
        } else if (document.activeElement === dom.searchInput) {
          dom.searchInput.blur();
        }
        return;
      }

      if (inInput || modalOpen) return;

      // Up / Down navigation in visible software list
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        const visible = getVisibleItems();
        if (visible.length === 0) return;
        e.preventDefault();
        const curIdx = visible.findIndex((it) => it.key === state.selectedKey);
        let nextIdx;
        if (curIdx < 0) {
          nextIdx = e.key === "ArrowDown" ? 0 : visible.length - 1;
        } else {
          nextIdx =
            e.key === "ArrowDown"
              ? Math.min(visible.length - 1, curIdx + 1)
              : Math.max(0, curIdx - 1);
        }
        const nextItem = visible[nextIdx];
        if (nextItem) {
          selectItem(nextItem.key);
          const rowEl = dom.listBody.querySelector(
            `.pkg-row[data-key="${CSS.escape(nextItem.key)}"]`
          );
          if (rowEl) rowEl.scrollIntoView({ block: "nearest" });
        }
        return;
      }

      // Space -> Toggle check on selected row
      if (e.key === " " && state.selectedKey && tag !== "BUTTON") {
        e.preventDefault();
        toggleRowCheck(state.selectedKey);
      }
    });

    // Live OS theme change listener when theme === 'auto'
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      mq.addEventListener("change", (ev) => {
        state.systemDark = ev.matches;
        if ((state.settings.theme || "auto") === "auto") {
          applyTheme(ev.matches);
        }
      });
    }
  }

  // -------------------------------------------------------------------------
  // Initialization & PyWebView Bridge Handshake
  // -------------------------------------------------------------------------

  function cacheDom() {
    dom.tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
    dom.countUpdatable = document.getElementById("count-updatable");
    dom.countAll = document.getElementById("count-all");
    dom.countReview = document.getElementById("count-review");
    dom.countIgnored = document.getElementById("count-ignored");

    dom.searchBox = document.getElementById("search-box");
    dom.searchInput = document.getElementById("search-input");
    dom.searchClear = document.getElementById("search-clear");

    dom.btnCategory = document.getElementById("btn-category");
    dom.categoryLabel = document.getElementById("category-label");
    dom.btnGlobalMethod = document.getElementById("btn-global-method");
    dom.globalMethodIcon = document.getElementById("global-method-icon");
    dom.globalMethodLabel = document.getElementById("global-method-label");

    dom.btnScan = document.getElementById("btn-scan");
    dom.btnScanIcon = document.getElementById("btn-scan-icon");
    dom.btnScanLabel = document.getElementById("btn-scan-label");
    dom.btnUpdatePrimary = document.getElementById("btn-update-primary");
    dom.btnUpdateLabel = document.getElementById("btn-update-label");
    dom.btnMoreMenu = document.getElementById("btn-more-menu");

    dom.warningBanner = document.getElementById("warning-banner");
    dom.warningBannerText = document.getElementById("warning-banner-text");
    dom.warningBannerClose = document.getElementById("warning-banner-close");

    dom.workspace = document.getElementById("workspace");
    dom.splitter = document.getElementById("pane-splitter");
    dom.selectAllBtn = document.getElementById("select-all-btn");
    dom.sortHeads = Array.from(document.querySelectorAll(".col-head.sortable"));
    dom.listBody = document.getElementById("list-body");
    dom.listEmpty = document.getElementById("list-empty");
    dom.inspectorContent = document.getElementById("inspector-content");

    dom.logDrawer = document.getElementById("log-drawer");
    dom.logStatusDot = document.getElementById("log-status-dot");
    dom.logCountBadge = document.getElementById("log-count-badge");
    dom.logBody = document.getElementById("log-body");
    dom.btnLogCopy = document.getElementById("btn-log-copy");
    dom.btnLogClear = document.getElementById("btn-log-clear");
    dom.btnLogClose = document.getElementById("btn-log-close");

    dom.statusSummary = document.getElementById("status-summary");
    dom.progressWrap = document.getElementById("progress-wrap");
    dom.progressTrack = document.getElementById("progress-track");
    dom.progressFill = document.getElementById("progress-fill");
    dom.progressLabel = document.getElementById("progress-label");
    dom.btnLogToggle = document.getElementById("btn-log-toggle");
    dom.statusPulseDot = document.getElementById("status-pulse-dot");
    dom.logUnreadBadge = document.getElementById("log-unread-badge");

    dom.popoverLayer = document.getElementById("popover-layer");

    // Modals
    dom.modalDownloads = document.getElementById("modal-downloads");
    dom.dlModalSubtitle = document.getElementById("dl-modal-subtitle");
    dom.dlModalList = document.getElementById("dl-modal-list");
    dom.btnDlInstallAll = document.getElementById("btn-dl-install-all");
    dom.btnDlCleanup = document.getElementById("btn-dl-cleanup");
    dom.btnDlOpenDir = document.getElementById("btn-dl-open-dir");
    dom.btnDlRescan = document.getElementById("btn-dl-rescan");

    dom.modalBindGithub = document.getElementById("modal-bind-github");
    dom.bindModalSubtitle = document.getElementById("bind-modal-subtitle");
    dom.formBindGithub = document.getElementById("form-bind-github");
    dom.bindRepoInput = document.getElementById("bind-repo-input");
    dom.bindRepoFeedback = document.getElementById("bind-repo-feedback");
    dom.btnBindSubmit = document.getElementById("btn-bind-submit");

    dom.modalStandalone = document.getElementById("modal-standalone");
    dom.formStandalone = document.getElementById("form-standalone");
    dom.swExeInput = document.getElementById("sw-exe-input");
    dom.btnPickExe = document.getElementById("btn-pick-exe");
    dom.swPeInfo = document.getElementById("sw-pe-info");
    dom.swNameInput = document.getElementById("sw-name-input");
    dom.swRepoInput = document.getElementById("sw-repo-input");
    dom.swRepoFeedback = document.getElementById("sw-repo-feedback");
    dom.swCmdInput = document.getElementById("sw-cmd-input");
    dom.swFormError = document.getElementById("sw-form-error");
    dom.btnStandaloneSubmit = document.getElementById("btn-standalone-submit");

    dom.toastContainer = document.getElementById("toast-container");
  }

  async function initFromBridge() {
    if (state.bridgeReady) return;
    if (!window.pywebview || !window.pywebview.api) return;
    state.bridgeReady = true;

    const init = await callApi("get_initial_state");
    if (init && typeof init === "object") {
      if (init.method_meta && typeof init.method_meta === "object") {
        state.methodMeta = { ...DEFAULT_METHOD_META };
        for (const [k, v] of Object.entries(init.method_meta)) {
          state.methodMeta[k] = { ...(DEFAULT_METHOD_META[k] || {}), ...v };
        }
      }
      if (init.settings && typeof init.settings === "object") {
        state.settings = { ...state.settings, ...init.settings };
      }
      state.systemDark = Boolean(init.system_dark);
      if (typeof init.effective_dark === "boolean") {
        applyTheme(init.effective_dark);
      }
      if (state.settings.pane_ratio) {
        applyPaneRatio(state.settings.pane_ratio);
      }
      if (init.scanned_at) state.scannedAt = init.scanned_at;
      state.warnings = Array.isArray(init.warnings) ? init.warnings : [];
      state.watchError = init.watch_error || "";
      if (Array.isArray(init.items)) {
        syncItems(init.items);
      }
    }

    renderAll();

    // Auto-refresh on start if enabled in settings (matches desktop ergonomics)
    if (state.settings.auto_refresh_on_start !== false) {
      setTimeout(() => {
        if (!state.isScanning && !state.isExecuting) {
          startScan();
        }
      }, 160);
    }
  }

  function bootstrap() {
    cacheDom();
    bindDomEvents();
    renderAll();

    // Support both pywebviewready event timing and already-ready window.pywebview.api
    window.addEventListener("pywebviewready", () => {
      initFromBridge();
    });
    if (window.pywebview && window.pywebview.api) {
      initFromBridge();
    }

    // Periodically refresh relative scan timestamp in statusbar
    setInterval(() => {
      if (state.scannedAt) renderStatusbar();
    }, 30000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap, { once: true });
  } else {
    bootstrap();
  }
})();
