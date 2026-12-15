/* 超绝群管理 · WebUI 管理面板脚本
 * 原生 ES module，无框架、无构建步骤、无外部依赖。
 * 仅通过 AstrBot 注入的 window.AstrBotPluginView（bridge）访问后端：
 *   bridge.apiGet(endpoint, params?) / bridge.apiPost(endpoint, body)
 * 宿主会把 {ok, data} 信封中的 data 直接作为返回；失败时 Promise reject 的 Error.message 是中文错误信息。
 * 所有后端字符串一律通过 textContent / createTextNode 写入，不使用 innerHTML。
 */

let bridge = window.AstrBotPluginView;

const TAB_IDS = ['overview', 'groups', 'queue', 'rules', 'records', 'settings', 'test', 'logs'];
const GROUP_AWARE_TABS = ['overview', 'queue', 'records', 'test'];
const TAB_STORAGE_KEY = 'qq-group-guard:panel:tab';
const AUTO_STORAGE_KEY = 'qq-group-guard:panel:auto';
const SVG_NS = 'http://www.w3.org/2000/svg';
const RECORD_PAGE_SIZE = 50;
const QUEUE_LIMIT = 50;
const LOG_LIMIT = 200;
const MAX_TEXT_PREVIEW = 280;
const TOAST_MAX = 4;

const PERMISSIONS = [
  { key: 'all_message', label: '全部消息', hint: '群主需在机器人资料页开启「接收所有消息」，否则机器人只能收到 @机器人 的消息，无法审核普通消息。' },
  { key: 'proactive', label: '主动消息', hint: '群主需在机器人资料页开启「主动消息」，否则警告与通知可能无法主动发送。' },
  { key: 'admin', label: '管理员', hint: '请在群内将机器人设为管理员，才能撤回消息、禁言与移出成员。' },
  { key: 'recall_others', label: '撤回他人', hint: '群主需在机器人资料页开启管理员「撤回他人消息」权限。' },
  { key: 'remove_member', label: '移除成员', hint: '群主需在机器人资料页开启管理员「移除成员」权限，否则踢出失败会降级为禁言。' },
  { key: 'at_all_members', label: '@全体成员', hint: '群主需在机器人资料页开启管理员「@全体成员」权限。' }
];

const ACTION_LABELS = { warn: '警告', recall: '撤回', mute: '禁言', kick: '踢出' };
const SEVERITY_INFO = {
  low: { label: '低', tone: 'ok' },
  medium: { label: '中', tone: 'warn' },
  high: { label: '高', tone: 'danger' }
};
const ROLE_INFO = {
  owner: { label: '群主', tone: 'warn' },
  admin: { label: '管理员', tone: 'info' },
  member: { label: '成员', tone: 'neutral' }
};

const HOST_THEME_VARS = [
  '--primary', '--primary-text', '--primary-soft', '--primary-border', '--on-primary',
  '--bg', '--surface', '--surface-2', '--surface-3', '--text', '--text-2',
  '--border', '--border-strong', '--danger', '--danger-text', '--danger-soft',
  '--danger-border', '--on-danger', '--focus-ring', '--skeleton-1', '--skeleton-2'
];

const state = {
  ctx: null,
  bridgeReady: false,
  bridgeError: null,
  disposed: false,
  overview: null,
  overviewFetchedAt: 0,
  overviewFailed: false,
  stats7: null,
  stats7Loaded: false,
  groups: { groups: [] },
  groupsPromise: null,
  queue: { messages: [], total: 0 },
  rules: { data: [], builtin: [] },
  records: { records: [], total: 0, loadingMore: false, revoking: false },
  settings: {
    data: [],
    baseline: new Map(),
    controls: new Map(),
    dirty: false,
    saving: false,
    loaded: false,
    controlSeq: 0
  },
  logs: [],
  testResult: null,
  testBusy: false,
  selects: { queue: '', records: '', test: '' },
  loaded: {
    overview: false,
    groups: false,
    queue: false,
    rules: false,
    records: false,
    settings: false,
    test: true,
    logs: false
  },
  currentTab: 'overview',
  autoEnabled: true,
  refreshTimer: null,
  countdownTimer: null,
  autoRunning: false,
  manualRefreshing: false,
  exportBusy: false,
  runBusy: false,
  busyGroups: 0,
  ruleBusy: false,
  ruleDialog: null,
  seq: { overview: 0, stats: 0, groups: 0, queue: 0, rules: 0, records: 0, settings: 0, logs: 0 }
};

let confirmState = null;

/* ==========================================================================
 * 通用工具
 * ========================================================================== */

function $(id) {
  return document.getElementById(id);
}

function createEl(tag, options) {
  const opts = options || {};
  const node = document.createElement(tag);
  if (opts.className) node.className = opts.className;
  if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
  if (opts.attrs) {
    const keys = Object.keys(opts.attrs);
    for (let i = 0; i < keys.length; i += 1) {
      const key = keys[i];
      const value = opts.attrs[key];
      if (value === null || value === undefined || value === false) continue;
      node.setAttribute(key, value === true ? '' : String(value));
    }
  }
  if (opts.children) {
    const children = Array.isArray(opts.children) ? opts.children : [opts.children];
    for (let i = 0; i < children.length; i += 1) {
      const child = children[i];
      if (child === null || child === undefined || child === false) continue;
      if (child instanceof Node) node.appendChild(child);
      else node.appendChild(document.createTextNode(String(child)));
    }
  }
  return node;
}

function clear(node) {
  if (!node) return;
  while (node.firstChild) node.removeChild(node.firstChild);
}

function icon(name, extraClass) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'icon' + (extraClass ? ' ' + extraClass : ''));
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', '#icon-' + name);
  svg.appendChild(use);
  return svg;
}

function badge(text, tone, iconName) {
  const node = createEl('span', { className: 'badge badge-' + (tone || 'neutral') });
  if (iconName) node.appendChild(icon(iconName));
  node.appendChild(createEl('span', { text: text }));
  return node;
}

function emptyState(iconName, title, desc) {
  const wrap = createEl('div', { className: 'empty-state' });
  wrap.appendChild(icon(iconName, 'empty-icon'));
  wrap.appendChild(createEl('p', { className: 'empty-title', text: title }));
  if (desc) wrap.appendChild(createEl('p', { className: 'empty-desc', text: desc }));
  return wrap;
}

function readStorage(key) {
  try {
    return window.sessionStorage.getItem(key);
  } catch (err) {
    return null;
  }
}

function writeStorage(key, value) {
  try {
    window.sessionStorage.setItem(key, value);
  } catch (err) {
    /* 忽略存储不可用 */
  }
}

const transientTimers = new Set();

function later(fn, ms) {
  const id = window.setTimeout(function runLater() {
    transientTimers.delete(id);
    fn();
  }, ms);
  transientTimers.add(id);
  return id;
}

function errorMessage(err, fallback) {
  if (err && typeof err.message === 'string' && err.message.trim()) return err.message;
  if (typeof err === 'string' && err.trim()) return err;
  return fallback || '请求失败';
}

function isFocusInside(container) {
  const active = document.activeElement;
  return !!(container && active && container.contains(active));
}

/* ==========================================================================
 * Toast / 错误提示 / 加载骨架
 * ========================================================================== */

function toast(message, tone) {
  const region = $('toast-region');
  if (!region) return;
  const type = tone === 'error' ? 'error' : tone === 'success' ? 'success' : tone === 'warn' ? 'warn' : 'info';
  while (region.children.length >= TOAST_MAX) region.removeChild(region.firstElementChild);
  const node = createEl('div', {
    className: 'toast toast-' + type,
    attrs: { role: type === 'error' ? 'alert' : 'status' }
  });
  const iconName = type === 'success' ? 'check-circle' : type === 'error' || type === 'warn' ? 'alert' : 'info';
  node.appendChild(icon(iconName));
  node.appendChild(createEl('span', { className: 'toast-text', text: String(message === null || message === undefined ? '' : message) }));
  const closeBtn = createEl('button', {
    className: 'toast-close',
    attrs: { type: 'button', 'aria-label': '关闭提示' }
  });
  closeBtn.appendChild(icon('x'));
  closeBtn.addEventListener('click', function onToastClose() {
    if (node.parentNode) node.parentNode.removeChild(node);
  });
  node.appendChild(closeBtn);
  region.appendChild(node);
  later(function removeToast() {
    if (node.parentNode) node.parentNode.removeChild(node);
  }, type === 'error' ? 6000 : 3500);
}

function showErrorBox(el, message, retryHandler) {
  if (!el) return;
  clear(el);
  el.hidden = false;
  el.appendChild(icon('alert'));
  el.appendChild(createEl('span', { className: 'alert-text', text: String(message) }));
  if (typeof retryHandler === 'function') {
    const btn = createEl('button', {
      className: 'btn btn-ghost btn-sm alert-action',
      attrs: { type: 'button' }
    });
    btn.appendChild(icon('refresh'));
    btn.appendChild(createEl('span', { text: '重试' }));
    btn.addEventListener('click', retryHandler);
    el.appendChild(btn);
  }
}

function hideErrorBox(el) {
  if (!el) return;
  clear(el);
  el.hidden = true;
}

function renderSkeletonList(container, count) {
  if (!container) return;
  clear(container);
  container.setAttribute('aria-busy', 'true');
  const total = count || 3;
  for (let i = 0; i < total; i += 1) {
    const card = createEl('div', { className: 'skeleton-card', attrs: { 'aria-hidden': 'true' } });
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-40' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-90' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-70' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-60' }));
    container.appendChild(card);
  }
  container.appendChild(createEl('span', { className: 'sr-only', text: '加载中…' }));
}

function renderOverviewSkeleton() {
  const container = $('overview-content');
  if (!container) return;
  clear(container);
  container.setAttribute('aria-busy', 'true');
  for (let i = 0; i < 4; i += 1) {
    const card = createEl('div', { className: 'card ov-card', attrs: { 'aria-hidden': 'true' } });
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-40' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-90' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-70' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-90' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-60' }));
    container.appendChild(card);
  }
  container.appendChild(createEl('span', { className: 'sr-only', text: '加载中…' }));
}

/* ==========================================================================
 * 主题与颜色工具
 * ========================================================================== */

function clampChannel(value) {
  return Math.max(0, Math.min(255, Math.round(value)));
}

function parseColorToRgb(input) {
  if (typeof input !== 'string') return null;
  const text = input.trim();
  let match = /^#([0-9a-f]{3,8})$/i.exec(text);
  if (match) {
    const hex = match[1];
    if (hex.length === 3 || hex.length === 4) {
      return {
        r: parseInt(hex[0] + hex[0], 16),
        g: parseInt(hex[1] + hex[1], 16),
        b: parseInt(hex[2] + hex[2], 16)
      };
    }
    if (hex.length === 6 || hex.length === 8) {
      return {
        r: parseInt(hex.slice(0, 2), 16),
        g: parseInt(hex.slice(2, 4), 16),
        b: parseInt(hex.slice(4, 6), 16)
      };
    }
    return null;
  }
  match = /^rgba?\(([^)]+)\)$/i.exec(text);
  if (match) {
    const parts = match[1].split(/[\s,\/]+/).filter(function keep(part) { return part.length > 0; });
    if (parts.length >= 3) {
      const toChannel = function toChannel(part) {
        return part.charAt(part.length - 1) === '%' ? (parseFloat(part) / 100) * 255 : parseFloat(part);
      };
      const r = toChannel(parts[0]);
      const g = toChannel(parts[1]);
      const b = toChannel(parts[2]);
      if ([r, g, b].every(Number.isFinite)) {
        return { r: clampChannel(r), g: clampChannel(g), b: clampChannel(b) };
      }
    }
  }
  return null;
}

function withAlpha(color, alpha) {
  const rgb = parseColorToRgb(color);
  if (!rgb) return color;
  return 'rgba(' + rgb.r + ', ' + rgb.g + ', ' + rgb.b + ', ' + alpha + ')';
}

function mixColors(base, overlay, weight) {
  const a = parseColorToRgb(base);
  const b = parseColorToRgb(overlay);
  if (!a || !b) return base;
  const w = Math.max(0, Math.min(1, weight));
  return 'rgb(' + clampChannel(a.r + (b.r - a.r) * w) + ', ' + clampChannel(a.g + (b.g - a.g) * w) + ', ' + clampChannel(a.b + (b.b - a.b) * w) + ')';
}

function relativeLuminance(rgb) {
  const convert = function convert(channel) {
    const v = channel / 255;
    return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * convert(rgb.r) + 0.7152 * convert(rgb.g) + 0.0722 * convert(rgb.b);
}

function contrastRatio(a, b) {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  const lighter = Math.max(la, lb);
  const darker = Math.min(la, lb);
  return (lighter + 0.05) / (darker + 0.05);
}

function contrastOn(color) {
  const rgb = parseColorToRgb(color);
  if (!rgb) return '#FFFFFF';
  const whiteContrast = 1.05 / (relativeLuminance(rgb) + 0.05);
  const darkContrast = (relativeLuminance(rgb) + 0.05) / (relativeLuminance({ r: 15, g: 23, b: 42 }) + 0.05);
  return whiteContrast >= darkContrast ? '#FFFFFF' : '#0F172A';
}

function ensureReadableColor(color, backgrounds, isDark) {
  const rgb = parseColorToRgb(color);
  if (!rgb) return color;
  const target = isDark ? { r: 255, g: 255, b: 255 } : { r: 15, g: 23, b: 42 };
  const bgRgb = [];
  for (let i = 0; i < backgrounds.length; i += 1) {
    const parsed = parseColorToRgb(backgrounds[i]);
    if (parsed) bgRgb.push(parsed);
  }
  if (!bgRgb.length) return color;
  let current = { r: rgb.r, g: rgb.g, b: rgb.b };
  for (let step = 0; step <= 10; step += 1) {
    let minContrast = Infinity;
    for (let i = 0; i < bgRgb.length; i += 1) {
      minContrast = Math.min(minContrast, contrastRatio(current, bgRgb[i]));
    }
    if (minContrast >= 4.5) break;
    const weight = (step + 1) / 10;
    current = {
      r: clampChannel(rgb.r + (target.r - rgb.r) * weight),
      g: clampChannel(rgb.g + (target.g - rgb.g) * weight),
      b: clampChannel(rgb.b + (target.b - rgb.b) * weight)
    };
  }
  return 'rgb(' + current.r + ', ' + current.g + ', ' + current.b + ')';
}

function applyTheme(ctx) {
  const root = document.documentElement;
  const isDark = !!(ctx && ctx.isDark);
  root.dataset.theme = isDark ? 'dark' : 'light';
  root.style.colorScheme = isDark ? 'dark' : 'light';
  for (let i = 0; i < HOST_THEME_VARS.length; i += 1) {
    root.style.removeProperty(HOST_THEME_VARS[i]);
  }
  const tc = ctx && ctx.themeColors && typeof ctx.themeColors === 'object' ? ctx.themeColors : null;
  if (!tc) return;
  const set = function setVar(name, value) {
    if (typeof value === 'string' && value.trim()) root.style.setProperty(name, value.trim());
  };
  const primary = typeof tc.primary === 'string' ? tc.primary.trim() : '';
  const background = typeof tc.background === 'string' ? tc.background.trim() : '';
  const surface = typeof tc.surface === 'string' ? tc.surface.trim() : '';
  const primaryText = typeof tc.primaryText === 'string' ? tc.primaryText.trim() : '';
  const secondaryText = typeof tc.secondaryText === 'string' ? tc.secondaryText.trim() : '';
  const border = typeof tc.border === 'string' ? tc.border.trim() : '';
  const error = typeof tc.error === 'string' ? tc.error.trim() : '';
  const effectiveBg = background || (isDark ? '#0B1220' : '#F8FAFC');
  const effectiveSurface = surface || (isDark ? '#111A2E' : '#FFFFFF');
  const effectiveText = primaryText || (isDark ? '#F1F5F9' : '#0F172A');

  if (primary) {
    set('--primary', primary);
    set('--primary-soft', withAlpha(primary, isDark ? 0.22 : 0.1));
    set('--primary-border', withAlpha(primary, isDark ? 0.4 : 0.35));
    set('--on-primary', contrastOn(primary));
    const readable = ensureReadableColor(primary, [effectiveSurface, effectiveBg], isDark);
    set('--primary-text', readable);
    set('--focus-ring', isDark ? ensureReadableColor(primary, [effectiveBg], true) : readable);
  }
  if (background) set('--bg', background);
  if (surface) {
    set('--surface', surface);
    set('--surface-2', mixColors(surface, effectiveText, isDark ? 0.07 : 0.045));
    set('--surface-3', mixColors(surface, effectiveText, isDark ? 0.13 : 0.09));
    set('--skeleton-1', mixColors(surface, effectiveText, isDark ? 0.1 : 0.06));
    set('--skeleton-2', mixColors(surface, effectiveText, isDark ? 0.16 : 0.1));
  }
  if (primaryText) set('--text', primaryText);
  if (secondaryText) set('--text-2', secondaryText);
  if (border) {
    set('--border', border);
    set('--border-strong', mixColors(border, effectiveText, 0.25));
  }
  if (error) {
    set('--danger', error);
    set('--danger-text', ensureReadableColor(error, [effectiveSurface, effectiveBg], isDark));
    set('--danger-soft', withAlpha(error, isDark ? 0.16 : 0.08));
    set('--danger-border', withAlpha(error, isDark ? 0.4 : 0.35));
    set('--on-danger', contrastOn(error));
  }
}

function applyTitle(ctx) {
  const raw = ctx && typeof ctx.pageTitle === 'string' ? ctx.pageTitle.trim() : '';
  const title = raw || '超绝群管理';
  const heading = $('page-title');
  if (heading) heading.textContent = title;
  document.title = title;
}

/* ==========================================================================
 * 格式化工具
 * ========================================================================== */

function pad2(value) {
  return String(value).padStart(2, '0');
}

function safeString(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') return String(value);
  try {
    const text = JSON.stringify(value);
    return text === undefined ? String(value) : text;
  } catch (err) {
    return String(value);
  }
}

function toCount(value) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function formatCount(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '0';
  const rounded = Math.round(n);
  try {
    return rounded.toLocaleString('zh-CN');
  } catch (err) {
    return String(rounded);
  }
}

function toDate(value) {
  if (value === null || value === undefined || value === '') return null;
  let v = value;
  if (typeof v === 'string') {
    const text = v.trim();
    if (!text) return null;
    if (/^\d+(\.\d+)?$/.test(text)) v = Number(text);
    else {
      const parsed = new Date(text);
      return Number.isNaN(parsed.getTime()) ? null : parsed;
    }
  }
  if (typeof v === 'number' && Number.isFinite(v)) {
    if (v <= 0) return null;
    const ms = v < 1e12 ? v * 1000 : v;
    const date = new Date(ms);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  return null;
}

function formatTime(value) {
  const date = toDate(value);
  if (!date) return value === null || value === undefined || value === '' ? '—' : String(value);
  return date.getFullYear() + '-' + pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) + ' ' + pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':' + pad2(date.getSeconds());
}

function formatDay(value) {
  if (typeof value === 'string') {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    if (match) return match[2] + '-' + match[3];
    return value || '—';
  }
  const date = toDate(value);
  if (!date) return value === null || value === undefined || value === '' ? '—' : String(value);
  return pad2(date.getMonth() + 1) + '-' + pad2(date.getDate());
}

function formatDuration(value) {
  const total = Number(value);
  if (!Number.isFinite(total) || total <= 0) return '0 秒';
  const s = Math.round(total);
  if (s % 86400 === 0) return String(s / 86400) + ' 天';
  if (s >= 3600) {
    const h = Math.floor(s / 3600);
    const m = Math.round((s % 3600) / 60);
    return m > 0 ? String(h) + ' 小时 ' + String(m) + ' 分' : String(h) + ' 小时';
  }
  if (s >= 60) {
    const m = Math.floor(s / 60);
    const sec = s % 60;
    return sec > 0 ? String(m) + ' 分 ' + String(sec) + ' 秒' : String(m) + ' 分钟';
  }
  return String(s) + ' 秒';
}

function formatCountdown(seconds) {
  const total = Math.max(0, Math.ceil(Number(seconds) || 0));
  if (total <= 0) return '即将开始';
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (days > 0) return String(days) + ' 天 ' + String(hours) + ' 小时';
  if (hours > 0) return String(hours) + ' 小时 ' + String(minutes) + ' 分';
  if (minutes > 0) return String(minutes) + ' 分 ' + String(secs) + ' 秒';
  return String(secs) + ' 秒';
}

function truncateText(text, max) {
  const str = String(text);
  if (str.length <= max) return str;
  return str.slice(0, max) + '…';
}

function prettyJson(value) {
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value);
      return JSON.stringify(parsed, null, 2);
    } catch (err) {
      return value;
    }
  }
  try {
    const text = JSON.stringify(value, null, 2);
    return text === undefined ? String(value) : text;
  } catch (err) {
    return String(value);
  }
}

function formatValue(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '—';
  if (typeof value === 'string') return value;
  return safeString(value);
}

function formatEvidence(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (Array.isArray(value)) {
    const parts = value.map(function mapItem(item) {
      if (item === null || item === undefined || item === '') return '';
      return typeof item === 'string' ? item : safeString(item);
    }).filter(Boolean);
    return parts.length ? parts.join('；') : '—';
  }
  if (typeof value === 'object') return safeString(value);
  return String(value);
}

function describeActions(actions) {
  const out = [];
  const pushItem = function pushItem(name, minutes) {
    const key = String(name || '').toLowerCase();
    const label = ACTION_LABELS[key] || String(name);
    const text = key === 'mute' && minutes ? label + ' ' + String(minutes) + ' 分钟' : label;
    if (text && out.indexOf(text) === -1) out.push(text);
  };
  const visit = function visit(value) {
    if (value === null || value === undefined) return;
    if (typeof value === 'string') {
      const match = /^(warn|recall|mute|kick)(?::(\d+))?$/i.exec(value.trim());
      if (match) {
        const name = match[1].toLowerCase();
        if (name === 'mute' && match[2]) pushItem('mute', match[2]);
        else pushItem(name);
      } else if (value.trim()) {
        if (out.indexOf(value.trim()) === -1) out.push(value.trim());
      }
      return;
    }
    if (Array.isArray(value)) {
      for (let i = 0; i < value.length; i += 1) visit(value[i]);
      return;
    }
    if (typeof value === 'object') {
      if (typeof value.action === 'string') {
        const name = value.action.toLowerCase();
        if (name === 'mute' && Number(value.mute_minutes) > 0) pushItem('mute', Number(value.mute_minutes));
        else pushItem(name);
        if (value.also_warn === true) pushItem('warn');
        return;
      }
      if (value.warn === true) pushItem('warn');
      if (value.recall === true) pushItem('recall');
      if (Number(value.mute_minutes) > 0) pushItem('mute', Number(value.mute_minutes));
      else if (value.mute === true) pushItem('mute');
      if (value.kick === true) pushItem('kick');
      if (Array.isArray(value.actions)) visit(value.actions);
    }
  };
  visit(actions);
  return out;
}

function resultValueText(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? '成功' : '未执行';
  if (typeof value === 'number') return String(value);
  if (typeof value === 'object') {
    if (typeof value.status === 'string') {
      const detail = value.error || value.reason || value.detail || '';
      return resultValueText(value.status) + (detail ? '（' + safeString(detail) + '）' : '');
    }
    return safeString(value);
  }
  const text = String(value);
  const map = {
    ok: '成功',
    success: '成功',
    failed: '失败',
    error: '失败',
    skipped: '已跳过',
    skipped_too_old: '已跳过（消息过旧）',
    skipped_expired: '已跳过（消息已过期）',
    disabled: '未启用',
    no_permission: '无权限，已跳过',
    skipped_no_permission: '无权限，已跳过',
    dry_run: '演练（未执行）',
    revoked: '已撤销',
    pending: '待执行'
  };
  if (Object.prototype.hasOwnProperty.call(map, text)) return map[text];
  if (text.indexOf('error:') === 0) return '失败（' + text.slice(6) + '）';
  if (text.indexOf('skipped_') === 0) return '已跳过（' + text.slice(8) + '）';
  if (text.indexOf('ok') === 0 && text.length > 2) return '成功（' + text.slice(2).replace(/^[:：]/, '') + '）';
  return text;
}

function resultTone(value) {
  const text = resultValueText(value);
  if (text.indexOf('失败') === 0) return 'is-fail';
  if (text.indexOf('成功') === 0) return 'is-ok';
  if (text.indexOf('已跳过') === 0 || text.indexOf('无权限') === 0 || text.indexOf('未启用') === 0 || text.indexOf('演练') === 0) return 'is-skip';
  return 'is-muted';
}

/* ==========================================================================
 * 总览 / 统计
 * ========================================================================== */

function tasksAliveState(value) {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return value > 0;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === 'string') {
    if (value === '' || value === '0' || value === 'false') return false;
    return true;
  }
  return null;
}

function describeTasksAlive(value) {
  if (typeof value === 'boolean') return { text: value ? '运行中' : '未运行', tone: value ? 'ok' : 'danger' };
  if (typeof value === 'number') return value > 0 ? { text: '运行中（' + String(value) + ' 个）', tone: 'ok' } : { text: '未运行', tone: 'danger' };
  if (Array.isArray(value)) return value.length > 0 ? { text: '运行中（' + String(value.length) + ' 个任务）', tone: 'ok' } : { text: '未运行', tone: 'danger' };
  if (value === null || value === undefined) return { text: '—', tone: 'muted' };
  return { text: safeString(value), tone: '' };
}

function renderStatusBadges() {
  const wrap = $('status-badges');
  if (!wrap) return;
  clear(wrap);
  const ov = state.overview;
  if (!ov) {
    if (state.bridgeError || state.overviewFailed) wrap.appendChild(badge('状态获取失败', 'danger', 'alert'));
    else wrap.appendChild(badge('正在加载…', 'neutral', 'clock'));
    return;
  }
  wrap.appendChild(ov.enabled ? badge('运行中', 'ok', 'check-circle') : badge('已停止', 'danger', 'x-circle'));
  const circuit = ov.circuit && typeof ov.circuit === 'object' ? ov.circuit : {};
  wrap.appendChild(circuit.open === true ? badge('已熔断', 'danger', 'alert') : badge('电路正常', 'ok', 'shield'));
  wrap.appendChild(ov.dry_run ? badge('演练模式', 'accent', 'flask') : badge('实际处罚', 'neutral', 'shield'));
  if (ov.llm_available === false) wrap.appendChild(badge('LLM 不可用', 'warn', 'alert'));
  if (tasksAliveState(ov.tasks_alive) === false) wrap.appendChild(badge('后台任务未运行', 'warn', 'alert'));
}

function countdownText(mode) {
  const ov = state.overview;
  const labeled = mode === 'labeled';
  if (!ov) return '—';
  if (ov.enabled === false) return labeled ? '插件已停止' : '已停止';
  const base = Number(ov.next_review_in_seconds);
  if (!Number.isFinite(base)) return labeled ? '下次审核：—' : '—';
  const elapsed = state.overviewFetchedAt ? (Date.now() - state.overviewFetchedAt) / 1000 : 0;
  const remaining = Math.max(0, base - elapsed);
  const text = remaining <= 0 ? '即将开始' : formatCountdown(remaining);
  return labeled ? '下次审核：' + text : text;
}

function updateCountdowns() {
  const nodes = document.querySelectorAll('[data-countdown]');
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i];
    const mode = node.getAttribute('data-countdown') === 'labeled' ? 'labeled' : 'raw';
    const text = countdownText(mode);
    if (node.textContent !== text) node.textContent = text;
  }
}

function startCountdownTicker() {
  if (state.countdownTimer !== null) return;
  updateCountdowns();
  state.countdownTimer = window.setInterval(function tickCountdown() {
    if (state.disposed || document.hidden) return;
    updateCountdowns();
  }, 1000);
}

function setStatValue(key, value, sub) {
  const valueEl = $('stat-' + key);
  if (valueEl) valueEl.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
  const subEl = $('stat-' + key + '-sub');
  if (subEl && sub !== undefined) subEl.textContent = sub;
}

function renderStats() {
  const grid = $('stats-grid');
  if (grid) grid.removeAttribute('aria-busy');
  const ov = state.overview;
  if (!ov) {
    setStatValue('pending', '—', '数据暂不可用');
    setStatValue('reviewed', '—', '数据暂不可用');
    setStatValue('violations', '—', '数据暂不可用');
    setStatValue('actions', '—', '数据暂不可用');
    setStatValue('llm', '—', '数据暂不可用');
    setStatValue('interval', '—');
    const sub = $('stat-interval-sub');
    if (sub) {
      clear(sub);
      sub.appendChild(createEl('span', { attrs: { 'data-countdown': 'labeled' }, text: '—' }));
    }
    return;
  }
  const today = ov.today && typeof ov.today === 'object' ? ov.today : {};
  const warn = toCount(today.action_warn);
  const recall = toCount(today.action_recall);
  const mute = toCount(today.action_mute);
  const kick = toCount(today.action_kick);
  const totalActions = warn + recall + mute + kick;
  const calls = toCount(today.llm_calls);
  const fails = toCount(today.llm_failures);
  setStatValue('pending', formatCount(ov.pending_total), '等待审核的消息');
  setStatValue('reviewed', formatCount(today.reviewed), '今日已审核');
  setStatValue('violations', formatCount(today.violations), '今日确认违规');
  setStatValue('actions', formatCount(totalActions), '警告 ' + formatCount(warn) + ' · 撤回 ' + formatCount(recall) + ' · 禁言 ' + formatCount(mute) + ' · 踢出 ' + formatCount(kick));
  let rate = '—';
  let llmSub = '今日暂无调用';
  if (calls > 0) {
    const success = Math.max(0, calls - fails);
    rate = ((success / calls) * 100).toFixed(1) + '%';
    llmSub = '调用 ' + formatCount(calls) + ' 次 · 失败 ' + formatCount(fails) + ' 次';
  } else if (ov.llm_available === false) {
    llmSub = 'LLM 当前不可用';
  }
  setStatValue('llm', rate, llmSub);
  setStatValue('interval', formatDuration(ov.review_interval_seconds));
  const sub = $('stat-interval-sub');
  if (sub) {
    clear(sub);
    sub.appendChild(createEl('span', { attrs: { 'data-countdown': 'labeled' }, text: countdownText('labeled') }));
  }
  updateCountdowns();
}

function kvList(rows) {
  const list = createEl('dl', { className: 'kv-list' });
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    const wrap = createEl('div', { className: 'kv-row' });
    wrap.appendChild(createEl('dt', { text: row.label }));
    const dd = createEl('dd');
    if (row.tone) dd.classList.add('tone-' + row.tone);
    if (row.highlight) dd.classList.add('emphasis');
    if (row.value instanceof Node) dd.appendChild(row.value);
    else dd.textContent = row.value === null || row.value === undefined || row.value === '' ? '—' : String(row.value);
    wrap.appendChild(dd);
    list.appendChild(wrap);
  }
  return list;
}

function overviewCard(title, iconName, children) {
  const card = createEl('article', { className: 'card ov-card' });
  const head = createEl('div', { className: 'card-head' });
  const iconWrap = createEl('span', { className: 'card-icon', attrs: { 'aria-hidden': 'true' } });
  iconWrap.appendChild(icon(iconName));
  head.appendChild(iconWrap);
  head.appendChild(createEl('h3', { text: title }));
  card.appendChild(head);
  for (let i = 0; i < children.length; i += 1) {
    if (children[i]) card.appendChild(children[i]);
  }
  return card;
}

function describeUnknownGroupToken(value) {
  const text = String(value);
  const groups = state.groups.groups || [];
  for (let i = 0; i < groups.length; i += 1) {
    if (groups[i] && groups[i].group_openid === text) return groupLabel(text);
  }
  if (/^[A-Za-z0-9_-]{16,}$/.test(text)) return text.slice(0, 8);
  return text;
}

function describeCircuitGroups(groups) {
  if (groups === null || groups === undefined) return '—';
  if (Array.isArray(groups)) {
    if (!groups.length) return '—';
    const parts = [];
    for (let i = 0; i < groups.length; i += 1) {
      const item = groups[i];
      if (item === null || item === undefined) continue;
      if (typeof item === 'string') parts.push(describeUnknownGroupToken(item));
      else if (typeof item === 'object') {
        if (typeof item.group_openid === 'string') parts.push(groupLabel(item.group_openid));
        else if (typeof item.group_name === 'string') parts.push(item.group_name);
        else parts.push(safeString(item));
      } else parts.push(String(item));
    }
    return parts.filter(Boolean).join('、') || '—';
  }
  if (typeof groups === 'string') return describeUnknownGroupToken(groups);
  return safeString(groups);
}

function buildStatusCard(ov) {
  const rows = [
    { label: '插件状态', value: ov.enabled ? badge('运行中', 'ok', 'check-circle') : badge('已停止', 'danger', 'x-circle') },
    { label: '演练模式', value: ov.dry_run ? badge('演练模式（仅记录）', 'accent', 'flask') : badge('实际处罚', 'neutral', 'shield') },
    { label: '启用规则', value: formatCount(ov.rules_enabled) + ' / ' + formatCount(ov.rules_total) },
    { label: '待审消息', value: formatCount(ov.pending_total) + ' 条' },
    { label: '快审通道', value: ov.fast_scan_enabled ? '已开启' : '已关闭' },
    { label: '版本', value: ov.version === null || ov.version === undefined || ov.version === '' ? '—' : String(ov.version) }
  ];
  return overviewCard('插件状态', 'shield', [kvList(rows)]);
}

function buildCircuitCard(ov) {
  const circuit = ov.circuit && typeof ov.circuit === 'object' ? ov.circuit : {};
  const open = circuit.open === true;
  const rows = [
    { label: '熔断状态', value: open ? badge('已熔断', 'danger', 'alert') : badge('电路正常', 'ok', 'shield') }
  ];
  if (open) {
    rows.push({ label: '触发原因', value: circuit.reason ? safeString(circuit.reason) : '未提供原因', tone: 'danger' });
    rows.push({ label: '恢复时间', value: formatTime(circuit.until) });
    rows.push({ label: '涉及群', value: describeCircuitGroups(circuit.groups), tone: 'muted' });
  }
  const children = [kvList(rows)];
  children.push(createEl('p', {
    className: 'ov-note',
    text: open ? '熔断期间不会执行新的处罚，审核仍会继续记录；到达恢复时间后自动解除。' : '当前未触发处罚熔断，处罚流程正常。'
  }));
  return overviewCard('熔断保护', 'zap', children);
}

function buildRuntimeCard(ov) {
  const tasks = describeTasksAlive(ov.tasks_alive);
  const rows = [
    { label: '后台任务', value: tasks.text, tone: tasks.tone },
    {
      label: 'LLM 可用性',
      value: ov.llm_available === true ? '可用' : ov.llm_available === false ? '不可用' : '未知',
      tone: ov.llm_available === true ? 'ok' : ov.llm_available === false ? 'danger' : 'muted'
    }
  ];
  if (ov.llm_available === false && ov.llm_error) {
    rows.push({ label: 'LLM 错误', value: safeString(ov.llm_error), tone: 'danger' });
  }
  rows.push({ label: '上次审核', value: ov.last_review_at ? formatTime(ov.last_review_at) : '尚未审核', tone: ov.last_review_at ? '' : 'muted' });
  rows.push({ label: '审核周期', value: formatDuration(ov.review_interval_seconds) });
  const countdownNode = createEl('span', { attrs: { 'data-countdown': 'raw' }, text: countdownText('raw') });
  rows.push({ label: '下次审核', value: countdownNode });
  const autoSec = Number(ov.auto_refresh_seconds);
  const autoOn = Number.isFinite(autoSec) && autoSec > 0;
  rows.push({ label: '自动刷新', value: autoOn ? '每 ' + formatDuration(autoSec) : '已关闭', tone: autoOn ? '' : 'muted' });
  return overviewCard('后台任务与 LLM', 'activity', [kvList(rows)]);
}

function buildTodayCard(ov, today) {
  const warn = toCount(today.action_warn);
  const recall = toCount(today.action_recall);
  const mute = toCount(today.action_mute);
  const kick = toCount(today.action_kick);
  const calls = toCount(today.llm_calls);
  const fails = toCount(today.llm_failures);
  const rows = [
    { label: '审核消息', value: formatCount(today.reviewed) + ' 条' },
    { label: '判定违规', value: formatCount(today.violations) + ' 条' },
    { label: '处罚动作', value: '警告 ' + formatCount(warn) + ' / 撤回 ' + formatCount(recall) + ' / 禁言 ' + formatCount(mute) + ' / 踢出 ' + formatCount(kick) },
    { label: '跳过处理', value: '已过期 ' + formatCount(today.skipped_expired) + ' / 权限不足 ' + formatCount(today.skipped_permission) + ' / 熔断 ' + formatCount(today.skipped_circuit) },
    { label: 'LLM 调用', value: '共 ' + formatCount(calls) + ' 次 / 失败 ' + formatCount(fails) + ' 次', tone: fails > 0 ? 'warn' : '' }
  ];
  return overviewCard('今日审核明细', 'clock', [kvList(rows)]);
}

function renderOverview() {
  const container = $('overview-content');
  if (!container) return;
  const ov = state.overview;
  if (!ov) return;
  const today = ov.today && typeof ov.today === 'object' ? ov.today : {};
  clear(container);
  container.removeAttribute('aria-busy');
  container.appendChild(buildStatusCard(ov));
  container.appendChild(buildCircuitCard(ov));
  container.appendChild(buildRuntimeCard(ov));
  container.appendChild(buildTodayCard(ov, today));
  updateCountdowns();
}

async function loadOverview(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  const my = ++state.seq.overview;
  const container = $('overview-content');
  if (!state.overview && !options.silent && container) renderOverviewSkeleton();
  hideErrorBox($('overview-error'));
  try {
    const data = await bridge.apiGet('panel/overview');
    if (my !== state.seq.overview) return false;
    state.overview = data && typeof data === 'object' ? data : {};
    state.overviewFetchedAt = Date.now();
    state.overviewFailed = false;
    state.loaded.overview = true;
    hideErrorBox($('overview-error'));
    renderStatusBadges();
    renderStats();
    renderOverview();
    updateAutoHint();
    scheduleAutoRefresh();
    return true;
  } catch (err) {
    if (my !== state.seq.overview) return false;
    const msg = errorMessage(err, '加载总览失败');
    state.overviewFailed = true;
    showErrorBox($('overview-error'), '总览加载失败：' + msg, function retryOverview() {
      void loadOverview({ notify: true });
    });
    if (!state.overview) {
      renderStatusBadges();
      renderStats();
      if (container) {
        clear(container);
        container.removeAttribute('aria-busy');
      }
    }
    if (options.notify) toast('总览加载失败：' + msg, 'error');
    return false;
  }
}

function renderStats7() {
  const body = $('stats7-body');
  if (!body) return;
  clear(body);
  const data = state.stats7;
  if (!data || typeof data !== 'object') {
    body.appendChild(createEl('p', { className: 'muted', text: '暂无统计数据' }));
    return;
  }
  const days = Array.isArray(data.days) ? data.days.filter(function keep(day) { return day && typeof day === 'object'; }) : [];
  const totals = data.totals && typeof data.totals === 'object' ? data.totals : {};
  const get = function get(field) {
    if (totals[field] !== undefined && totals[field] !== null) return toCount(totals[field]);
    let sum = 0;
    for (let i = 0; i < days.length; i += 1) sum += toCount(days[i][field]);
    return sum;
  };
  const actions = get('action_warn') + get('action_recall') + get('action_mute') + get('action_kick');
  const skipped = get('skipped_expired') + get('skipped_permission') + get('skipped_circuit');
  const items = [
    ['审核消息', get('reviewed')],
    ['判定违规', get('violations')],
    ['处罚动作', actions],
    ['跳过处理', skipped],
    ['LLM 调用', get('llm_calls')],
    ['LLM 失败', get('llm_failures')]
  ];
  const grid = createEl('div', { className: 'mini-grid' });
  for (let i = 0; i < items.length; i += 1) {
    const box = createEl('div', { className: 'mini-stat' });
    box.appendChild(createEl('p', { className: 'mini-label', text: items[i][0] }));
    box.appendChild(createEl('p', { className: 'mini-value', text: formatCount(items[i][1]) }));
    grid.appendChild(box);
  }
  body.appendChild(grid);
  if (!days.length) {
    body.appendChild(createEl('p', { className: 'muted small', text: '暂无按天统计数据。' }));
    return;
  }
  const list = createEl('ul', { className: 'day-list' });
  for (let i = 0; i < days.length; i += 1) {
    const day = days[i];
    const item = createEl('li', { className: 'day-item' });
    item.appendChild(createEl('span', { className: 'day-date', text: formatDay(day.date) }));
    const dayActions = toCount(day.action_warn) + toCount(day.action_recall) + toCount(day.action_mute) + toCount(day.action_kick);
    item.appendChild(createEl('span', {
      className: 'day-meta',
      text: '审核 ' + formatCount(day.reviewed) + ' · 违规 ' + formatCount(day.violations) + ' · 处罚 ' + formatCount(dayActions)
    }));
    list.appendChild(item);
  }
  body.appendChild(list);
}

async function loadStats7(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  const my = ++state.seq.stats;
  const body = $('stats7-body');
  if (!state.stats7 && body && !options.auto && !options.silent) {
    clear(body);
    body.appendChild(createEl('p', { className: 'muted', text: '正在加载近 7 天统计…' }));
  }
  try {
    const data = await bridge.apiGet('panel/stats', { days: 7 });
    if (my !== state.seq.stats) return false;
    state.stats7 = data && typeof data === 'object' ? data : {};
    state.stats7Loaded = true;
    hideErrorBox($('stats7-error'));
    renderStats7();
    return true;
  } catch (err) {
    if (my !== state.seq.stats) return false;
    const msg = errorMessage(err, '加载统计失败');
    showErrorBox($('stats7-error'), '近 7 天统计加载失败：' + msg, function retryStats7() {
      void loadStats7({ notify: true });
    });
    if (!state.stats7 && body) {
      clear(body);
      body.appendChild(createEl('p', { className: 'muted', text: '统计数据暂不可用' }));
    }
    if (options.notify) toast('近 7 天统计加载失败：' + msg, 'error');
    return false;
  }
}

/* ==========================================================================
 * 群权限
 * ========================================================================== */

function shortOpenid(value) {
  return value ? String(value).slice(0, 8) : '未知';
}

function groupLabel(openid) {
  const id = openid === null || openid === undefined ? '' : String(openid);
  if (!id) return '未知群';
  const groups = state.groups.groups || [];
  for (let i = 0; i < groups.length; i += 1) {
    const group = groups[i];
    if (group && group.group_openid === id && typeof group.group_name === 'string' && group.group_name.trim()) {
      return group.group_name.trim();
    }
  }
  return shortOpenid(id);
}

function groupOptionLabel(group) {
  const id = group && group.group_openid ? String(group.group_openid) : '';
  const name = group && typeof group.group_name === 'string' ? group.group_name.trim() : '';
  return name ? name + '（' + shortOpenid(id) + '）' : shortOpenid(id);
}

function syncGroupSelects() {
  const groups = state.groups.groups || [];
  const configs = [
    { id: 'queue-group', key: 'queue', allLabel: '全部群' },
    { id: 'records-group', key: 'records', allLabel: '全部群' },
    { id: 'test-group', key: 'test', allLabel: '不指定群（使用全局配置）' }
  ];
  for (let c = 0; c < configs.length; c += 1) {
    const cfg = configs[c];
    const select = $(cfg.id);
    if (!select) continue;
    const saved = state.selects[cfg.key] || '';
    clear(select);
    select.appendChild(createEl('option', { text: cfg.allLabel, attrs: { value: '' } }));
    for (let i = 0; i < groups.length; i += 1) {
      const group = groups[i];
      const id = group && group.group_openid ? String(group.group_openid) : '';
      if (!id) continue;
      select.appendChild(createEl('option', { text: groupOptionLabel(group), attrs: { value: id } }));
    }
    let hasSaved = false;
    for (let i = 0; i < select.options.length; i += 1) {
      if (select.options[i].value === saved) {
        hasSaved = true;
        break;
      }
    }
    if (hasSaved) select.value = saved;
    else {
      select.value = '';
      if (saved) state.selects[cfg.key] = '';
    }
  }
}

function describeGroupStatus(status) {
  const raw = status === null || status === undefined ? '' : String(status).trim();
  const key = raw.toLowerCase();
  const map = {
    ok: { label: '正常', tone: 'ok' },
    normal: { label: '正常', tone: 'ok' },
    success: { label: '正常', tone: 'ok' },
    healthy: { label: '正常', tone: 'ok' },
    error: { label: '检测异常', tone: 'danger' },
    failed: { label: '检测异常', tone: 'danger' },
    '11253': { label: '无接口权限', tone: 'warn' },
    no_access: { label: '无接口权限', tone: 'warn' },
    no_permission: { label: '无接口权限', tone: 'warn' },
    forbidden: { label: '无接口权限', tone: 'warn' },
    pending: { label: '待检测', tone: 'neutral' },
    unknown: { label: '未知', tone: 'neutral' }
  };
  if (map[key]) return map[key];
  if (!raw) return { label: '未知', tone: 'neutral' };
  if (raw.indexOf('错') !== -1 || raw.indexOf('失败') !== -1) return { label: raw, tone: 'danger' };
  return { label: raw, tone: 'neutral' };
}

function buildPermBadge(label, ok) {
  const node = createEl('span', {
    className: 'perm-badge ' + (ok ? 'is-on' : 'is-off'),
    attrs: { title: label + '：' + (ok ? '已开启' : '未开启') }
  });
  node.appendChild(icon(ok ? 'check' : 'x'));
  node.appendChild(createEl('span', { text: label }));
  node.appendChild(createEl('span', { className: 'sr-only', text: ok ? '：已开启' : '：未开启' }));
  return node;
}

function buildHintBox(lines, tone) {
  const isInfo = tone === 'info';
  const box = createEl('div', { className: 'hint-box ' + (isInfo ? 'hint-info' : 'hint-warn') });
  box.appendChild(icon(isInfo ? 'info' : 'alert'));
  const content = createEl('div', { className: 'hint-content' });
  if (!lines.length) return box;
  if (lines.length === 1) {
    content.appendChild(createEl('p', { text: lines[0] }));
  } else {
    content.appendChild(createEl('p', { className: 'hint-title', text: '以下权限缺失，请群主按提示开启：' }));
    const list = createEl('ul', { className: 'hint-lines' });
    for (let i = 0; i < lines.length; i += 1) list.appendChild(createEl('li', { text: lines[i] }));
    content.appendChild(list);
  }
  box.appendChild(content);
  return box;
}

function buildGroupCard(group) {
  const openid = group && group.group_openid ? String(group.group_openid) : '';
  const label = group && typeof group.group_name === 'string' && group.group_name.trim() ? group.group_name.trim() : shortOpenid(openid);
  const perms = group && group.permissions && typeof group.permissions === 'object' ? group.permissions : {};
  const status = describeGroupStatus(group ? group.status : '');
  const card = createEl('article', { className: 'card group-card' });

  const head = createEl('div', { className: 'group-head' });
  const title = createEl('div', { className: 'group-title' });
  title.appendChild(createEl('h3', { className: 'break', text: label }));
  const subParts = [];
  if (group && typeof group.group_name === 'string' && group.group_name.trim()) subParts.push('openid ' + shortOpenid(openid));
  else subParts.push('群标识 ' + shortOpenid(openid));
  if (group && group.platform_id) subParts.push('平台 ' + String(group.platform_id));
  title.appendChild(createEl('p', { className: 'muted small break', text: subParts.join(' · ') }));
  head.appendChild(title);
  head.appendChild(badge(status.label, status.tone));
  card.appendChild(head);

  const permRow = createEl('div', { className: 'perm-badges', attrs: { 'aria-label': '群权限列表' } });
  const missing = [];
  for (let i = 0; i < PERMISSIONS.length; i += 1) {
    const perm = PERMISSIONS[i];
    const ok = perms[perm.key] === true;
    permRow.appendChild(buildPermBadge(perm.label, ok));
    if (!ok) missing.push(perm.hint);
  }
  card.appendChild(permRow);

  const meta = createEl('div', { className: 'group-meta' });
  meta.appendChild(createEl('span', { text: '待审 ' + formatCount(group && group.pending) + ' 条' }));
  meta.appendChild(createEl('span', { text: '上次检测：' + formatTime(group ? group.checked_at : null) }));
  card.appendChild(meta);

  const actions = createEl('div', { className: 'group-actions' });
  const switchField = createEl('label', { className: 'switch-field' });
  const switchWrap = createEl('span', { className: 'switch' });
  const input = createEl('input', { className: 'switch-input', attrs: { type: 'checkbox', role: 'switch' } });
  input.checked = !!(group && group.enabled === true);
  input.setAttribute('aria-label', '本群审核：' + label);
  input.addEventListener('change', function onGroupToggle() {
    void toggleGroup(openid, input.checked, input);
  });
  const track = createEl('span', { className: 'switch-track', attrs: { 'aria-hidden': 'true' } });
  track.appendChild(createEl('span', { className: 'switch-thumb' }));
  switchWrap.appendChild(input);
  switchWrap.appendChild(track);
  switchField.appendChild(switchWrap);
  switchField.appendChild(createEl('span', { className: 'switch-text', text: '本群审核' }));
  actions.appendChild(switchField);

  const recheckBtn = createEl('button', { className: 'btn btn-secondary btn-sm', attrs: { type: 'button' } });
  recheckBtn.appendChild(icon('refresh'));
  recheckBtn.appendChild(createEl('span', { text: '立即检测' }));
  recheckBtn.addEventListener('click', function onRecheck() {
    void recheckGroup(openid, recheckBtn);
  });
  actions.appendChild(recheckBtn);
  card.appendChild(actions);

  const hintText = group && typeof group.hint === 'string' ? group.hint.trim() : '';
  if (hintText) card.appendChild(buildHintBox([hintText], 'warn'));
  else if (missing.length) card.appendChild(buildHintBox(missing, 'warn'));
  return card;
}

function renderGroups() {
  const list = $('groups-list');
  if (!list) return;
  clear(list);
  list.removeAttribute('aria-busy');
  const groups = state.groups.groups || [];
  const summary = $('groups-summary');
  if (summary) {
    let enabledCount = 0;
    for (let i = 0; i < groups.length; i += 1) {
      if (groups[i] && groups[i].enabled === true) enabledCount += 1;
    }
    summary.textContent = groups.length ? '共 ' + String(groups.length) + ' 个群，已启用 ' + String(enabledCount) + ' 个' : '';
  }
  if (!groups.length) {
    list.appendChild(emptyState('users', '暂无已记录的群', '机器人收到群消息或入群事件后会自动记录群信息，届时可在此检测权限。'));
    return;
  }
  for (let i = 0; i < groups.length; i += 1) list.appendChild(buildGroupCard(groups[i]));
}

async function loadGroups(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  if (options.auto && (state.busyGroups > 0 || isFocusInside($('groups-list')))) return false;
  const my = ++state.seq.groups;
  const list = $('groups-list');
  const summary = $('groups-summary');
  if (!options.silent) {
    state.loaded.groups = false;
    hideErrorBox($('groups-error'));
    if (summary) summary.textContent = '加载中…';
    renderSkeletonList(list, 3);
  }
  try {
    const data = await bridge.apiGet('panel/groups');
    if (my !== state.seq.groups) return false;
    const groups = Array.isArray(data && data.groups) ? data.groups.filter(function keep(group) { return group && typeof group === 'object'; }) : [];
    state.groups = { groups: groups };
    state.loaded.groups = true;
    hideErrorBox($('groups-error'));
    renderGroups();
    syncGroupSelects();
    if (state.loaded.queue) renderQueue();
    if (state.loaded.records) renderRecords();
    if (state.loaded.overview) renderOverview();
    return true;
  } catch (err) {
    if (my !== state.seq.groups) return false;
    const msg = errorMessage(err, '加载群列表失败');
    showErrorBox($('groups-error'), '群权限加载失败：' + msg, function retryGroups() {
      void loadGroups({ notify: true });
    });
    if (!options.silent) {
      if (list) {
        clear(list);
        list.removeAttribute('aria-busy');
      }
      if (summary) summary.textContent = '';
    }
    if (options.notify) toast('群权限加载失败：' + msg, 'error');
    return false;
  }
}

function ensureGroups(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return Promise.resolve(false);
  if (state.loaded.groups) return Promise.resolve(true);
  if (state.groupsPromise) return state.groupsPromise;
  const promise = loadGroups({ silent: true, notify: false, auto: !!options.auto }).finally(function clearPromise() {
    if (state.groupsPromise === promise) state.groupsPromise = null;
  });
  state.groupsPromise = promise;
  return promise;
}

async function toggleGroup(openid, enabled, input) {
  if (!state.bridgeReady) {
    input.checked = !enabled;
    return;
  }
  if (!openid) {
    input.checked = !enabled;
    return;
  }
  if (state.busyGroups > 0) {
    input.checked = !enabled;
    toast('请等待当前群操作完成后再试', 'info');
    return;
  }
  state.busyGroups += 1;
  input.disabled = true;
  try {
    const data = await bridge.apiPost('panel/groups/' + encodeURIComponent(openid) + '/toggle', { enabled: !!enabled });
    const resultEnabled = data && typeof data.enabled === 'boolean' ? data.enabled : !!enabled;
    const groups = state.groups.groups || [];
    for (let i = 0; i < groups.length; i += 1) {
      if (groups[i] && groups[i].group_openid === openid) groups[i].enabled = resultEnabled;
    }
    renderGroups();
    toast('已' + (resultEnabled ? '开启' : '关闭') + '群「' + groupLabel(openid) + '」的审核', 'success');
  } catch (err) {
    input.checked = !enabled;
    input.disabled = false;
    toast('切换失败：' + errorMessage(err, '群审核开关保存失败'), 'error');
  } finally {
    state.busyGroups = Math.max(0, state.busyGroups - 1);
  }
}

async function recheckGroup(openid, button) {
  if (!state.bridgeReady || !openid) return;
  if (state.busyGroups > 0) {
    toast('请等待当前群操作完成后再试', 'info');
    return;
  }
  state.busyGroups += 1;
  const labelSpan = button ? button.querySelector('span') : null;
  if (button) {
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
  }
  if (labelSpan) labelSpan.textContent = '检测中…';
  try {
    const data = await bridge.apiPost('panel/groups/' + encodeURIComponent(openid) + '/recheck', {});
    if (data && typeof data === 'object') {
      const groups = state.groups.groups || [];
      for (let i = 0; i < groups.length; i += 1) {
        if (groups[i] && groups[i].group_openid === openid) {
          groups[i] = Object.assign({}, groups[i], data);
        }
      }
    }
    renderGroups();
    syncGroupSelects();
    if (state.loaded.queue) renderQueue();
    if (state.loaded.records) renderRecords();
    if (state.loaded.overview) renderOverview();
    toast('已重新检测群「' + groupLabel(openid) + '」的权限', 'success');
  } catch (err) {
    toast('群权限检测失败：' + errorMessage(err, '重新检测失败'), 'error');
    if (button) {
      button.disabled = false;
      button.removeAttribute('aria-busy');
    }
    if (labelSpan) labelSpan.textContent = '立即检测';
  } finally {
    state.busyGroups = Math.max(0, state.busyGroups - 1);
  }
}

/* ==========================================================================
 * 待审队列
 * ========================================================================== */

function roleBadge(role) {
  const key = String(role === null || role === undefined ? '' : role).toLowerCase();
  if (ROLE_INFO[key]) return badge(ROLE_INFO[key].label, ROLE_INFO[key].tone);
  const raw = safeString(role);
  return badge(raw || '成员', 'neutral');
}

function buildQueueCard(message) {
  const msg = message && typeof message === 'object' ? message : {};
  const card = createEl('article', { className: 'card message-card' });
  const head = createEl('div', { className: 'message-head' });
  const author = createEl('div', { className: 'message-author' });
  author.appendChild(createEl('strong', { className: 'break', text: safeString(msg.nickname) || '未知成员' }));
  author.appendChild(roleBadge(msg.role));
  if (msg.fast_scan === true) author.appendChild(badge('快审', 'accent', 'zap'));
  head.appendChild(author);
  head.appendChild(createEl('time', { className: 'message-time', text: formatTime(msg.timestamp) }));
  card.appendChild(head);

  const rawText = safeString(msg.text);
  const shown = rawText ? truncateText(rawText, MAX_TEXT_PREVIEW) : '（空内容）';
  const textEl = createEl('p', { className: 'message-text', text: shown });
  if (rawText && rawText.length > MAX_TEXT_PREVIEW) textEl.setAttribute('title', rawText);
  card.appendChild(textEl);

  const foot = createEl('div', { className: 'message-foot' });
  const gid = msg.group_openid ? String(msg.group_openid) : '';
  if (gid) foot.appendChild(createEl('span', { text: '群：' + groupLabel(gid) }));
  if (msg.message_id) {
    const mid = String(msg.message_id);
    const code = createEl('code', { text: '消息 ' + (mid.length > 16 ? mid.slice(0, 16) + '…' : mid) });
    if (mid.length > 16) code.setAttribute('title', mid);
    foot.appendChild(code);
  }
  if (foot.childNodes.length) card.appendChild(foot);
  return card;
}

function renderQueue() {
  const list = $('queue-list');
  if (!list) return;
  clear(list);
  list.removeAttribute('aria-busy');
  const messages = state.queue.messages || [];
  const total = toCount(state.queue.total);
  const summary = $('queue-summary');
  if (summary) {
    const group = state.selects.queue;
    const prefix = group ? '群「' + groupLabel(group) + '」' : '全部群';
    let text = prefix + ' · 共 ' + formatCount(total) + ' 条待审消息';
    if (messages.length < total) text += '（显示前 ' + String(messages.length) + ' 条）';
    summary.textContent = text;
  }
  if (!messages.length) {
    list.appendChild(emptyState('inbox', '暂无待审消息', '新消息到达后会进入待审队列，等待定时审核。'));
    return;
  }
  for (let i = 0; i < messages.length; i += 1) list.appendChild(buildQueueCard(messages[i]));
}

async function loadQueue(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  const my = ++state.seq.queue;
  const list = $('queue-list');
  const summary = $('queue-summary');
  if (!options.silent) {
    state.loaded.queue = false;
    hideErrorBox($('queue-error'));
    if (summary) summary.textContent = '加载中…';
    renderSkeletonList(list, 3);
  }
  const params = { limit: QUEUE_LIMIT };
  if (state.selects.queue) params.group_openid = state.selects.queue;
  try {
    const data = await bridge.apiGet('panel/queue', params);
    if (my !== state.seq.queue) return false;
    const messages = Array.isArray(data && data.messages) ? data.messages.filter(function keep(item) { return item && typeof item === 'object'; }) : [];
    const total = data && Number.isFinite(Number(data.total)) ? Number(data.total) : messages.length;
    state.queue = { messages: messages, total: total };
    state.loaded.queue = true;
    hideErrorBox($('queue-error'));
    renderQueue();
    return true;
  } catch (err) {
    if (my !== state.seq.queue) return false;
    const msg = errorMessage(err, '加载待审队列失败');
    showErrorBox($('queue-error'), '待审队列加载失败：' + msg, function retryQueue() {
      void loadQueue({ notify: true });
    });
    if (!options.silent) {
      if (list) {
        clear(list);
        list.removeAttribute('aria-busy');
      }
      if (summary) summary.textContent = '';
    }
    if (options.notify) toast('待审队列加载失败：' + msg, 'error');
    return false;
  }
}

/* ==========================================================================
 * 规则
 * ========================================================================== */

function cloneJson(value) {
  return JSON.parse(JSON.stringify(value));
}

function createRuleTemplate() {
  const used = new Set();
  const rules = state.rules.data || [];
  for (let i = 0; i < rules.length; i += 1) {
    if (rules[i] && typeof rules[i].id === 'string') used.add(rules[i].id);
  }
  let id = 'custom_rule';
  let seq = 2;
  while (used.has(id)) {
    id = 'custom_rule_' + String(seq);
    seq += 1;
  }
  return {
    id: id,
    name: '新规则',
    category: '',
    description: '',
    include_examples: [],
    exclude_examples: [],
    keywords: [],
    regex_patterns: [],
    extra_instruction: '',
    min_confidence: 0,
    match_types: [],
    severity: 'medium',
    actions: { warn: true, recall: false, mute_minutes: 0, kick: false },
    enabled: false
  };
}

function isRuleDialogOpen() {
  const dialogEl = $('rule-dialog');
  return !!(dialogEl && dialogEl.open);
}

function validateRuleObject(rule, allRules, editingIndex) {
  const errors = [];
  if (!rule || typeof rule !== 'object' || Array.isArray(rule)) {
    errors.push('规则必须是一个 JSON 对象');
    return errors;
  }
  if (typeof rule.id !== 'string' || !rule.id.trim()) errors.push('id 必须是非空字符串');
  else if (/\s/.test(rule.id) || rule.id.length > 64) errors.push('id 不能包含空白字符，长度不能超过 64 个字符');
  if (typeof rule.name !== 'string' || !rule.name.trim()) errors.push('name 必须是非空字符串');
  if (typeof rule.description !== 'string') errors.push('description 必须是字符串');
  const listFields = ['include_examples', 'exclude_examples', 'keywords'];
  for (let i = 0; i < listFields.length; i += 1) {
    const field = listFields[i];
    if (!Array.isArray(rule[field])) {
      errors.push(field + ' 必须是字符串数组（可为空数组 []）');
      continue;
    }
    for (let j = 0; j < rule[field].length; j += 1) {
      if (typeof rule[field][j] !== 'string') {
        errors.push(field + ' 中的每一项都必须是字符串');
        break;
      }
    }
  }
  if (['low', 'medium', 'high'].indexOf(rule.severity) === -1) errors.push('severity 必须是 low、medium 或 high');
  if (rule.category !== undefined && typeof rule.category !== 'string') errors.push('category 必须是字符串');
  if (rule.extra_instruction !== undefined && typeof rule.extra_instruction !== 'string') errors.push('extra_instruction 必须是字符串');
  if (rule.min_confidence !== undefined) {
    if (
      typeof rule.min_confidence !== 'number' ||
      !Number.isInteger(rule.min_confidence) ||
      rule.min_confidence < 0 ||
      rule.min_confidence > 100
    ) {
      errors.push('min_confidence 必须是 0-100 的整数');
    }
  }
  const optionalListFields = ['regex_patterns', 'match_types'];
  for (let i = 0; i < optionalListFields.length; i += 1) {
    const field = optionalListFields[i];
    if (rule[field] === undefined) continue;
    if (!Array.isArray(rule[field])) {
      errors.push(field + ' 必须是字符串数组（可为空数组 []）');
      continue;
    }
    for (let j = 0; j < rule[field].length; j += 1) {
      if (typeof rule[field][j] !== 'string') {
        errors.push(field + ' 中的每一项都必须是字符串');
        break;
      }
      if (field === 'regex_patterns') {
        try {
          new RegExp(rule[field][j]);
        } catch (e) {
          errors.push('regex_patterns 含无效正则：' + rule[field][j]);
          break;
        }
      }
      if (field === 'match_types') {
        const allowed = ['text', 'image', 'file', 'voice', 'video', 'card', 'other'];
        if (allowed.indexOf(String(rule[field][j]).toLowerCase()) === -1) {
          errors.push('match_types 只能包含：' + allowed.join('/'));
          break;
        }
      }
    }
  }
  const actions = rule.actions;
  if (!actions || typeof actions !== 'object' || Array.isArray(actions)) {
    errors.push('actions 必须是对象，且包含 warn / recall / mute_minutes / kick');
  } else {
    const boolKeys = ['warn', 'recall', 'kick'];
    for (let i = 0; i < boolKeys.length; i += 1) {
      const key = boolKeys[i];
      if (typeof actions[key] !== 'boolean') errors.push('actions.' + key + ' 必须是布尔值');
    }
    if (typeof actions.mute_minutes !== 'number' || !Number.isInteger(actions.mute_minutes) || actions.mute_minutes < 0) {
      errors.push('actions.mute_minutes 必须是非负整数');
    }
  }
  if (typeof rule.enabled !== 'boolean') errors.push('enabled 必须是布尔值');
  if (typeof rule.id === 'string' && rule.id.trim() && Array.isArray(allRules)) {
    let clash = false;
    for (let i = 0; i < allRules.length; i += 1) {
      if (i === editingIndex) continue;
      const item = allRules[i];
      if (item && typeof item === 'object' && item.id === rule.id) {
        clash = true;
        break;
      }
    }
    if (clash) errors.push('规则 id「' + rule.id + '」已存在，请使用唯一的 id');
  }
  return errors;
}

function applyRulesResponse(resp, fallback) {
  let rules = fallback;
  if (resp && Array.isArray(resp.rules)) {
    rules = resp.rules.filter(function keep(rule) { return rule && typeof rule === 'object'; });
  }
  state.rules.data = Array.isArray(rules) ? rules : [];
  state.loaded.rules = true;
}

function showRuleDialogErrors(errors) {
  const box = $('rule-dialog-error');
  if (!box) return;
  clear(box);
  if (!errors || !errors.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.appendChild(icon('alert'));
  const list = createEl('ul', { className: 'error-list' });
  for (let i = 0; i < errors.length; i += 1) list.appendChild(createEl('li', { text: String(errors[i]) }));
  box.appendChild(list);
}

function updateRuleDialogControls() {
  const dialog = state.ruleDialog;
  const saveBtn = $('rule-save-btn');
  const label = $('rule-save-label');
  const textarea = $('rule-json');
  const cancelBtn = $('rule-cancel-btn');
  const closeBtn = $('rule-dialog-close');
  if (!dialog) return;
  const busy = !!dialog.busy;
  if (saveBtn) {
    saveBtn.disabled = busy || !dialog.valid;
    if (busy) saveBtn.setAttribute('aria-busy', 'true');
    else saveBtn.removeAttribute('aria-busy');
  }
  if (label) label.textContent = busy ? '保存中…' : '保存规则';
  if (textarea) textarea.disabled = busy;
  if (cancelBtn) cancelBtn.disabled = busy;
  if (closeBtn) closeBtn.disabled = busy;
}

function parseRuleEditor() {
  const textarea = $('rule-json');
  if (!textarea) return { ok: false, errors: ['找不到规则编辑器'] };
  let parsed;
  try {
    parsed = JSON.parse(textarea.value);
  } catch (err) {
    const detail = err && err.message ? err.message : '无法解析';
    return { ok: false, errors: ['JSON 语法错误：' + detail] };
  }
  const dialog = state.ruleDialog;
  const index = dialog && dialog.mode === 'edit' ? dialog.index : -1;
  const errors = validateRuleObject(parsed, state.rules.data, index);
  if (errors.length) return { ok: false, errors: errors };
  return { ok: true, value: parsed };
}

function onRuleEditorInput() {
  const dialog = state.ruleDialog;
  if (!dialog || dialog.busy) return;
  const result = parseRuleEditor();
  dialog.valid = result.ok;
  showRuleDialogErrors(result.ok ? [] : result.errors);
  const textarea = $('rule-json');
  if (textarea) {
    if (result.ok) textarea.removeAttribute('aria-invalid');
    else textarea.setAttribute('aria-invalid', 'true');
  }
  updateRuleDialogControls();
}

function openRuleDialog(mode, index) {
  const dialogEl = $('rule-dialog');
  if (!dialogEl) return;
  if (!state.loaded.rules) {
    toast('规则尚未加载完成，请先刷新规则列表', 'info');
    return;
  }
  const rules = state.rules.data || [];
  let rule;
  let title;
  if (mode === 'edit') {
    const current = rules[index];
    if (!current) return;
    rule = cloneJson(current);
    title = '编辑规则';
    state.ruleDialog = { mode: 'edit', index: index, originalId: current.id, busy: false, valid: true };
  } else {
    rule = createRuleTemplate();
    title = '新增规则';
    state.ruleDialog = { mode: 'new', index: -1, originalId: null, busy: false, valid: true };
  }
  const titleEl = $('rule-dialog-title');
  if (titleEl) titleEl.textContent = title;
  const textarea = $('rule-json');
  if (textarea) {
    textarea.value = JSON.stringify(rule, null, 2);
    textarea.disabled = false;
    textarea.removeAttribute('aria-invalid');
  }
  showRuleDialogErrors([]);
  updateRuleDialogControls();
  if (dialogEl.open) dialogEl.close();
  dialogEl.showModal();
  if (textarea) {
    textarea.focus();
    try {
      textarea.setSelectionRange(0, 0);
      textarea.scrollTop = 0;
    } catch (err) {
      /* 忽略部分浏览器的选区限制 */
    }
  }
}

function closeRuleDialog() {
  const dialogEl = $('rule-dialog');
  if (dialogEl && dialogEl.open) dialogEl.close();
  state.ruleDialog = null;
}

async function saveRuleFromDialog(event) {
  if (event) event.preventDefault();
  const dialog = state.ruleDialog;
  if (!dialog || dialog.busy || !state.bridgeReady) return;
  const parsed = parseRuleEditor();
  dialog.valid = parsed.ok;
  if (!parsed.ok) {
    showRuleDialogErrors(parsed.errors);
    updateRuleDialogControls();
    return;
  }
  const textarea = $('rule-json');
  if (textarea) textarea.removeAttribute('aria-invalid');
  const rule = parsed.value;
  if (dialog.mode === 'edit') {
    const original = state.rules.data[dialog.index];
    if (original && original.__template_key !== undefined && rule.__template_key === undefined) {
      rule.__template_key = original.__template_key;
    }
  }
  const next = (state.rules.data || []).slice();
  if (dialog.mode === 'edit') next[dialog.index] = rule;
  else next.push(rule);
  showRuleDialogErrors([]);
  dialog.busy = true;
  updateRuleDialogControls();
  try {
    const resp = await bridge.apiPost('panel/rules', { rules: next });
    applyRulesResponse(resp, next);
    renderRules();
    const savedMode = dialog.mode;
    closeRuleDialog();
    toast(savedMode === 'edit' ? '规则已保存' : '规则已新增并保存', 'success');
  } catch (err) {
    const msg = errorMessage(err, '规则保存失败');
    showRuleDialogErrors(['保存失败：' + msg]);
    toast('规则保存失败：' + msg, 'error');
  } finally {
    dialog.busy = false;
    if (state.ruleDialog === dialog) updateRuleDialogControls();
  }
}

async function toggleRule(index, enabled, input) {
  if (!state.bridgeReady) {
    input.checked = !enabled;
    return;
  }
  if (state.ruleBusy) {
    input.checked = !enabled;
    toast('请等待当前规则保存完成', 'info');
    return;
  }
  const rules = state.rules.data || [];
  const current = rules[index];
  if (!current) {
    input.checked = !enabled;
    return;
  }
  const next = rules.map(function mapRule(rule, i) {
    if (i !== index) return rule;
    const copy = Object.assign({}, rule);
    copy.enabled = !!enabled;
    return copy;
  });
  state.ruleBusy = true;
  input.disabled = true;
  try {
    const resp = await bridge.apiPost('panel/rules', { rules: next });
    applyRulesResponse(resp, next);
    renderRules();
    toast('已' + (enabled ? '启用' : '停用') + '规则「' + (safeString(current.name) || safeString(current.id) || '未命名') + '」', 'success');
  } catch (err) {
    input.checked = !enabled;
    input.disabled = false;
    toast('规则保存失败：' + errorMessage(err, '未知错误'), 'error');
  } finally {
    state.ruleBusy = false;
  }
}

async function restoreBuiltinRules() {
  if (!state.bridgeReady || state.ruleBusy) return;
  const builtin = Array.isArray(state.rules.builtin) ? state.rules.builtin : [];
  if (!builtin.length) {
    toast('没有可用的内置模板', 'info');
    return;
  }
  const res = await openConfirm({
    title: '恢复内置模板',
    message: '将用 ' + String(builtin.length) + ' 条内置模板覆盖当前 ' + String((state.rules.data || []).length) + ' 条规则，自定义规则与修改会被替换。确定继续？',
    confirmLabel: '恢复模板',
    danger: true
  });
  if (!res.confirmed) return;
  state.ruleBusy = true;
  try {
    const nextRules = cloneJson(builtin);
    const resp = await bridge.apiPost('panel/rules', { rules: nextRules });
    applyRulesResponse(resp, nextRules);
    renderRules();
    toast('已恢复 ' + String(builtin.length) + ' 条内置模板规则', 'success');
  } catch (err) {
    toast('恢复内置模板失败：' + errorMessage(err, '未知错误'), 'error');
  } finally {
    state.ruleBusy = false;
  }
}

function buildRuleCard(rule, index) {
  const actions = describeActions(rule.actions);
  const includeCount = Array.isArray(rule.include_examples) ? rule.include_examples.length : 0;
  const excludeCount = Array.isArray(rule.exclude_examples) ? rule.exclude_examples.length : 0;
  const keywordCount = Array.isArray(rule.keywords) ? rule.keywords.length : 0;
  const sev = SEVERITY_INFO[rule.severity] || { label: safeString(rule.severity) || '未知', tone: 'neutral' };
  const card = createEl('article', { className: 'card rule-card' });

  const head = createEl('div', { className: 'rule-head' });
  const title = createEl('div', { className: 'rule-title' });
  title.appendChild(createEl('h3', { text: safeString(rule.name) || '（未命名规则）' }));
  title.appendChild(createEl('code', { className: 'rule-id', text: safeString(rule.id) || '（无 id）' }));
  head.appendChild(title);

  const switchField = createEl('label', { className: 'switch-field' });
  const switchWrap = createEl('span', { className: 'switch' });
  const input = createEl('input', { className: 'switch-input', attrs: { type: 'checkbox', role: 'switch' } });
  input.checked = rule.enabled === true;
  input.setAttribute('aria-label', '启用规则：' + (safeString(rule.name) || safeString(rule.id) || '未命名规则'));
  input.addEventListener('change', function onRuleToggle() {
    void toggleRule(index, input.checked, input);
  });
  const track = createEl('span', { className: 'switch-track', attrs: { 'aria-hidden': 'true' } });
  track.appendChild(createEl('span', { className: 'switch-thumb' }));
  switchWrap.appendChild(input);
  switchWrap.appendChild(track);
  switchField.appendChild(switchWrap);
  switchField.appendChild(createEl('span', { className: 'switch-text', text: '启用' }));
  head.appendChild(switchField);
  card.appendChild(head);

  const badges = createEl('div', { className: 'rule-badges' });
  badges.appendChild(badge('严重级别：' + sev.label, sev.tone));
  if (actions.length) {
    for (let i = 0; i < actions.length; i += 1) badges.appendChild(createEl('span', { className: 'chip', text: actions[i] }));
  } else {
    badges.appendChild(createEl('span', { className: 'chip', text: '未配置动作（仅判定）' }));
  }
  card.appendChild(badges);

  card.appendChild(createEl('p', { className: 'rule-desc', text: safeString(rule.description) || '（无描述）' }));

  const meta = createEl('div', { className: 'rule-meta' });
  meta.appendChild(createEl('span', { text: '正例 ' + String(includeCount) + ' 条' }));
  meta.appendChild(createEl('span', { text: '反例 ' + String(excludeCount) + ' 条' }));
  meta.appendChild(createEl('span', { text: '关键词 ' + String(keywordCount) + ' 个' }));
  card.appendChild(meta);

  const foot = createEl('div', { className: 'rule-foot' });
  const editBtn = createEl('button', { className: 'btn btn-secondary btn-sm', attrs: { type: 'button' } });
  editBtn.appendChild(icon('edit'));
  editBtn.appendChild(createEl('span', { text: '编辑' }));
  editBtn.addEventListener('click', function onEditRule() {
    openRuleDialog('edit', index);
  });
  foot.appendChild(editBtn);
  card.appendChild(foot);
  return card;
}

function renderRules() {
  const list = $('rules-list');
  if (!list) return;
  clear(list);
  list.removeAttribute('aria-busy');
  const rules = state.rules.data || [];
  const builtin = state.rules.builtin || [];
  const summary = $('rules-summary');
  const restoreBtn = $('rules-restore-btn');
  if (restoreBtn) restoreBtn.disabled = !(builtin.length > 0);
  const addBtn = $('rule-add-btn');
  if (addBtn) addBtn.disabled = false;
  if (summary) {
    if (!rules.length) summary.textContent = '暂无规则';
    else {
      let enabled = 0;
      for (let i = 0; i < rules.length; i += 1) {
        if (rules[i] && rules[i].enabled === true) enabled += 1;
      }
      summary.textContent = '共 ' + String(rules.length) + ' 条规则，已启用 ' + String(enabled) + ' 条';
    }
  }
  if (!rules.length) {
    list.appendChild(emptyState('book', '暂无规则', '点击「新增规则」创建自定义规则，或使用「恢复内置模板」载入内置规则。'));
    return;
  }
  for (let i = 0; i < rules.length; i += 1) list.appendChild(buildRuleCard(rules[i], i));
}

async function loadRules(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  if (options.auto && (state.ruleBusy || isRuleDialogOpen() || isFocusInside($('rules-list')))) return false;
  const my = ++state.seq.rules;
  const list = $('rules-list');
  const summary = $('rules-summary');
  if (!options.silent) {
    state.loaded.rules = false;
    hideErrorBox($('rules-error'));
    if (summary) summary.textContent = '加载中…';
    renderSkeletonList(list, 3);
    const restoreBtn = $('rules-restore-btn');
    if (restoreBtn) restoreBtn.disabled = true;
    const addBtn = $('rule-add-btn');
    if (addBtn) addBtn.disabled = true;
  }
  try {
    const data = await bridge.apiGet('panel/rules');
    if (my !== state.seq.rules) return false;
    const rules = Array.isArray(data && data.rules) ? data.rules.filter(function keep(rule) { return rule && typeof rule === 'object'; }) : [];
    const builtin = Array.isArray(data && data.builtin_rules) ? data.builtin_rules.filter(function keep(rule) { return rule && typeof rule === 'object'; }) : [];
    state.rules = { data: rules, builtin: builtin };
    state.loaded.rules = true;
    hideErrorBox($('rules-error'));
    renderRules();
    return true;
  } catch (err) {
    if (my !== state.seq.rules) return false;
    const msg = errorMessage(err, '加载规则失败');
    showErrorBox($('rules-error'), '规则加载失败：' + msg, function retryRules() {
      void loadRules({ notify: true });
    });
    if (!options.silent) {
      if (list) {
        clear(list);
        list.removeAttribute('aria-busy');
      }
      if (summary) summary.textContent = '';
    }
    if (options.notify) toast('规则加载失败：' + msg, 'error');
    return false;
  }
}

/* ==========================================================================
 * 审核 / 处罚记录
 * ========================================================================== */

function collectResultEntries(results) {
  const entries = [];
  if (results && typeof results === 'object' && !Array.isArray(results)) {
    const order = ['warn', 'recall', 'mute', 'kick'];
    for (let i = 0; i < order.length; i += 1) {
      const key = order[i];
      if (results[key] !== undefined) entries.push({ label: ACTION_LABELS[key] || key, value: results[key] });
    }
    const keys = Object.keys(results);
    for (let i = 0; i < keys.length; i += 1) {
      const key = keys[i];
      if (order.indexOf(key) !== -1 || results[key] === undefined) continue;
      entries.push({ label: ACTION_LABELS[key] || key, value: results[key] });
    }
  } else if (Array.isArray(results)) {
    for (let i = 0; i < results.length; i += 1) entries.push({ label: '动作', value: results[i] });
  }
  return entries;
}

function buildRecordCard(record) {
  const rec = record && typeof record === 'object' ? record : {};
  const isReview = rec.record_type === 'review';
  const dry = rec.dry_run === true;
  const revoked = rec.revoked === true;
  const canRevoke = !isReview && rec.revocable === true && !revoked;
  const card = createEl('article', { className: 'card record-card ' + (isReview ? 'record-review' : 'record-punish') });

  const head = createEl('div', { className: 'record-head' });
  const tags = createEl('div', { className: 'record-tags' });
  tags.appendChild(badge(isReview ? '审核' : '处罚', isReview ? 'info' : 'neutral'));
  if (dry) tags.appendChild(badge('演练', 'accent', 'flask'));
  if (revoked) tags.appendChild(badge('已撤销', 'neutral', 'undo'));
  head.appendChild(tags);
  head.appendChild(createEl('time', { className: 'record-time', text: formatTime(rec.ts) }));
  card.appendChild(head);

  const title = createEl('p', { className: 'record-title' });
  title.appendChild(createEl('span', { className: 'record-nickname', text: safeString(rec.nickname) || '未知成员' }));
  const groupId = rec.group_openid ? String(rec.group_openid) : '';
  if (groupId) title.appendChild(createEl('span', { className: 'record-group', text: ' · ' + groupLabel(groupId) }));
  card.appendChild(title);

  const meta = createEl('div', { className: 'record-meta' });
  meta.appendChild(createEl('span', { text: '规则 ' }));
  const ruleCode = createEl('code', { text: safeString(rec.rule_id) || '—' });
  meta.lastChild.appendChild(ruleCode);
  meta.appendChild(createEl('span', { text: '置信度 ' + formatValue(rec.confidence) }));
  if (rec.violation_index !== undefined && rec.violation_index !== null && rec.violation_index !== '') {
    meta.appendChild(createEl('span', { text: '当日第 ' + formatValue(rec.violation_index) + ' 次违规' }));
  }
  card.appendChild(meta);

  const messageText = safeString(rec.text).trim();
  if (messageText) {
    const msgBox = createEl('div', { className: 'record-msg' });
    msgBox.appendChild(createEl('span', { className: 'record-msg-label', text: '消息内容' }));
    msgBox.appendChild(createEl('p', { className: 'record-msg-text', text: messageText }));
    card.appendChild(msgBox);
  }

  const resultBox = createEl('div', { className: 'record-result' });
  if (isReview) {
    resultBox.appendChild(createEl('span', { className: 'record-result-title', text: '处理结果' }));
    resultBox.appendChild(createEl('span', { className: 'result-value is-ok', text: '放行 / 未处罚' }));
    const reasonText = safeString(rec.reason).trim();
    resultBox.appendChild(createEl('span', { className: 'record-reason', text: '原因：' + (reasonText || '未提供') }));
  } else {
    resultBox.appendChild(createEl('span', { className: 'record-result-title', text: '动作结果' }));
    if (rec.results && typeof rec.results === 'object') {
      const entries = collectResultEntries(rec.results);
      if (entries.length) {
        const lines = createEl('div', { className: 'result-lines' });
        for (let i = 0; i < entries.length; i += 1) {
          const line = createEl('div', { className: 'result-line' });
          line.appendChild(createEl('span', { className: 'result-label', text: entries[i].label + '：' }));
          line.appendChild(createEl('span', {
            className: 'result-value ' + resultTone(entries[i].value),
            text: resultValueText(entries[i].value)
          }));
          lines.appendChild(line);
        }
        resultBox.appendChild(lines);
      } else {
        resultBox.appendChild(createEl('span', { className: 'result-value is-muted', text: '无动作结果明细' }));
      }
    } else if (typeof rec.results === 'string' && rec.results.trim()) {
      resultBox.appendChild(createEl('span', { className: 'result-value is-muted', text: rec.results }));
    } else {
      const fallback = describeActions(rec.actions);
      resultBox.appendChild(createEl('span', {
        className: 'result-value is-muted',
        text: fallback.length ? '动作：' + fallback.join('、') + '（无执行结果明细）' : '无动作结果'
      }));
    }
    if (dry) resultBox.appendChild(createEl('span', { className: 'muted small', text: '演练模式，未实际执行处罚。' }));
    const reasonText = safeString(rec.reason).trim();
    if (reasonText) card.appendChild(resultBox).appendChild(createEl('p', { className: 'record-reason', text: '说明：' + reasonText }));
    else card.appendChild(resultBox);
  }
  if (isReview) card.appendChild(resultBox);

  if (canRevoke) {
    const foot = createEl('div', { className: 'record-foot' });
    const btn = createEl('button', { className: 'btn btn-danger-outline btn-sm', attrs: { type: 'button' } });
    btn.appendChild(icon('undo'));
    btn.appendChild(createEl('span', { text: '撤销处罚' }));
    btn.addEventListener('click', function onRevoke() {
      void revokeRecord(rec);
    });
    foot.appendChild(btn);
    card.appendChild(foot);
  }
  return card;
}

function renderRecords() {
  const list = $('records-list');
  if (!list) return;
  clear(list);
  list.removeAttribute('aria-busy');
  const records = state.records.records || [];
  const total = toCount(state.records.total);
  const summary = $('records-summary');
  if (summary) {
    let text = '共 ' + formatCount(total) + ' 条记录';
    if (records.length) text += '，已显示 ' + String(records.length) + ' 条';
    summary.textContent = text;
  }
  if (!records.length) {
    list.appendChild(emptyState('history', '暂无审核记录', state.selects.records ? '当前筛选群下还没有审核或处罚记录。' : '审核任务执行后会在此记录判定与处罚结果。'));
  } else {
    for (let i = 0; i < records.length; i += 1) list.appendChild(buildRecordCard(records[i]));
  }
  const more = $('records-more');
  if (more) {
    const hasMore = records.length < total;
    more.hidden = !hasMore;
    more.disabled = !!state.records.loadingMore;
    more.textContent = state.records.loadingMore ? '加载中…' : '加载更多';
  }
}

async function loadRecords(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  const append = !!options.append;
  const keepCount = !!options.keepCount;
  if (options.auto && (state.records.revoking || state.records.loadingMore || isFocusInside($('records-list')))) return false;
  if (append && (state.records.loadingMore || state.records.revoking)) return false;

  const currentCount = (state.records.records || []).length;
  const limit = append ? RECORD_PAGE_SIZE : keepCount && currentCount > RECORD_PAGE_SIZE ? Math.min(500, currentCount) : RECORD_PAGE_SIZE;
  const offset = append ? currentCount : 0;
  const my = ++state.seq.records;
  const list = $('records-list');
  const summary = $('records-summary');
  const moreBtn = $('records-more');

  if (append) {
    state.records.loadingMore = true;
    if (moreBtn) {
      moreBtn.disabled = true;
      moreBtn.textContent = '加载中…';
    }
  } else {
    hideErrorBox($('records-error'));
    if (!options.silent) {
      state.loaded.records = false;
      state.records.records = [];
      state.records.total = 0;
      if (summary) summary.textContent = '加载中…';
      if (moreBtn) moreBtn.hidden = true;
      renderSkeletonList(list, 3);
    }
  }

  const params = { limit: limit, offset: offset };
  if (state.selects.records) params.group_openid = state.selects.records;
  try {
    const data = await bridge.apiGet('panel/records', params);
    if (my !== state.seq.records) {
      if (append) {
        state.records.loadingMore = false;
        if (state.loaded.records) renderRecords();
      }
      return false;
    }
    const recs = Array.isArray(data && data.records) ? data.records.filter(function keep(item) { return item && typeof item === 'object'; }) : [];
    const total = data && Number.isFinite(Number(data.total)) ? Number(data.total) : append ? currentCount + recs.length : recs.length;
    if (append) state.records.records = (state.records.records || []).concat(recs);
    else state.records.records = recs;
    state.records.total = total;
    state.records.loadingMore = false;
    state.loaded.records = true;
    hideErrorBox($('records-error'));
    renderRecords();
    return true;
  } catch (err) {
    if (my !== state.seq.records) {
      if (append) {
        state.records.loadingMore = false;
        if (state.loaded.records) renderRecords();
      }
      return false;
    }
    const msg = errorMessage(err, '加载记录失败');
    state.records.loadingMore = false;
    if (append) {
      renderRecords();
      toast('加载更多失败：' + msg, 'error');
    } else {
      showErrorBox($('records-error'), '记录加载失败：' + msg, function retryRecords() {
        void loadRecords({ notify: true });
      });
      if (!options.silent) {
        if (list) {
          clear(list);
          list.removeAttribute('aria-busy');
        }
        if (summary) summary.textContent = '';
      }
      if (options.notify) toast('记录加载失败：' + msg, 'error');
    }
    return false;
  }
}

async function revokeRecord(record) {
  if (!state.bridgeReady || !record || !record.record_id) return;
  if (state.records.revoking) {
    toast('正在处理撤销请求，请稍候', 'info');
    return;
  }
  const nickname = safeString(record.nickname) || '该成员';
  const res = await openConfirm({
    title: '撤销处罚',
    message: '确定撤销对「' + nickname + '」的这条处罚吗？若其正处于禁言状态，将立即解除禁言。此操作不可恢复。',
    confirmLabel: '确认撤销',
    danger: true
  });
  if (!res.confirmed) return;
  state.records.revoking = true;
  try {
    const recordId = String(record.record_id);
    const data = await bridge.apiPost('panel/records/' + encodeURIComponent(recordId) + '/revoke', {});
    const updated = data && data.record && typeof data.record === 'object' ? data.record : null;
    const records = state.records.records || [];
    for (let i = 0; i < records.length; i += 1) {
      if (records[i] && records[i].record_id === record.record_id) {
        records[i] = updated
          ? Object.assign({}, records[i], updated)
          : Object.assign({}, records[i], { revoked: true, revocable: false });
      }
    }
    state.seq.records += 1;
    renderRecords();
    toast('已撤销该条处罚', 'success');
    void loadOverview({ silent: true });
  } catch (err) {
    toast('撤销失败：' + errorMessage(err, '撤销处罚失败'), 'error');
  } finally {
    state.records.revoking = false;
  }
}

/* ==========================================================================
 * 设置
 * ========================================================================== */

function normalizeSettingValue(setting) {
  const type = setting && typeof setting.type === 'string' ? setting.type : 'string';
  const raw = setting ? setting.value : undefined;
  if (type === 'bool') {
    if (typeof raw === 'boolean') return raw;
    if (typeof raw === 'string') return !(raw === '' || raw === 'false' || raw === '0');
    return Boolean(raw);
  }
  if (type === 'int' || type === 'float') {
    const n = Number(raw);
    return Number.isFinite(n) ? n : 0;
  }
  return raw === null || raw === undefined ? '' : String(raw);
}

function setSettingsData(settings) {
  const list = Array.isArray(settings)
    ? settings.filter(function keep(item) { return item && typeof item === 'object' && item.key !== undefined && item.key !== null; })
    : [];
  state.settings.data = list;
  const baseline = new Map();
  for (let i = 0; i < list.length; i += 1) baseline.set(list[i].key, normalizeSettingValue(list[i]));
  state.settings.baseline = baseline;
  state.settings.controls = new Map();
  state.settings.dirty = false;
}

function readBound(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function optionPairs(options) {
  const out = [];
  for (let i = 0; i < options.length; i += 1) {
    const opt = options[i];
    if (opt === null || opt === undefined) continue;
    if (typeof opt === 'object') {
      let value = opt.value;
      if (value === undefined) value = opt.id;
      if (value === undefined) value = opt.key;
      if (value === undefined) value = opt.label;
      const label = opt.label !== undefined ? opt.label : value;
      out.push({
        value: String(value === undefined || value === null ? '' : value),
        label: String(label === undefined || label === null ? '' : label)
      });
    } else {
      out.push({ value: String(opt), label: String(opt) });
    }
  }
  return out;
}

function renderSettingsLoading() {
  const form = $('settings-form');
  if (!form) return;
  clear(form);
  form.setAttribute('aria-busy', 'true');
  for (let i = 0; i < 3; i += 1) {
    const card = createEl('div', { className: 'card settings-group', attrs: { 'aria-hidden': 'true' } });
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-40' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-90' }));
    card.appendChild(createEl('span', { className: 'skeleton skeleton-line w-70' }));
    form.appendChild(card);
  }
  form.appendChild(createEl('span', { className: 'sr-only', text: '加载中…' }));
}

function updateSettingFieldError(control, error) {
  if (!control) return;
  const item = control.closest ? control.closest('.setting-item') : null;
  const errorEl = item ? item.querySelector('.field-error') : null;
  if (error) {
    control.setAttribute('aria-invalid', 'true');
    if (item) item.classList.add('is-invalid');
    if (errorEl) {
      errorEl.textContent = error;
      errorEl.hidden = false;
    }
  } else {
    control.removeAttribute('aria-invalid');
    if (item) item.classList.remove('is-invalid');
    if (errorEl) {
      errorEl.textContent = '';
      errorEl.hidden = true;
    }
  }
}

function readSettingControl(control, setting) {
  const type = setting && typeof setting.type === 'string' ? setting.type : 'string';
  if (!control) return { value: undefined, error: '找不到输入控件' };
  if (control.tagName === 'SELECT') {
    const raw = control.value;
    if (type === 'int') {
      const n = Number(raw);
      return Number.isInteger(n) ? { value: n, error: null } : { value: raw, error: '请选择有效的整数' };
    }
    if (type === 'float') {
      const n = Number(raw);
      return Number.isFinite(n) ? { value: n, error: null } : { value: raw, error: '请选择有效的数字' };
    }
    if (type === 'bool') return { value: raw === 'true' || raw === '1', error: null };
    return { value: raw, error: null };
  }
  if (type === 'bool') return { value: control.checked === true, error: null };
  if (type === 'int' || type === 'float') {
    const raw = control.value.trim();
    if (raw === '') return { value: control.value, error: '请输入数值' };
    const n = Number(raw);
    if (!Number.isFinite(n)) return { value: control.value, error: '请输入有效的数字' };
    if (type === 'int' && !Number.isInteger(n)) return { value: control.value, error: '请输入整数' };
    const min = readBound(setting.min);
    const max = readBound(setting.max);
    if (min !== null && n < min) return { value: control.value, error: '不能小于 ' + String(min) };
    if (max !== null && n > max) return { value: control.value, error: '不能大于 ' + String(max) };
    return { value: n, error: null };
  }
  return { value: control.value, error: null };
}

function computeSettingsDirty() {
  let dirty = false;
  const settings = state.settings.data || [];
  for (let i = 0; i < settings.length; i += 1) {
    const setting = settings[i];
    const control = state.settings.controls.get(setting.key);
    if (!control) continue;
    const result = readSettingControl(control, setting);
    const base = state.settings.baseline.get(setting.key);
    if (result.error || !Object.is(result.value, base)) {
      dirty = true;
      break;
    }
  }
  state.settings.dirty = dirty;
}

function onSettingEdited(event) {
  const control = event && event.currentTarget ? event.currentTarget : event;
  if (!control || state.settings.saving) return;
  const key = control.getAttribute('data-setting-key');
  const settings = state.settings.data || [];
  let setting = null;
  for (let i = 0; i < settings.length; i += 1) {
    if (String(settings[i].key) === key) {
      setting = settings[i];
      break;
    }
  }
  if (!setting) return;
  const result = readSettingControl(control, setting);
  updateSettingFieldError(control, result.error);
  computeSettingsDirty();
}

function buildSettingItem(setting) {
  state.settings.controlSeq += 1;
  const seq = state.settings.controlSeq;
  const id = 'setting-' + String(seq);
  const errorId = 'setting-error-' + String(seq);
  const type = typeof setting.type === 'string' ? setting.type : 'string';
  const rawValue = state.settings.baseline.has(setting.key) ? state.settings.baseline.get(setting.key) : normalizeSettingValue(setting);
  const options = Array.isArray(setting.options) ? setting.options : [];
  const min = readBound(setting.min);
  const max = readBound(setting.max);

  const item = createEl('div', { className: 'setting-item', attrs: { 'data-setting-key': String(setting.key) } });
  const info = createEl('div', { className: 'setting-info' });
  const description = typeof setting.description === 'string' && setting.description.trim() ? setting.description.trim() : String(setting.key);
  const label = createEl('label', { className: 'setting-label', text: description, attrs: { for: id } });
  info.appendChild(label);
  const meta = createEl('p', { className: 'setting-meta' });
  meta.appendChild(createEl('code', { text: String(setting.key) }));
  const typeLabel = type === 'bool' ? '布尔开关' : type === 'int' ? '整数' : type === 'float' ? '小数' : '文本';
  meta.appendChild(createEl('span', { text: typeLabel }));
  if (min !== null && max !== null) meta.appendChild(createEl('span', { text: '范围 ' + String(min) + ' – ' + String(max) }));
  else if (min !== null) meta.appendChild(createEl('span', { text: '不小于 ' + String(min) }));
  else if (max !== null) meta.appendChild(createEl('span', { text: '不大于 ' + String(max) }));
  info.appendChild(meta);
  item.appendChild(info);

  const controlWrap = createEl('div', { className: 'setting-control' });
  let control;

  if (options.length > 0) {
    control = createEl('select', { className: 'select', attrs: { id: id, 'aria-describedby': errorId } });
    const pairs = optionPairs(options);
    const current = String(rawValue);
    let found = false;
    for (let i = 0; i < pairs.length; i += 1) {
      if (pairs[i].value === current) found = true;
      control.appendChild(createEl('option', { text: pairs[i].label, attrs: { value: pairs[i].value } }));
    }
    if (!found) control.appendChild(createEl('option', { text: current === '' ? '（空）' : current, attrs: { value: current } }));
    control.value = current;
    control.addEventListener('change', onSettingEdited);
    controlWrap.appendChild(control);
  } else if (type === 'bool') {
    const sw = createEl('span', { className: 'switch' });
    control = createEl('input', {
      className: 'switch-input',
      attrs: { id: id, type: 'checkbox', role: 'switch', 'aria-describedby': errorId }
    });
    control.checked = rawValue === true;
    const track = createEl('span', { className: 'switch-track', attrs: { 'aria-hidden': 'true' } });
    track.appendChild(createEl('span', { className: 'switch-thumb' }));
    sw.appendChild(control);
    sw.appendChild(track);
    control.addEventListener('change', onSettingEdited);
    controlWrap.appendChild(sw);
  } else if (type === 'int' || type === 'float') {
    control = createEl('input', {
      className: 'input',
      attrs: {
        id: id,
        type: 'number',
        inputmode: type === 'int' ? 'numeric' : 'decimal',
        step: type === 'int' ? '1' : 'any',
        'aria-describedby': errorId
      }
    });
    if (min !== null) control.setAttribute('min', String(min));
    if (max !== null) control.setAttribute('max', String(max));
    control.value = rawValue === null || rawValue === undefined ? '' : String(rawValue);
    control.addEventListener('input', onSettingEdited);
    controlWrap.appendChild(control);
  } else {
    control = createEl('input', {
      className: 'input',
      attrs: { id: id, type: 'text', 'aria-describedby': errorId }
    });
    control.value = rawValue === null || rawValue === undefined ? '' : String(rawValue);
    control.addEventListener('input', onSettingEdited);
    controlWrap.appendChild(control);
  }

  control.setAttribute('data-setting-key', String(setting.key));
  control.setAttribute('data-setting-type', type);
  item.appendChild(controlWrap);

  const errorEl = createEl('p', { className: 'field-error', attrs: { id: errorId, role: 'alert' } });
  errorEl.hidden = true;
  item.appendChild(errorEl);
  state.settings.controls.set(setting.key, control);
  return item;
}

function renderSettings() {
  const form = $('settings-form');
  if (!form) return;
  clear(form);
  form.removeAttribute('aria-busy');
  state.settings.controlSeq = 0;
  state.settings.controls = new Map();
  const settings = state.settings.data || [];
  if (!settings.length) {
    form.appendChild(emptyState('sliders', '暂无可在线修改的设置', '后端未返回可编辑的配置项。'));
    return;
  }
  const groups = new Map();
  for (let i = 0; i < settings.length; i += 1) {
    const setting = settings[i];
    const category = typeof setting.category === 'string' && setting.category.trim() ? setting.category.trim() : '其他';
    if (!groups.has(category)) groups.set(category, []);
    groups.get(category).push(setting);
  }
  groups.forEach(function renderGroup(items, category) {
    const section = createEl('section', { className: 'card settings-group' });
    section.appendChild(createEl('h3', { className: 'settings-group-title', text: category }));
    const list = createEl('div', { className: 'settings-items' });
    for (let i = 0; i < items.length; i += 1) list.appendChild(buildSettingItem(items[i]));
    section.appendChild(list);
    form.appendChild(section);
  });
}

async function loadSettings(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  if (state.settings.loaded && state.settings.dirty) {
    if (options.notify) toast('设置中有未保存的修改，已跳过重新加载', 'info');
    return false;
  }
  if (options.auto && (state.settings.saving || isFocusInside($('settings-form')) || state.settings.dirty)) return false;
  const my = ++state.seq.settings;
  const form = $('settings-form');
  if (!state.settings.loaded && !options.silent) {
    hideErrorBox($('settings-error'));
    renderSettingsLoading();
  }
  try {
    const data = await bridge.apiGet('panel/settings');
    if (my !== state.seq.settings) return false;
    if (state.settings.loaded && state.settings.dirty) return false;
    const settings = Array.isArray(data && data.settings)
      ? data.settings.filter(function keep(item) { return item && typeof item === 'object'; })
      : [];
    setSettingsData(settings);
    state.settings.loaded = true;
    state.loaded.settings = true;
    hideErrorBox($('settings-error'));
    renderSettings();
    return true;
  } catch (err) {
    if (my !== state.seq.settings) return false;
    const msg = errorMessage(err, '加载设置失败');
    showErrorBox($('settings-error'), '设置加载失败：' + msg, function retrySettings() {
      void loadSettings({ notify: true });
    });
    if (!state.settings.loaded && !options.silent && form) {
      clear(form);
      form.removeAttribute('aria-busy');
      form.appendChild(emptyState('sliders', '设置加载失败', '请点击上方错误提示中的「重试」重新加载。'));
    }
    if (options.notify) toast('设置加载失败：' + msg, 'error');
    return false;
  }
}

async function saveSettings(event) {
  if (event) event.preventDefault();
  if (!state.bridgeReady || state.settings.saving) return;
  const settings = state.settings.data || [];
  const payload = {};
  const errors = [];
  let firstInvalid = null;
  for (let i = 0; i < settings.length; i += 1) {
    const setting = settings[i];
    const control = state.settings.controls.get(setting.key);
    if (!control) continue;
    const result = readSettingControl(control, setting);
    updateSettingFieldError(control, result.error);
    if (result.error) {
      errors.push((setting.description || setting.key) + '：' + result.error);
      if (!firstInvalid) firstInvalid = control;
      continue;
    }
    const base = state.settings.baseline.get(setting.key);
    if (!Object.is(result.value, base)) payload[setting.key] = result.value;
  }
  if (errors.length) {
    showErrorBox($('settings-error'), '请修正以下设置项：' + errors.join('；'), null);
    toast('设置保存失败：请修正标红的输入项', 'error');
    if (firstInvalid && typeof firstInvalid.focus === 'function') firstInvalid.focus();
    return;
  }
  if (!Object.keys(payload).length) {
    hideErrorBox($('settings-error'));
    toast('没有需要保存的修改', 'info');
    return;
  }
  state.settings.saving = true;
  const saveBtn = $('settings-save');
  const saveLabel = $('settings-save-label');
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.setAttribute('aria-busy', 'true');
  }
  if (saveLabel) saveLabel.textContent = '保存中…';
  hideErrorBox($('settings-error'));
  try {
    const resp = await bridge.apiPost('panel/settings', payload);
    let applied = false;
    if (resp && Array.isArray(resp.settings)) {
      setSettingsData(resp.settings);
      applied = true;
    } else {
      state.settings.dirty = false;
    }
    if (applied) renderSettings();
    else await loadSettings({ silent: true });
    hideErrorBox($('settings-error'));
    toast('设置已保存', 'success');
    const overviewOk = await loadOverview({ silent: true });
    scheduleAutoRefresh();
    if (!overviewOk) toast('设置已保存，但刷新总览失败，请稍后手动刷新', 'warn');
  } catch (err) {
    const msg = errorMessage(err, '保存设置失败');
    showErrorBox($('settings-error'), '保存失败：' + msg, null);
    toast('保存失败：' + msg, 'error');
  } finally {
    state.settings.saving = false;
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.removeAttribute('aria-busy');
    }
    if (saveLabel) saveLabel.textContent = '保存设置';
  }
}

/* ==========================================================================
 * 测试判定
 * ========================================================================== */

function describeEnabledRules(list) {
  if (Array.isArray(list)) {
    const out = [];
    for (let i = 0; i < list.length; i += 1) {
      const item = list[i];
      if (item === null || item === undefined) continue;
      if (typeof item === 'string' || typeof item === 'number') {
        out.push(String(item));
      } else if (typeof item === 'object') {
        const name = item.name ? String(item.name) : '';
        const id = item.id !== undefined ? item.id : item.rule_id !== undefined ? item.rule_id : '';
        const text = name && id ? name + '（' + String(id) + '）' : name || String(id === null || id === undefined ? '' : id);
        if (text) out.push(text);
      }
    }
    return out;
  }
  if (list && typeof list === 'object') {
    return Object.keys(list)
      .filter(function keep(key) { return list[key]; })
      .map(function mapKey(key) { return String(key); });
  }
  return [];
}

function buildStagePanel(title, tag, value, placeholder) {
  const panel = createEl('section', { className: 'json-panel' });
  const head = createEl('h4');
  head.appendChild(createEl('span', { text: title }));
  head.appendChild(createEl('span', { className: 'chip', text: tag }));
  panel.appendChild(head);
  if (value === null || value === undefined) {
    panel.appendChild(createEl('p', { className: 'json-placeholder', text: placeholder }));
  } else {
    panel.appendChild(createEl('pre', { className: 'json-view', text: prettyJson(value) }));
  }
  return panel;
}

function renderTestResult(data) {
  const container = $('test-result');
  if (!container) return;
  clear(container);
  container.hidden = false;
  const result = data && typeof data === 'object' ? data : {};
  const final = result.final && typeof result.final === 'object' ? result.final : {};
  const isViolation = final.is_violation === true || final.is_violation === 1 || final.is_violation === 'true' || final.is_violation === '1';
  const card = createEl('section', { className: 'result-card ' + (isViolation ? 'is-violation' : 'is-pass') });
  const head = createEl('div', { className: 'result-head' });
  head.appendChild(icon(isViolation ? 'alert' : 'check-circle'));
  head.appendChild(createEl('h3', { text: '最终结论' }));
  head.appendChild(badge(isViolation ? '判定违规' : '判定放行', isViolation ? 'danger' : 'ok', isViolation ? 'alert' : 'check'));
  card.appendChild(head);

  const ruleLabels = describeEnabledRules(result.enabled_rules);
  if (ruleLabels.length) {
    const row = createEl('div', { className: 'chip-row' });
    row.appendChild(createEl('span', { className: 'chip-row-label', text: '参与判定的规则：' }));
    for (let i = 0; i < ruleLabels.length; i += 1) row.appendChild(createEl('span', { className: 'chip', text: ruleLabels[i] }));
    card.appendChild(row);
  }

  const rows = [
    { label: '置信度', value: formatValue(final.confidence), highlight: true },
    { label: '规则', value: formatValue(final.rule_id) },
    { label: '一审结论', value: formatValue(final.stage1_verdict) },
    { label: '原因码', value: formatValue(final.reason_code) },
    { label: '原因', value: formatValue(final.reason) },
    { label: '证据', value: formatEvidence(final.evidence), highlight: true }
  ];
  card.appendChild(kvList(rows));
  container.appendChild(card);

  const jsonGrid = createEl('div', { className: 'json-grid' });
  jsonGrid.appendChild(buildStagePanel('一审 JSON', 'stage1', result.stage1, '未返回一审结果'));
  jsonGrid.appendChild(buildStagePanel('二审 JSON', 'stage2', result.stage2, '未进入二审'));
  container.appendChild(jsonGrid);
}

async function runTestJudge(event) {
  if (event && typeof event.preventDefault === 'function') event.preventDefault();
  if (!state.bridgeReady || state.testBusy) return;
  const textarea = $('test-text');
  const text = textarea ? textarea.value : '';
  const errorEl = $('test-text-error');
  if (!text.trim()) {
    if (errorEl) {
      errorEl.textContent = '请输入要测试的群消息内容';
      errorEl.hidden = false;
    }
    if (textarea) {
      textarea.setAttribute('aria-invalid', 'true');
      textarea.focus();
    }
    return;
  }
  if (errorEl) {
    errorEl.textContent = '';
    errorEl.hidden = true;
  }
  if (textarea) textarea.removeAttribute('aria-invalid');
  hideErrorBox($('test-error'));
  state.testBusy = true;
  const btn = $('test-submit');
  const label = $('test-submit-label');
  if (btn) {
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
  }
  if (label) label.textContent = '判定中…';
  const container = $('test-result');
  if (container) {
    clear(container);
    container.hidden = false;
    const loading = createEl('div', { className: 'test-loading' });
    loading.appendChild(createEl('span', { className: 'spinner', attrs: { 'aria-hidden': 'true' } }));
    loading.appendChild(createEl('span', { text: '正在调用模型进行一审 / 二审判定，请稍候…' }));
    container.appendChild(loading);
  }
  const body = { text: text };
  if (state.selects.test) body.group_openid = state.selects.test;
  try {
    const data = await bridge.apiPost('panel/test-judge', body);
    if (state.disposed) return;
    state.testResult = data && typeof data === 'object' ? data : {};
    renderTestResult(state.testResult);
  } catch (err) {
    if (state.disposed) return;
    const msg = errorMessage(err, '测试判定失败');
    state.testResult = null;
    if (container) {
      clear(container);
      container.hidden = true;
    }
    showErrorBox($('test-error'), '测试判定失败：' + msg, null);
    toast('测试判定失败：' + msg, 'error');
  } finally {
    state.testBusy = false;
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
    }
    if (label) label.textContent = '开始测试';
  }
}

/* ==========================================================================
 * 日志
 * ========================================================================== */

function renderLogs(scrollToBottom) {
  const pre = $('logs-pre');
  const empty = $('logs-empty');
  const summary = $('logs-summary');
  if (!pre) return;
  const logs = Array.isArray(state.logs) ? state.logs : [];
  if (summary) summary.textContent = logs.length ? '共 ' + String(logs.length) + ' 条日志' : '';
  if (!logs.length) {
    pre.hidden = true;
    pre.textContent = '';
    if (empty) {
      clear(empty);
      empty.hidden = false;
      empty.appendChild(icon('terminal', 'empty-icon'));
      empty.appendChild(createEl('p', { className: 'empty-title', text: '暂无日志' }));
      empty.appendChild(createEl('p', { className: 'empty-desc', text: '插件运行后产生的日志会显示在这里。' }));
    }
    return;
  }
  if (empty) {
    empty.hidden = true;
    clear(empty);
  }
  pre.hidden = false;
  pre.textContent = logs.join('\n');
  if (scrollToBottom) pre.scrollTop = pre.scrollHeight;
}

async function loadLogs(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return false;
  const my = ++state.seq.logs;
  const pre = $('logs-pre');
  const empty = $('logs-empty');
  const summary = $('logs-summary');
  if (!options.silent) {
    state.loaded.logs = false;
    hideErrorBox($('logs-error'));
    if (empty) empty.hidden = true;
    if (pre) {
      pre.hidden = false;
      pre.textContent = '加载中…';
    }
    if (summary) summary.textContent = '';
  }
  try {
    const data = await bridge.apiGet('panel/logs', { limit: LOG_LIMIT });
    if (my !== state.seq.logs) return false;
    const logs = Array.isArray(data && data.logs)
      ? data.logs.map(function mapLog(item) { return typeof item === 'string' ? item : safeString(item); })
      : [];
    state.logs = logs;
    state.loaded.logs = true;
    hideErrorBox($('logs-error'));
    renderLogs(true);
    return true;
  } catch (err) {
    if (my !== state.seq.logs) return false;
    const msg = errorMessage(err, '加载日志失败');
    showErrorBox($('logs-error'), '日志加载失败：' + msg, function retryLogs() {
      void loadLogs({ notify: true });
    });
    if (!options.silent) {
      if (pre) {
        pre.hidden = true;
        pre.textContent = '';
      }
      if (empty) empty.hidden = true;
      if (summary) summary.textContent = '';
    }
    if (options.notify) toast('日志加载失败：' + msg, 'error');
    return false;
  }
}

/* ==========================================================================
 * 标签页
 * ========================================================================== */

function tabButtons() {
  return Array.prototype.slice.call(document.querySelectorAll('[role="tab"]'));
}

function getTabButton(tabId) {
  return $('tab-' + tabId);
}

function ensureTabVisible(btn) {
  const list = btn ? btn.parentElement : null;
  if (!list) return;
  const left = btn.offsetLeft - (list.clientWidth - btn.offsetWidth) / 2;
  list.scrollLeft = Math.max(0, left);
}

function applyTabUI(tabId) {
  const buttons = tabButtons();
  for (let i = 0; i < buttons.length; i += 1) {
    const btn = buttons[i];
    const tab = btn.getAttribute('data-tab');
    const active = tab === tabId;
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
    btn.tabIndex = active ? 0 : -1;
    const panel = $('panel-' + tab);
    if (panel) panel.hidden = !active;
  }
  const activeBtn = getTabButton(tabId);
  if (activeBtn) ensureTabVisible(activeBtn);
}

function handleTabKeydown(event) {
  const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
  if (keys.indexOf(event.key) === -1) return;
  event.preventDefault();
  const buttons = tabButtons();
  const current = buttons.indexOf(event.currentTarget);
  if (current === -1) return;
  let next = current;
  if (event.key === 'ArrowRight') next = (current + 1) % buttons.length;
  else if (event.key === 'ArrowLeft') next = (current - 1 + buttons.length) % buttons.length;
  else if (event.key === 'Home') next = 0;
  else if (event.key === 'End') next = buttons.length - 1;
  const target = buttons[next];
  if (target) activateTab(target.getAttribute('data-tab'), { focus: true });
}

function activateTab(tabId, opts) {
  const options = opts || {};
  const target = TAB_IDS.indexOf(tabId) !== -1 ? tabId : 'overview';
  state.currentTab = target;
  applyTabUI(target);
  writeStorage(TAB_STORAGE_KEY, target);
  if (options.focus) {
    const btn = getTabButton(target);
    if (btn) {
      btn.focus();
      ensureTabVisible(btn);
    }
  }
  if (!options.initial && state.bridgeReady) {
    if (target === 'overview') {
      if (!state.loaded.overview) void loadTabForActivation('overview');
      else if (!state.stats7Loaded) void loadStats7({});
    } else if (!state.loaded[target]) {
      void loadTabForActivation(target);
    }
    if (GROUP_AWARE_TABS.indexOf(target) !== -1) void ensureGroups({});
  }
}

/* ==========================================================================
 * 数据加载调度 / 自动刷新
 * ========================================================================== */

function loadTabData(tab, opts) {
  const options = opts || {};
  switch (tab) {
    case 'overview':
      return Promise.all([loadOverview(options), loadStats7(options)]);
    case 'groups':
      return loadGroups(options);
    case 'queue':
      return loadQueue(options);
    case 'rules':
      return loadRules(options);
    case 'records':
      return loadRecords(options);
    case 'settings':
      return loadSettings(options);
    case 'logs':
      return loadLogs(options);
    case 'test':
      state.loaded.test = true;
      return Promise.resolve(true);
    default:
      return Promise.resolve(false);
  }
}

async function loadTabForActivation(tabId) {
  if (!state.bridgeReady) return;
  if (tabId === 'test') {
    state.loaded.test = true;
    return;
  }
  await loadTabData(tabId, {});
}

async function loadInitial() {
  const tab = state.currentTab;
  const jobs = [];
  if (tab === 'groups') {
    jobs.push(loadOverview({}));
    jobs.push(loadGroups({}));
  } else if (tab === 'overview') {
    jobs.push(loadOverview({}));
    jobs.push(loadStats7({}));
    jobs.push(ensureGroups({}));
  } else {
    jobs.push(loadOverview({}));
    if (tab === 'test') state.loaded.test = true;
    else jobs.push(loadTabData(tab, {}));
    if (GROUP_AWARE_TABS.indexOf(tab) !== -1) jobs.push(ensureGroups({}));
  }
  await Promise.allSettled(jobs);
}

async function refreshActive(opts) {
  const options = opts || {};
  if (!state.bridgeReady) return;
  const tab = state.currentTab;
  const common = { silent: true, auto: !!options.auto, notify: !!options.manual };
  const tasks = [loadOverview(common)];
  if (tab === 'overview') {
    tasks.push(loadStats7(common));
  } else if (tab !== 'test') {
    const tabOpts = Object.assign({}, common);
    if (tab === 'records' && options.auto) tabOpts.keepCount = true;
    tasks.push(loadTabData(tab, tabOpts));
  }
  await Promise.allSettled(tasks);
}

function setButtonBusy(btn, busy) {
  if (!btn) return;
  btn.disabled = !!busy;
  btn.classList.toggle('is-loading', !!busy);
  if (busy) btn.setAttribute('aria-busy', 'true');
  else btn.removeAttribute('aria-busy');
}

async function manualRefresh() {
  if (!state.bridgeReady || state.manualRefreshing) return;
  state.manualRefreshing = true;
  const btn = $('refresh-btn');
  setButtonBusy(btn, true);
  try {
    await refreshActive({ manual: true });
  } finally {
    state.manualRefreshing = false;
    setButtonBusy(btn, false);
    scheduleAutoRefresh();
  }
}

function getAutoSeconds() {
  const value = state.overview ? Number(state.overview.auto_refresh_seconds) : NaN;
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function updateAutoHint() {
  const hint = $('auto-refresh-hint');
  if (!hint) return;
  const sec = getAutoSeconds();
  if (!state.overview) {
    hint.textContent = '';
    hint.removeAttribute('title');
    return;
  }
  if (!(sec > 0)) {
    hint.textContent = '后端已关闭';
    hint.setAttribute('title', '后端配置 panel_auto_refresh_seconds 为 0，不会自动刷新');
  } else if (!state.autoEnabled) {
    hint.textContent = '已暂停';
    hint.setAttribute('title', '已手动暂停自动刷新');
  } else {
    hint.textContent = '每 ' + formatDuration(sec);
    hint.setAttribute('title', '每 ' + formatDuration(sec) + ' 自动刷新总览与当前标签');
  }
}

function clearRefreshTimer() {
  if (state.refreshTimer !== null) {
    window.clearTimeout(state.refreshTimer);
    state.refreshTimer = null;
  }
}

function scheduleAutoRefresh() {
  clearRefreshTimer();
  if (state.disposed || !state.bridgeReady || !state.autoEnabled || document.hidden) return;
  const sec = getAutoSeconds();
  if (!(sec > 0)) return;
  state.refreshTimer = window.setTimeout(function onAutoTimer() {
    state.refreshTimer = null;
    void autoRefreshTick();
  }, Math.max(1, sec) * 1000);
}

async function autoRefreshTick() {
  if (state.disposed || document.hidden || !state.bridgeReady) return;
  if (state.autoRunning) return;
  state.autoRunning = true;
  try {
    await refreshActive({ auto: true, manual: false });
  } catch (err) {
    /* 单个加载器已就地显示错误，这里仅保底 */
  } finally {
    state.autoRunning = false;
    scheduleAutoRefresh();
  }
}

function onAutoSwitchChange() {
  const sw = $('auto-refresh-toggle');
  if (!sw) return;
  state.autoEnabled = !!sw.checked;
  writeStorage(AUTO_STORAGE_KEY, state.autoEnabled ? '1' : '0');
  updateAutoHint();
  if (!state.autoEnabled) {
    clearRefreshTimer();
    return;
  }
  if (!state.bridgeReady) return;
  if (getAutoSeconds() > 0 && state.overview && !document.hidden) void autoRefreshTick();
  else scheduleAutoRefresh();
}

function onVisibilityChange() {
  if (state.disposed) return;
  if (document.hidden) {
    clearRefreshTimer();
    return;
  }
  if (!state.bridgeReady || !state.autoEnabled) return;
  if (getAutoSeconds() > 0 && state.overview) void autoRefreshTick();
  else scheduleAutoRefresh();
}

function cleanup() {
  if (state.disposed) return;
  state.disposed = true;
  clearRefreshTimer();
  if (state.countdownTimer !== null) {
    window.clearInterval(state.countdownTimer);
    state.countdownTimer = null;
  }
  transientTimers.forEach(function clearTimer(id) { window.clearTimeout(id); });
  transientTimers.clear();
}

/* ==========================================================================
 * 导出 / 立即审核 / 确认对话框
 * ========================================================================== */

function onConfirmDialogClosed() {
  if (!confirmState) return;
  const current = confirmState;
  confirmState = null;
  const selectEl = $('confirm-select');
  current.resolve({
    confirmed: false,
    selectValue: current.selectRequested && selectEl ? selectEl.value : ''
  });
}

function closeConfirm(confirmed) {
  const dialogEl = $('confirm-dialog');
  if (!dialogEl) return;
  if (!confirmState) {
    if (dialogEl.open) dialogEl.close();
    return;
  }
  const current = confirmState;
  confirmState = null;
  const selectEl = $('confirm-select');
  const selectValue = current.selectRequested && selectEl ? selectEl.value : '';
  if (dialogEl.open) dialogEl.close();
  current.resolve({ confirmed: !!confirmed, selectValue: selectValue });
}

function openConfirm(opts) {
  const options = opts || {};
  const dialogEl = $('confirm-dialog');
  if (!dialogEl) return Promise.resolve({ confirmed: false, selectValue: '' });
  if (confirmState) closeConfirm(false);
  if (dialogEl.open) dialogEl.close();

  const danger = !!options.danger;
  const titleEl = $('confirm-title');
  if (titleEl) titleEl.textContent = options.title || '确认操作';
  const messageEl = $('confirm-message');
  if (messageEl) messageEl.textContent = options.message || '';
  const okBtn = $('confirm-ok-btn');
  if (okBtn) {
    okBtn.textContent = options.confirmLabel || '确认';
    okBtn.classList.toggle('btn-danger', danger);
    okBtn.classList.toggle('btn-primary', !danger);
  }
  const wrap = $('confirm-select-wrap');
  const select = $('confirm-select');
  const labelEl = $('confirm-select-label');
  const hasSelect = !!(options.select && Array.isArray(options.select.options));
  if (wrap && select) {
    clear(select);
    if (hasSelect) {
      if (labelEl) labelEl.textContent = options.select.label || '选择';
      const selectOptions = options.select.options;
      for (let i = 0; i < selectOptions.length; i += 1) {
        const option = selectOptions[i];
        if (!option) continue;
        const value = option.value !== undefined && option.value !== null ? String(option.value) : '';
        const label = option.label !== undefined && option.label !== null ? String(option.label) : value;
        select.appendChild(createEl('option', { text: label, attrs: { value: value } }));
      }
      if (options.select.value !== undefined && options.select.value !== null) select.value = String(options.select.value);
      wrap.hidden = false;
    } else {
      wrap.hidden = true;
    }
  }
  return new Promise(function executor(resolve) {
    confirmState = { resolve: resolve, selectRequested: hasSelect };
    dialogEl.showModal();
    const focusTarget = danger ? $('confirm-cancel-btn') : $('confirm-ok-btn') || $('confirm-cancel-btn');
    if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus();
  });
}

async function exportData() {
  if (!state.bridgeReady || state.exportBusy) return;
  state.exportBusy = true;
  const btn = $('export-btn');
  setButtonBusy(btn, true);
  try {
    const data = await bridge.apiGet('panel/export');
    const json = JSON.stringify(data === undefined ? null : data, null, 2);
    const blob = new Blob([json], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    const now = new Date();
    const stamp = String(now.getFullYear()) + pad2(now.getMonth() + 1) + pad2(now.getDate()) + '-' + pad2(now.getHours()) + pad2(now.getMinutes()) + pad2(now.getSeconds());
    anchor.href = url;
    anchor.download = 'qq-group-guard-export-' + stamp + '.json';
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    later(function revokeUrl() {
      try {
        URL.revokeObjectURL(url);
      } catch (err) {
        /* 忽略 */
      }
    }, 1500);
    toast('已生成导出文件并开始下载', 'success');
  } catch (err) {
    toast('导出失败：' + errorMessage(err, '未知错误'), 'error');
  } finally {
    state.exportBusy = false;
    setButtonBusy(btn, false);
  }
}

async function runNow() {
  if (!state.bridgeReady || state.runBusy) return;
  await ensureGroups({});
  const groups = state.groups.groups || [];
  const selectOptions = [{ value: '', label: '全部群（按全局配置）' }];
  for (let i = 0; i < groups.length; i += 1) {
    const group = groups[i];
    if (!group || !group.group_openid) continue;
    selectOptions.push({ value: String(group.group_openid), label: groupOptionLabel(group) });
  }
  const res = await openConfirm({
    title: '立即审核一轮',
    message: '将立即在后台触发一轮审核任务，不会改变任何处罚配置；任务完成后可在「记录」中查看结果。',
    confirmLabel: '立即审核',
    select: { label: '审核范围', options: selectOptions }
  });
  if (!res.confirmed) return;
  state.runBusy = true;
  const body = {};
  if (res.selectValue) body.group_openid = res.selectValue;
  try {
    await bridge.apiPost('panel/run-now', body);
    toast(res.selectValue ? '已触发群「' + groupLabel(res.selectValue) + '」的审核任务' : '已触发全部群的审核任务', 'success');
  } catch (err) {
    toast('触发审核失败：' + errorMessage(err, '未知错误'), 'error');
  } finally {
    state.runBusy = false;
  }
}

/* ==========================================================================
 * 事件绑定与启动
 * ========================================================================== */

function bind(id, eventName, handler) {
  const el = $(id);
  if (el) el.addEventListener(eventName, handler);
  return el;
}

function applyStoredPrefs() {
  const savedTab = readStorage(TAB_STORAGE_KEY);
  if (savedTab && TAB_IDS.indexOf(savedTab) !== -1) state.currentTab = savedTab;
  const auto = readStorage(AUTO_STORAGE_KEY);
  if (auto === '0') state.autoEnabled = false;
  else if (auto === '1') state.autoEnabled = true;
  const sw = $('auto-refresh-toggle');
  if (sw) sw.checked = state.autoEnabled;
}

function handleBridgeFailure(message) {
  state.bridgeError = message;
  state.bridgeReady = false;
  state.overviewFailed = true;
  const banner = $('fatal-banner');
  if (banner) {
    clear(banner);
    banner.hidden = false;
    banner.appendChild(icon('alert'));
    banner.appendChild(createEl('span', { className: 'alert-text', text: message }));
  }
  renderStatusBadges();
  const grid = $('stats-grid');
  if (grid) grid.removeAttribute('aria-busy');
  const keys = ['pending', 'reviewed', 'violations', 'actions', 'llm', 'interval'];
  for (let i = 0; i < keys.length; i += 1) {
    const valueEl = $('stat-' + keys[i]);
    if (valueEl) valueEl.textContent = '—';
    const subEl = $('stat-' + keys[i] + '-sub');
    if (subEl && keys[i] !== 'interval') subEl.textContent = '不可用';
  }
  const intervalSub = $('stat-interval-sub');
  if (intervalSub) {
    clear(intervalSub);
    intervalSub.appendChild(createEl('span', { attrs: { 'data-countdown': 'labeled' }, text: '—' }));
  }
  const overview = $('overview-content');
  if (overview) {
    clear(overview);
    overview.removeAttribute('aria-busy');
  }
  const btnIds = ['refresh-btn', 'export-btn', 'run-now-btn', 'stats7-refresh', 'groups-refresh', 'queue-refresh', 'records-refresh', 'rules-refresh', 'logs-refresh', 'rule-add-btn', 'settings-save', 'test-submit'];
  for (let i = 0; i < btnIds.length; i += 1) {
    const btn = $(btnIds[i]);
    if (btn) btn.disabled = true;
  }
}

function bootBridge() {
  if (!bridge || typeof bridge.ready !== 'function') {
    handleBridgeFailure('未检测到 AstrBot 插件视图桥接（window.AstrBotPluginView）。请从 AstrBot WebUI 的插件页面打开此面板。');
    return;
  }
  Promise.resolve()
    .then(function waitReady() { return bridge.ready(); })
    .then(function onReady(ctx) {
      if (state.disposed) return null;
      state.ctx = ctx && typeof ctx === 'object' ? ctx : {};
      applyTheme(state.ctx);
      applyTitle(state.ctx);
      state.bridgeReady = true;
      state.overviewFailed = false;
      return loadInitial();
    })
    .then(function afterInitial() {
      if (state.disposed) return;
      scheduleAutoRefresh();
      startCountdownTicker();
      updateAutoHint();
    })
    .catch(function onBootError(err) {
      if (state.disposed) return;
      handleBridgeFailure('面板初始化失败：' + errorMessage(err, '未知错误'));
    });
}

function bindEvents() {
  const tabs = tabButtons();
  for (let i = 0; i < tabs.length; i += 1) {
    (function bindTab(btn) {
      btn.addEventListener('click', function onTabClick() {
        activateTab(btn.getAttribute('data-tab'), { focus: false });
      });
      btn.addEventListener('keydown', handleTabKeydown);
    })(tabs[i]);
  }
  bind('refresh-btn', 'click', function onRefreshClick() { void manualRefresh(); });
  bind('export-btn', 'click', function onExportClick() { void exportData(); });
  bind('auto-refresh-toggle', 'change', onAutoSwitchChange);
  bind('run-now-btn', 'click', function onRunNowClick() { void runNow(); });
  bind('stats7-refresh', 'click', function onStats7Refresh() { void loadStats7({ notify: true }); });
  bind('groups-refresh', 'click', function onGroupsRefresh() { void loadGroups({ notify: true }); });
  bind('queue-refresh', 'click', function onQueueRefresh() { void loadQueue({ notify: true }); });
  bind('records-refresh', 'click', function onRecordsRefresh() { void loadRecords({ notify: true }); });
  bind('rules-refresh', 'click', function onRulesRefresh() { void loadRules({ notify: true }); });
  bind('logs-refresh', 'click', function onLogsRefresh() { void loadLogs({ notify: true }); });
  bind('rule-add-btn', 'click', function onRuleAdd() { openRuleDialog('new', -1); });
  bind('rules-restore-btn', 'click', function onRulesRestore() { void restoreBuiltinRules(); });
  bind('records-more', 'click', function onRecordsMore() { void loadRecords({ append: true }); });
  bind('queue-group', 'change', function onQueueGroupChange(event) {
    state.selects.queue = event.target.value || '';
    void loadQueue({});
  });
  bind('records-group', 'change', function onRecordsGroupChange(event) {
    state.selects.records = event.target.value || '';
    state.records.records = [];
    state.records.total = 0;
    const more = $('records-more');
    if (more) more.hidden = true;
    void loadRecords({});
  });
  bind('test-group', 'change', function onTestGroupChange(event) {
    state.selects.test = event.target.value || '';
  });
  bind('settings-form', 'submit', function onSettingsSubmit(event) { void saveSettings(event); });
  bind('test-form', 'submit', function onTestSubmit(event) { void runTestJudge(event); });

  const testText = $('test-text');
  if (testText) {
    testText.addEventListener('input', function onTestInput() {
      const errorEl = $('test-text-error');
      if (testText.value.trim()) {
        if (errorEl) {
          errorEl.textContent = '';
          errorEl.hidden = true;
        }
        testText.removeAttribute('aria-invalid');
      }
    });
    testText.addEventListener('keydown', function onTestKeydown(event) {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
        event.preventDefault();
        void runTestJudge(null);
      }
    });
  }

  bind('rule-json', 'input', onRuleEditorInput);
  bind('rule-form', 'submit', function onRuleSubmit(event) { void saveRuleFromDialog(event); });
  bind('rule-cancel-btn', 'click', closeRuleDialog);
  bind('rule-dialog-close', 'click', closeRuleDialog);
  const ruleDialog = $('rule-dialog');
  if (ruleDialog) {
    ruleDialog.addEventListener('cancel', function onRuleDialogCancel(event) {
      if (state.ruleDialog && state.ruleDialog.busy) event.preventDefault();
    });
    ruleDialog.addEventListener('close', function onRuleDialogClosed() {
      state.ruleDialog = null;
    });
    ruleDialog.addEventListener('click', function onRuleDialogBackdrop(event) {
      if (event.target !== ruleDialog) return;
      if (state.ruleDialog && state.ruleDialog.busy) return;
      closeRuleDialog();
    });
  }

  bind('confirm-ok-btn', 'click', function onConfirmOk() { closeConfirm(true); });
  bind('confirm-cancel-btn', 'click', function onConfirmCancel() { closeConfirm(false); });
  bind('confirm-close', 'click', function onConfirmClose() { closeConfirm(false); });
  const confirmDialog = $('confirm-dialog');
  if (confirmDialog) {
    confirmDialog.addEventListener('close', onConfirmDialogClosed);
    confirmDialog.addEventListener('click', function onConfirmBackdrop(event) {
      if (event.target === confirmDialog) closeConfirm(false);
    });
  }

  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('pagehide', cleanup);
  window.addEventListener('beforeunload', cleanup);
}

function init() {
  applyStoredPrefs();
  renderOverviewSkeleton();
  applyTabUI(state.currentTab);
  bindEvents();
  renderStatusBadges();
  if (!bridge || typeof bridge.ready !== 'function') {
    handleBridgeFailure('未检测到 AstrBot 插件视图桥接（window.AstrBotPluginView）。请从 AstrBot WebUI 的插件页面打开此面板。');
    return;
  }
  bootBridge();
}

function startPanel() {
  bridge = window.AstrBotPluginView;
  if (!bridge && document.readyState !== 'complete') {
    window.addEventListener('load', startPanel, { once: true });
    return;
  }
  init();
}

startPanel();


