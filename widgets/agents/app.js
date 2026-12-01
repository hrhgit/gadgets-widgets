const AGENTS = ['claude', 'agy', 'codex', 'dsh'];
const AGENT_LABELS = { claude: 'Claude', agy: 'AGY', codex: 'Codex', dsh: 'DSH' };
const AGENT_DEFAULT_APP = {
  claude: 'Claude',
  agy: 'Antigravity',
  codex: 'ChatGPT',
  dsh: 'DeepSeek Harness',
};
const STATUS_RANK = { waiting: 0, error: 1, done: 2, running: 3, idle: 4 };
const DOCK_STATUS_ORDER = ['waiting', 'error', 'done', 'running'];
const STATUS_SHORT = {
  waiting: '待确认',
  error: '异常',
  running: '运行',
  done: '完成',
  idle: '空闲',
};
const STATUS_TEXT = {
  waiting: '待确认',
  error: '异常',
  running: '工作中',
  done: '已完成',
  idle: '空闲',
};

const ICON_COLLAPSE =
  '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7.5L6 4.5l3 3"/></svg>';
const ICON_EXPAND =
  '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5L6 7.5l3-3"/></svg>';
const ICON_SETTINGS =
  '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="6" r="1.75"/><path d="M6 1.4v1.1M6 9.5v1.1M1.4 6h1.1M9.5 6h1.1M2.75 2.75l.8.8M8.45 8.45l.8.8M9.25 2.75l-.8.8M3.55 8.45l-.8.8"/></svg>';

const DEFAULT_SETTINGS = {
  autoCollapse: false,
  collapseMode: 'leave',
  collapseDelay: 3,
  hoverExpand: true,
  showCli: true,
  enabledAgents: { claude: true, agy: true, codex: true, dsh: true },
};

const el = {
  pills: document.getElementById('pills'),
  toggleSettings: document.getElementById('toggle-settings'),
  toggleMini: document.getElementById('toggle-mini'),
  filterBar: document.getElementById('filter-bar'),
  filterLabel: document.getElementById('filter-label'),
  filterReset: document.getElementById('filter-reset'),
  clearDone: document.getElementById('clear-done'),
  listScroll: document.getElementById('list-scroll'),
  settingsView: document.getElementById('settings-view'),
  activeList: document.getElementById('active-list'),
  emptyState: document.getElementById('empty-state'),
  idleSection: document.getElementById('idle-section'),
  idleToggle: document.getElementById('idle-toggle'),
  idleLabel: document.getElementById('idle-label'),
  idleList: document.getElementById('idle-list'),
};

function normalizeSettings(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const enabled = src.enabledAgents && typeof src.enabledAgents === 'object' ? src.enabledAgents : {};
  const enabledAgents = {};
  for (const agent of AGENTS) {
    enabledAgents[agent] = enabled[agent] !== false;
  }
  return {
    autoCollapse: Boolean(src.autoCollapse),
    collapseMode: src.collapseMode === 'idle' ? 'idle' : 'leave',
    collapseDelay: [1, 3, 10].includes(Number(src.collapseDelay)) ? Number(src.collapseDelay) : 3,
    hoverExpand: src.hoverExpand !== false,
    showCli: src.showCli !== false,
    enabledAgents,
  };
}

let settings = normalizeSettings(gadget.state.get('settings', DEFAULT_SETTINGS));
let settingsOpen = false;
let hookBusy = {};
let settingsFeedback = '';
let filterAgent = 'all';
let dismissed = gadget.state.get('dismissed', {});
let idleOpen = Boolean(gadget.state.get('idleOpen', false));
let latestData = null;
let collecting = false;
let pointerInList = false;
let pointerInWindow = Boolean(gadget.hovered);
let autoCollapseTimer = 0;
let hoverExpandTimer = 0;
let collapsedByAuto = false;
let manualCollapseLock = false;
let expandingToSettings = false;
let expandSettingsTimer = 0;
let collapsingToMini = false;
let collapseAnimTimer = 0;
let frozenOrder = [];
let sessionMap = new Map();
let lastRenderSig = '';

function isAgentEnabled(agent) {
  return settings.enabledAgents[agent] !== false;
}

function isCliSession(session) {
  return Boolean(
    session
      && (session.is_cli || session.tty || (session.source_label && /CLI|子代理/.test(session.source_label)))
  );
}

function isSessionVisible(session) {
  return isAgentEnabled(session.agent) && !isDismissed(session) && (settings.showCli || !isCliSession(session));
}

function saveSettings(patch) {
  settings = normalizeSettings({ ...settings, ...patch });
  gadget.state.set('settings', settings);
  clearTimeout(autoCollapseTimer);
  autoCollapseTimer = 0;
  lastRenderSig = '';
  render();
  if (settingsOpen) renderSettings();
  evaluateAutoCollapse();
}

function isMiniMode() {
  return window.innerHeight <= 64;
}

function syncToggleButton() {
  const mini = isMiniMode();
  el.toggleMini.innerHTML = mini ? ICON_EXPAND : ICON_COLLAPSE;
  const label = mini ? '展开面板' : '收起为精简条';
  el.toggleMini.title = label;
  el.toggleMini.setAttribute('aria-label', label);
  el.toggleMini.setAttribute('aria-pressed', String(mini));
}

function expandFromMini() {
  clearTimeout(autoCollapseTimer);
  autoCollapseTimer = 0;
  clearTimeout(hoverExpandTimer);
  hoverExpandTimer = 0;
  clearTimeout(collapseAnimTimer);
  collapseAnimTimer = 0;
  collapsingToMini = false;
  collapsedByAuto = false;
  const saved = gadget.state.get('expandedSize', { width: 320, height: 280 });
  const w = window.innerWidth >= 260
    ? Math.round(window.innerWidth)
    : Math.max(320, Number(saved && saved.width) || 320);
  const h = Number(saved && saved.height) > 120 ? Math.round(saved.height) : 280;
  gadget.resize(w, h);
}

function collapseToMini({ manual }) {
  clearTimeout(autoCollapseTimer);
  autoCollapseTimer = 0;
  clearTimeout(hoverExpandTimer);
  hoverExpandTimer = 0;
  clearTimeout(expandSettingsTimer);
  expandSettingsTimer = 0;
  clearTimeout(collapseAnimTimer);
  collapseAnimTimer = 0;
  expandingToSettings = false;
  if (settingsOpen) {
    setSettingsOpen(false);
  }
  if (window.innerHeight > 120) {
    const w = Math.round(window.innerWidth);
    const h = Math.round(window.innerHeight);
    gadget.state.set('expandedSize', { width: w, height: h });
  }
  collapsedByAuto = !manual;
  manualCollapseLock = manual;
  collapsingToMini = true;
  collapseAnimTimer = setTimeout(() => {
    collapsingToMini = false;
    collapseAnimTimer = 0;
  }, 600);
  gadget.resize(Math.round(window.innerWidth), 48);
}

function hasActiveWork() {
  if (!latestData || !Array.isArray(latestData.sessions)) return false;
  return latestData.sessions.some((s) => isSessionVisible(s) && s.status !== 'idle');
}

function hasUrgentWork() {
  if (!latestData || !Array.isArray(latestData.sessions)) return false;
  return latestData.sessions.some(
    (s) => isSessionVisible(s) && (s.status === 'waiting' || s.status === 'error')
  );
}

function evaluateAutoCollapse() {
  if (hasUrgentWork()) {
    clearTimeout(autoCollapseTimer);
    autoCollapseTimer = 0;
    if (isMiniMode() && collapsedByAuto && !manualCollapseLock) {
      expandFromMini();
    }
    return;
  }

  if (!settings.autoCollapse || settingsOpen || document.hidden) {
    clearTimeout(autoCollapseTimer);
    autoCollapseTimer = 0;
    return;
  }

  if (settings.collapseMode === 'idle') {
    if (hasActiveWork()) {
      clearTimeout(autoCollapseTimer);
      autoCollapseTimer = 0;
      if (isMiniMode() && collapsedByAuto && !manualCollapseLock) {
        expandFromMini();
      }
      return;
    }
  }

  if (isMiniMode() || pointerInWindow) {
    clearTimeout(autoCollapseTimer);
    autoCollapseTimer = 0;
    return;
  }

  if (!autoCollapseTimer) {
    const delayMs = settings.collapseDelay * 1000;
    autoCollapseTimer = setTimeout(() => {
      autoCollapseTimer = 0;
      if (!settings.autoCollapse || settingsOpen || document.hidden || isMiniMode() || pointerInWindow) return;
      if (hasUrgentWork()) return;
      if (settings.collapseMode === 'idle' && hasActiveWork()) return;
      collapseToMini({ manual: false });
    }, delayMs);
  }
}

function setSettingsOpen(open) {
  const wantOpen = Boolean(open);
  clearTimeout(expandSettingsTimer);
  expandSettingsTimer = 0;
  if (wantOpen && isMiniMode()) {
    expandingToSettings = true;
    expandSettingsTimer = setTimeout(() => {
      expandingToSettings = false;
      expandSettingsTimer = 0;
    }, 600);
    expandFromMini();
  } else if (!wantOpen) {
    expandingToSettings = false;
  }
  settingsOpen = wantOpen;
  el.toggleSettings.classList.toggle('is-active', settingsOpen);
  el.toggleSettings.setAttribute('aria-pressed', String(settingsOpen));
  el.toggleSettings.title = settingsOpen ? '返回列表' : '设置';
  el.listScroll.hidden = settingsOpen;
  el.settingsView.hidden = !settingsOpen;
  settingsFeedback = '';
  if (settingsOpen) {
    clearTimeout(autoCollapseTimer);
    autoCollapseTimer = 0;
    clearTimeout(hoverExpandTimer);
    hoverExpandTimer = 0;
    renderSettings();
  } else {
    evaluateAutoCollapse();
  }
}

function makeIcon(agent, variant = 'dock') {
  const wrap = document.createElement('span');
  wrap.className = `ico-wrap ico-${variant}`;

  if (agent === 'codex') {
    const pic = document.createElement('picture');
    const srcDark = document.createElement('source');
    srcDark.media = '(prefers-color-scheme: dark)';
    srcDark.srcset = 'icons/codex-dark.png';
    const img = document.createElement('img');
    img.src = 'icons/codex-light.png';
    img.alt = 'Codex';
    pic.append(srcDark, img);
    wrap.appendChild(pic);
  } else {
    const img = document.createElement('img');
    img.src = `icons/${agent}.png`;
    img.alt = AGENT_LABELS[agent] || agent;
    wrap.appendChild(img);
  }
  return wrap;
}

function formatClock(sec) {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad = (n) => String(n).padStart(2, '0');
  if (h > 0) return `${h}:${pad(m)}:${pad(rem)}`;
  return `${pad(m)}:${pad(rem)}`;
}

function formatAgo(sec) {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return '刚刚';
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h`;
}

function formatTimeCol(session, nowSec) {
  const since = session.status_since || session.updated_at || nowSec;
  const elapsed = Math.max(0, nowSec - since);
  const ago = formatAgo(elapsed);
  const agoText = ago === '刚刚' ? '刚刚' : `${ago}前`;

  if (session.status === 'waiting') {
    const waitText = elapsed < 60 ? `等 ${Math.max(1, Math.floor(elapsed))}s` : `等 ${ago}`;
    return { text: waitText, cls: 'is-warn' };
  }
  if (session.status === 'error') return { text: agoText, cls: 'is-err' };
  if (session.status === 'running') {
    const silent = Math.max(0, nowSec - (session.updated_at || since));
    if (silent >= 300) return { text: `静默 ${Math.floor(silent / 60)}m`, cls: 'is-warn' };
    return { text: formatClock(elapsed), cls: 'is-live' };
  }
  if (session.status === 'done') return { text: agoText, cls: 'is-done' };
  return { text: '空闲', cls: 'is-muted' };
}

function isDismissed(session) {
  if (session.status === 'running' || session.status === 'waiting') return false;
  const ts = dismissed[session.id];
  return typeof ts === 'number' && (session.updated_at || 0) <= ts;
}

function dismissSession(session) {
  dismissed[session.id] = session.updated_at || Date.now() / 1000;
  const entries = Object.entries(dismissed).sort((a, b) => b[1] - a[1]).slice(0, 60);
  dismissed = Object.fromEntries(entries);
  gadget.state.set('dismissed', dismissed);
  lastRenderSig = '';
  render();
}

function clearAllDone(sessions) {
  for (const s of sessions) {
    if (s.status === 'done') {
      dismissed[s.id] = s.updated_at || Date.now() / 1000;
    }
  }
  const entries = Object.entries(dismissed).sort((a, b) => b[1] - a[1]).slice(0, 60);
  dismissed = Object.fromEntries(entries);
  gadget.state.set('dismissed', dismissed);
  lastRenderSig = '';
  render();
}

function sortSessions(list) {
  if (pointerInList && frozenOrder.length) {
    const pos = new Map(frozenOrder.map((id, idx) => [id, idx]));
    const next = [...list].sort((a, b) => {
      const pa = pos.has(a.id) ? pos.get(a.id) : 1e9;
      const pb = pos.has(b.id) ? pos.get(b.id) : 1e9;
      if (pa !== pb) return pa - pb;
      const ra = STATUS_RANK[a.status] ?? 9;
      const rb = STATUS_RANK[b.status] ?? 9;
      if (ra !== rb) return ra - rb;
      if (a.status === 'done' || a.status === 'idle') {
        return (b.updated_at || 0) - (a.updated_at || 0);
      }
      return (a.started_at || 0) - (b.started_at || 0);
    });
    frozenOrder = next.map((s) => s.id);
    return next;
  }

  const sorted = [...list].sort((a, b) => {
    const ra = STATUS_RANK[a.status] ?? 9;
    const rb = STATUS_RANK[b.status] ?? 9;
    if (ra !== rb) return ra - rb;
    if (a.status === 'done' || a.status === 'idle') {
      return (b.updated_at || 0) - (a.updated_at || 0);
    }
    return (a.started_at || 0) - (b.started_at || 0);
  });
  frozenOrder = sorted.map((s) => s.id);
  return sorted;
}

async function execAction(name, payload) {
  try {
    await gadget.exec(name, { input: JSON.stringify(payload) });
  } catch (err) {
    console.warn(`action ${name} failed:`, err);
  }
}

function targetAppFor(session) {
  return session.app_name || AGENT_DEFAULT_APP[session.agent] || 'Terminal';
}

function hasDirectJump(session) {
  if (session.deep_link || session.jump_session_id) return 'session';
  if (session.tty && ['Ghostty', 'Terminal', 'iTerm', 'iTerm2'].includes(targetAppFor(session))) {
    return 'tab';
  }
  return 'app';
}

let lastLaunchId = '';
let lastLaunchAt = 0;

function openSessionApp(session, itemEl) {
  const now = Date.now();
  if (lastLaunchId === session.id && now - lastLaunchAt < 350) return;
  lastLaunchId = session.id;
  lastLaunchAt = now;

  if (itemEl) {
    itemEl.classList.add('is-launching');
    setTimeout(() => itemEl.classList.remove('is-launching'), 220);
  }
  execAction('focus', {
    app: targetAppFor(session),
    tty: session.tty || '',
    agent: session.agent || '',
    deep_link: session.deep_link || '',
    session_id: session.jump_session_id || '',
  });
  if (session.status === 'done') {
    setTimeout(() => dismissSession(session), 220);
  }
}

function titleWords(str) {
  return str
    .split(/[-_\s]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase())
    .join(' ');
}

function formatModelInfo(rawModel, rawEffort) {
  let m = String(rawModel || '').trim();
  if (!m || m.startsWith('<') || /^(auto|default|profile-default|unknown)$/i.test(m)) {
    return null;
  }

  m = m.replace(/^(?:[a-z0-9._-]+[/:])+/i, '');
  m = m.replace(/-20\d{6}$/, '');
  m = m.replace(/-tiered(?=-|$)/gi, '');

  let embeddedEffort = '';
  const effMatch = m.match(/-(ultra|xhigh|high|medium|med|low|max|minimal)$/i);
  if (effMatch) {
    embeddedEffort = effMatch[1];
    m = m.slice(0, effMatch.index);
  }

  let effort = (embeddedEffort || String(rawEffort || '')).trim().toLowerCase();
  if (effort === 'med') effort = 'medium';
  if (!effort || /^(none|default|auto)$/i.test(effort)) {
    effort = '';
  }

  let base = m;
  const claudeMajMin = m.match(/^claude-([a-z]+)-(\d+)-(\d+)(.*)$/i);
  const claudeSingle = !claudeMajMin && m.match(/^claude-([a-z]+)-(\d+(?:\.\d+)?)$/i);
  const geminiMatch = m.match(/^gemini-(\d+(?:\.\d+)?)-(.+)$/i);
  const gptMatch = m.match(/^gpt-(\d+(?:\.\d+)?)(?:-(.+))?$/i);
  const deepseekMatch = m.match(/^deepseek-(.+)$/i);

  if (claudeMajMin) {
    const fam = claudeMajMin[1].charAt(0).toUpperCase() + claudeMajMin[1].slice(1).toLowerCase();
    const rest = claudeMajMin[4] ? ` ${titleWords(claudeMajMin[4])}` : '';
    base = `${fam} ${claudeMajMin[2]}.${claudeMajMin[3]}${rest}`;
  } else if (claudeSingle) {
    const fam = claudeSingle[1].charAt(0).toUpperCase() + claudeSingle[1].slice(1).toLowerCase();
    base = `${fam} ${claudeSingle[2]}`;
  } else if (geminiMatch) {
    base = `Gemini ${geminiMatch[1]} ${titleWords(geminiMatch[2])}`;
  } else if (gptMatch) {
    const rest = gptMatch[2] ? ` ${titleWords(gptMatch[2])}` : '';
    base = `GPT-${gptMatch[1]}${rest}`;
  } else if (deepseekMatch) {
    const parts = deepseekMatch[1]
      .split(/[-_\s]+/)
      .filter(Boolean)
      .map((w) => (/^v\d/i.test(w) ? w.toLowerCase() : w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()));
    base = `DeepSeek ${parts.join(' ')}`;
  }

  return {
    label: effort ? `${base} · ${effort}` : base,
    tooltip: effort ? `模型: ${base} (${effort})` : `模型: ${base}`,
  };
}

function buildRowTooltip(session) {
  const app = targetAppFor(session);
  const mode = hasDirectJump(session);
  const lead = mode === 'session'
    ? `点击跳转到会话 · ${app}`
    : mode === 'tab'
      ? `点击切换到 ${app} 标签页`
      : `点击打开 ${app}`;
  const modelInfo = formatModelInfo(session.model, session.effort);
  const cwd = session.cwd ? session.cwd.replace(/^\/Users\/[^/]+/, '~') : '';
  return [lead, modelInfo ? modelInfo.tooltip : '', cwd].filter(Boolean).join(' · ');
}

const activeCardNodes = new Map();
const idleRowNodes = new Map();

function syncProp(elNode, prop, value) {
  if (elNode[prop] !== value) elNode[prop] = value;
}

function syncAttr(elNode, attr, value) {
  if (elNode.getAttribute(attr) !== value) elNode.setAttribute(attr, value);
}

function syncAgentIcon(entry, agent) {
  if (entry.agent === agent) return;
  const nextIco = makeIcon(agent, entry.icoVariant);
  entry.ico.replaceWith(nextIco);
  entry.ico = nextIco;
  entry.agent = agent;
}

function reconcileKeyedList(listEl, nodeMap, items, getOrCreate, patch, nowSec) {
  const keepIds = new Set(items.map((s) => s.id));
  for (const [id, entry] of nodeMap.entries()) {
    if (!keepIds.has(id)) {
      entry.li.remove();
      nodeMap.delete(id);
    }
  }
  items.forEach((session, idx) => {
    const entry = getOrCreate(session);
    patch(entry, session, nowSec);
    const current = listEl.children[idx];
    if (current !== entry.li) {
      listEl.insertBefore(entry.li, current || null);
    }
  });
}

function getOrCreateActiveCard(session) {
  let entry = activeCardNodes.get(session.id);
  if (entry) return entry;

  const li = document.createElement('li');
  li.className = `active-card st-${session.status}`;

  const row = document.createElement('div');
  row.className = 'card-head';

  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'row-trigger';
  trigger.dataset.sid = session.id;

  const dot = document.createElement('i');
  dot.className = `st-dot st-${session.status}`;
  dot.setAttribute('data-allow-overflow', '');

  const ico = makeIcon(session.agent, 'row');

  const body = document.createElement('div');
  body.className = 'row-body';

  const top = document.createElement('div');
  top.className = 'row-top';

  const title = document.createElement('span');
  title.className = 'card-title';

  const timer = document.createElement('span');
  timer.className = 'row-time';
  timer.dataset.sid = session.id;

  top.append(title, timer);

  const sub = document.createElement('div');
  sub.className = 'card-sub';

  const statusTag = document.createElement('span');
  statusTag.className = 'tag-status';
  statusTag.hidden = true;

  const subText = document.createElement('span');
  subText.className = 'row-action-text';

  sub.append(statusTag, subText);

  const meta = document.createElement('div');
  meta.className = 'card-meta';

  const proj = document.createElement('span');
  proj.className = 'card-project';

  const subTag = document.createElement('span');
  subTag.className = 'tag-sub';
  subTag.textContent = 'SUB';
  subTag.hidden = true;

  const cliTag = document.createElement('span');
  cliTag.className = 'tag-cli';
  cliTag.textContent = 'CLI';
  cliTag.hidden = true;

  const modelTag = document.createElement('span');
  modelTag.className = 'tag-model';
  modelTag.hidden = true;

  meta.append(proj, subTag, cliTag, modelTag);
  body.append(top, sub, meta);
  trigger.append(dot, ico, body);

  const quick = document.createElement('div');
  quick.className = 'row-quick';
  quick.hidden = true;

  const quickBtn = document.createElement('button');
  quickBtn.type = 'button';
  quickBtn.className = 'icon-btn';
  quickBtn.textContent = '✓';

  entry = {
    li,
    row,
    trigger,
    dot,
    ico,
    icoVariant: 'row',
    agent: session.agent,
    title,
    timer,
    statusTag,
    subText,
    proj,
    subTag,
    cliTag,
    modelTag,
    quick,
    quickBtn,
    session,
  };

  quickBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    dismissSession(entry.session);
  });
  quick.appendChild(quickBtn);

  row.append(trigger, quick);
  li.appendChild(row);
  activeCardNodes.set(session.id, entry);
  return entry;
}

function patchActiveCard(entry, session, nowSec) {
  entry.session = session;
  syncAgentIcon(entry, session.agent);

  const launching = entry.li.classList.contains('is-launching') ? ' is-launching' : '';
  syncProp(entry.li, 'className', `active-card st-${session.status}${launching}`);
  syncProp(entry.trigger, 'title', buildRowTooltip(session));
  syncProp(entry.dot, 'className', `st-dot st-${session.status}`);

  const titleText = session.title || session.project || AGENT_LABELS[session.agent];
  syncProp(entry.title, 'textContent', titleText);

  const tInfo = formatTimeCol(session, nowSec);
  syncProp(entry.timer, 'className', `row-time ${tInfo.cls}`);
  syncProp(entry.timer, 'textContent', tInfo.text);

  const source = session.project || AGENT_LABELS[session.agent];
  if (session.status === 'done') {
    const rawAct = (session.action || '').trim();
    const isGenericDone = !rawAct || /^(?:近期)?已完成$|^完成$/.test(rawAct);
    syncProp(entry.statusTag, 'hidden', false);
    syncProp(entry.statusTag, 'className', 'tag-status st-done');
    syncProp(entry.statusTag, 'textContent', isGenericDone ? '已完成' : STATUS_SHORT.done);
    syncProp(entry.subText, 'hidden', isGenericDone);
    if (!isGenericDone) {
      syncProp(entry.subText, 'textContent', rawAct);
    }
  } else {
    if (session.status === 'waiting' || session.status === 'error') {
      syncProp(entry.statusTag, 'hidden', false);
      syncProp(entry.statusTag, 'className', `tag-status st-${session.status}`);
      syncProp(entry.statusTag, 'textContent', STATUS_SHORT[session.status]);
    } else {
      syncProp(entry.statusTag, 'hidden', true);
    }
    const act = session.action || STATUS_TEXT[session.status] || '';
    syncProp(entry.subText, 'hidden', false);
    syncProp(entry.subText, 'textContent', act || source);
  }

  syncProp(entry.proj, 'textContent', source);
  syncProp(entry.subTag, 'hidden', !session.subagent);
  syncProp(entry.cliTag, 'hidden', !isCliSession(session));

  const modelInfo = formatModelInfo(session.model, session.effort);
  syncProp(entry.modelTag, 'hidden', !modelInfo);
  if (modelInfo) {
    syncProp(entry.modelTag, 'textContent', modelInfo.label);
  }

  if (session.status === 'done' || session.status === 'error') {
    const qTitle = session.status === 'done' ? '标为已读' : '隐藏此异常';
    syncProp(entry.quick, 'hidden', false);
    syncProp(entry.quickBtn, 'title', qTitle);
    syncAttr(entry.quickBtn, 'aria-label', qTitle);
  } else {
    syncProp(entry.quick, 'hidden', true);
  }
}

function renderActiveList(activeItems, nowSec) {
  el.activeList.hidden = activeItems.length === 0;
  reconcileKeyedList(el.activeList, activeCardNodes, activeItems, getOrCreateActiveCard, patchActiveCard, nowSec);
}

function getOrCreateIdleRow(session) {
  let entry = idleRowNodes.get(session.id);
  if (entry) return entry;

  const li = document.createElement('li');
  li.className = `done-row st-${session.status}`;

  const row = document.createElement('div');
  row.className = 'done-head';

  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'row-trigger';
  trigger.dataset.sid = session.id;

  const dot = document.createElement('i');
  dot.className = `st-dot st-${session.status}`;
  dot.setAttribute('data-allow-overflow', '');

  const ico = makeIcon(session.agent, 'quiet');

  const body = document.createElement('div');
  body.className = 'row-body';

  const top = document.createElement('div');
  top.className = 'row-top';

  const title = document.createElement('span');
  title.className = 'done-title';

  const timeEl = document.createElement('span');
  timeEl.className = 'done-time';
  timeEl.dataset.sid = session.id;

  top.append(title, timeEl);

  const sub = document.createElement('div');
  sub.className = 'done-sub';

  const subTag = document.createElement('span');
  subTag.className = 'tag-sub is-quiet';
  subTag.textContent = 'SUB';
  subTag.hidden = true;

  const cliTag = document.createElement('span');
  cliTag.className = 'tag-cli is-quiet';
  cliTag.textContent = 'CLI';
  cliTag.hidden = true;

  const subText = document.createElement('span');
  subText.className = 'row-action-text';

  const modelTag = document.createElement('span');
  modelTag.className = 'tag-model is-quiet';
  modelTag.hidden = true;

  sub.append(subTag, cliTag, subText, modelTag);
  body.append(top, sub);
  trigger.append(dot, ico, body);

  row.appendChild(trigger);
  li.appendChild(row);

  entry = {
    li,
    trigger,
    dot,
    ico,
    icoVariant: 'quiet',
    agent: session.agent,
    title,
    timeEl,
    subTag,
    cliTag,
    subText,
    modelTag,
  };
  idleRowNodes.set(session.id, entry);
  return entry;
}

function patchIdleRow(entry, session, nowSec) {
  syncAgentIcon(entry, session.agent);

  const launching = entry.li.classList.contains('is-launching') ? ' is-launching' : '';
  syncProp(entry.li, 'className', `done-row st-${session.status}${launching}`);
  syncProp(entry.trigger, 'title', buildRowTooltip(session));
  syncProp(entry.dot, 'className', `st-dot st-${session.status}`);

  const titleText = session.title || session.project || AGENT_LABELS[session.agent];
  syncProp(entry.title, 'textContent', titleText);

  const tInfo = formatTimeCol(session, nowSec);
  syncProp(entry.timeEl, 'textContent', tInfo.text);

  syncProp(entry.subTag, 'hidden', !session.subagent);
  syncProp(entry.cliTag, 'hidden', !isCliSession(session));

  const source = session.project || AGENT_LABELS[session.agent];
  const act = session.action || STATUS_TEXT[session.status] || '';
  syncProp(entry.subText, 'textContent', act && act !== source ? `${source} · ${act}` : source);

  const modelInfo = formatModelInfo(session.model, session.effort);
  syncProp(entry.modelTag, 'hidden', !modelInfo);
  if (modelInfo) {
    syncProp(entry.modelTag, 'textContent', modelInfo.label);
  }
}

function renderIdleList(idleItems, nowSec) {
  reconcileKeyedList(el.idleList, idleRowNodes, idleItems, getOrCreateIdleRow, patchIdleRow, nowSec);
}

const dockNodes = new Map();

function getOrCreateDockItem(agent) {
  let entry = dockNodes.get(agent);
  if (entry) return entry;

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.dataset.agent = agent;

  const host = document.createElement('span');
  host.className = 'dock-icon-host';
  host.setAttribute('data-allow-overflow', '');
  host.appendChild(makeIcon(agent, 'dock'));
  btn.appendChild(host);

  entry = { btn, host, ring: null, badge: null, activeCount: 0 };
  btn.addEventListener('click', () => {
    if (settingsOpen) {
      setSettingsOpen(false);
      filterAgent = agent;
      frozenOrder = [];
      lastRenderSig = '';
      render();
      return;
    }
    if (isMiniMode()) {
      filterAgent = entry.activeCount > 0 ? agent : 'all';
      frozenOrder = [];
      lastRenderSig = '';
      expandFromMini();
      render();
      return;
    }
    filterAgent = filterAgent === agent ? 'all' : agent;
    frozenOrder = [];
    lastRenderSig = '';
    render();
  });

  dockNodes.set(agent, entry);
  return entry;
}

function renderDock(sessions, agentsMeta) {
  const enabledList = AGENTS.filter(isAgentEnabled);
  el.pills.classList.toggle('has-filter', filterAgent !== 'all');
  if (enabledList.length === 0) {
    if (el.pills.children.length === 1 && el.pills.firstElementChild.classList.contains('dock-empty')) {
      return;
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'dock-empty';
    btn.textContent = '已隐藏全部 · 设置';
    btn.addEventListener('click', () => setSettingsOpen(true));
    el.pills.replaceChildren(btn);
    return;
  }

  const enabledSet = new Set(enabledList);
  for (const child of Array.from(el.pills.children)) {
    const a = child.dataset && child.dataset.agent;
    if (!a || !enabledSet.has(a)) {
      child.remove();
    }
  }

  enabledList.forEach((agent, idx) => {
    const meta = (agentsMeta && agentsMeta[agent]) || {};
    const owned = sessions.filter((s) => s.agent === agent);
    const counts = { waiting: 0, error: 0, done: 0, running: 0 };
    for (const s of owned) {
      if (s.status in counts) counts[s.status] += 1;
    }
    const activeCount = counts.waiting + counts.error + counts.done + counts.running;
    const topStatus = DOCK_STATUS_ORDER.find((st) => counts[st] > 0) || 'idle';
    const badgeCount = topStatus !== 'idle' ? counts[topStatus] : 0;
    const showRunningRing = counts.running > 0;

    const entry = getOrCreateDockItem(agent);
    entry.activeCount = activeCount;

    const selected = filterAgent === agent;
    const isQuiet = activeCount === 0;
    const nextBtnClass = `dock-item${selected ? ' is-selected' : ''}${isQuiet ? ' is-quiet' : ' has-activity'}`;
    if (entry.btn.className !== nextBtnClass) {
      entry.btn.className = nextBtnClass;
    }

    const statusParts = DOCK_STATUS_ORDER
      .filter((st) => counts[st] > 0)
      .map((st) => `${counts[st]} ${STATUS_TEXT[st]}`);
    const statusDesc = statusParts.length
      ? statusParts.join(' · ')
      : meta.app_running
        ? '应用运行中，空闲'
        : '空闲';
    const label = `${AGENT_LABELS[agent]} · ${statusDesc}${meta.hook_ready === false ? ' · 未装 hook' : ''}`;
    if (entry.btn.title !== label) entry.btn.title = label;
    if (entry.btn.getAttribute('aria-label') !== label) entry.btn.setAttribute('aria-label', label);
    const pressedStr = String(selected);
    if (entry.btn.getAttribute('aria-pressed') !== pressedStr) entry.btn.setAttribute('aria-pressed', pressedStr);

    entry.host.classList.toggle('has-running-ring', showRunningRing);

    if (showRunningRing && !entry.ring) {
      const ring = document.createElement('span');
      ring.className = 'running-ring';
      ring.setAttribute('aria-hidden', 'true');
      ring.setAttribute('data-allow-overflow', '');
      entry.host.prepend(ring);
      entry.ring = ring;
    } else if (!showRunningRing && entry.ring) {
      entry.ring.remove();
      entry.ring = null;
    }

    if (badgeCount > 0) {
      if (!entry.badge) {
        const badge = document.createElement('span');
        badge.setAttribute('data-allow-overflow', '');
        entry.host.appendChild(badge);
        entry.badge = badge;
      }
      const nextBadgeClass = `badge-count st-${topStatus}`;
      if (entry.badge.className !== nextBadgeClass) entry.badge.className = nextBadgeClass;
      const countStr = String(badgeCount);
      if (entry.badge.textContent !== countStr) entry.badge.textContent = countStr;
    } else if (entry.badge) {
      entry.badge.remove();
      entry.badge = null;
    }

    const current = el.pills.children[idx];
    if (current !== entry.btn) {
      el.pills.insertBefore(entry.btn, current || null);
    }
  });
}

function makeSwitch({ checked, label, onToggle }) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'switch';
  btn.setAttribute('role', 'switch');
  btn.setAttribute('aria-checked', String(Boolean(checked)));
  btn.setAttribute('aria-label', label);
  btn.addEventListener('click', () => onToggle(!checked));
  return btn;
}

function makeSegmented({ options, value, label, onChange }) {
  const wrap = document.createElement('div');
  wrap.className = 'seg';
  wrap.setAttribute('role', 'group');
  wrap.setAttribute('aria-label', label);
  for (const opt of options) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const active = opt.value === value;
    btn.className = `seg-btn${active ? ' is-active' : ''}`;
    btn.setAttribute('aria-pressed', String(active));
    btn.textContent = opt.label;
    btn.addEventListener('click', () => {
      if (opt.value !== value) onChange(opt.value);
    });
    wrap.appendChild(btn);
  }
  return wrap;
}

function makeSettingRow({ label, desc, control, sub = false }) {
  const row = document.createElement('div');
  row.className = `setting-row${sub ? ' is-sub' : ''}`;
  const info = document.createElement('div');
  info.className = 'setting-info';
  const lbl = document.createElement('span');
  lbl.className = 'setting-label';
  lbl.textContent = label;
  info.appendChild(lbl);
  if (desc) {
    const d = document.createElement('span');
    d.className = 'setting-desc';
    d.textContent = desc;
    info.appendChild(d);
  }
  row.append(info, control);
  return row;
}

async function toggleAgentHook(agent, install) {
  if (hookBusy[agent]) return;
  hookBusy[agent] = true;
  settingsFeedback = '';
  renderSettings();
  try {
    const res = await gadget.exec('hook', {
      input: JSON.stringify({ agent, action: install ? 'install' : 'uninstall' }),
      timeout: 10,
    });
    let info = null;
    try {
      info = res.stdout ? JSON.parse(res.stdout) : null;
    } catch {
      info = null;
    }
    if (res.code !== 0 || !info || !info.ok) {
      settingsFeedback = `${AGENT_LABELS[agent]} ${(info && info.error) || res.stderr || 'Hook 操作失败'}`;
    } else {
      if (latestData && latestData.agents && latestData.agents[agent]) {
        latestData.agents[agent].hook_ready = Boolean(info.hook_ready);
      }
      if (agent === 'dsh' && info.hook_ready) {
        settingsFeedback = 'DSH 桥接插件已安装，重启 DSH 后生效';
      }
    }
  } catch (err) {
    settingsFeedback = `${AGENT_LABELS[agent]} 操作失败: ${err && err.message ? err.message : '未知错误'}`;
  } finally {
    delete hookBusy[agent];
    await refresh();
    if (settingsOpen) renderSettings();
  }
}

function isAgentConnected(agent, meta) {
  if (!meta) return false;
  if (meta.hook_supported === false) {
    return Boolean(meta.source_ready || meta.app_running || meta.installed);
  }
  return Boolean(meta.hook_ready);
}

function renderSettings() {
  if (!settingsOpen) return;
  const agentsMeta = (latestData && latestData.agents) || {};

  const header = document.createElement('div');
  header.className = 'settings-header';
  const title = document.createElement('span');
  title.className = 'settings-title';
  title.textContent = '设置';
  const doneBtn = document.createElement('button');
  doneBtn.type = 'button';
  doneBtn.className = 'inline-btn';
  doneBtn.textContent = '完成';
  doneBtn.addEventListener('click', () => setSettingsOpen(false));
  header.append(title, doneBtn);

  const nodes = [header];

  if (settingsFeedback) {
    const fb = document.createElement('div');
    fb.className = 'settings-feedback';
    fb.textContent = settingsFeedback;
    nodes.push(fb);
  }

  // 分组 1：窗口自动收起
  const winGroup = document.createElement('section');
  winGroup.className = 'setting-group';
  const winEyebrow = document.createElement('div');
  winEyebrow.className = 'setting-eyebrow';
  winEyebrow.textContent = '窗口';
  const winCard = document.createElement('div');
  winCard.className = 'setting-card';

  const collapseDesc = settings.autoCollapse
    ? (settings.collapseMode === 'leave'
        ? `移出 ${settings.collapseDelay} 秒后收起（待确认时保持展开）`
        : `无活跃任务 ${settings.collapseDelay} 秒后收起`)
    : '关闭后保持当前窗口大小';

  winCard.appendChild(
    makeSettingRow({
      label: '自动收起',
      desc: collapseDesc,
      control: makeSwitch({
        checked: settings.autoCollapse,
        label: '自动收起',
        onToggle: (next) => saveSettings({ autoCollapse: next }),
      }),
    })
  );

  if (settings.autoCollapse) {
    winCard.appendChild(
      makeSettingRow({
        label: '触发时机',
        sub: true,
        control: makeSegmented({
          label: '触发时机',
          value: settings.collapseMode,
          options: [
            { value: 'leave', label: '移出鼠标' },
            { value: 'idle', label: '空闲时' },
          ],
          onChange: (val) => saveSettings({ collapseMode: val }),
        }),
      })
    );

    winCard.appendChild(
      makeSettingRow({
        label: '收起延迟',
        sub: true,
        control: makeSegmented({
          label: '收起延迟',
          value: settings.collapseDelay,
          options: [
            { value: 1, label: '1s' },
            { value: 3, label: '3s' },
            { value: 10, label: '10s' },
          ],
          onChange: (val) => saveSettings({ collapseDelay: val }),
        }),
      })
    );

    if (settings.collapseMode === 'leave') {
      winCard.appendChild(
        makeSettingRow({
          label: '移入自动展开',
          desc: '悬停精简条时恢复面板',
          sub: true,
          control: makeSwitch({
            checked: settings.hoverExpand,
            label: '移入自动展开',
            onToggle: (next) => saveSettings({ hoverExpand: next }),
          }),
        })
      );
    }
  }

  const cliSessions = ((latestData && latestData.sessions) || []).filter(
    (s) => isAgentEnabled(s.agent) && !isDismissed(s) && isCliSession(s)
  );
  const cliAgentNames = [];
  for (const agent of AGENTS) {
    if (!isAgentEnabled(agent)) continue;
    const meta = agentsMeta[agent] || {};
    if (meta.cli_running || cliSessions.some((s) => s.agent === agent)) {
      cliAgentNames.push(AGENT_LABELS[agent]);
    }
  }
  const cliRow = makeSettingRow({
    label: '显示 CLI 模式',
    control: makeSwitch({
      checked: settings.showCli,
      label: '显示 CLI 模式',
      onToggle: (next) => saveSettings({ showCli: next }),
    }),
  });
  const cliStatusWrap = document.createElement('div');
  cliStatusWrap.className = 'setting-desc-row';
  const cliDot = document.createElement('i');
  const cliText = document.createElement('span');
  cliText.className = 'setting-desc';
  if (!latestData) {
    cliDot.className = 'conn-dot is-off';
    cliText.textContent = '正在检测 CLI 状态…';
  } else if (cliAgentNames.length > 0) {
    cliDot.className = 'conn-dot is-cli';
    const countSuffix = cliSessions.length ? ` · ${cliSessions.length}` : '';
    const hiddenSuffix = settings.showCli ? '' : ' · 已隐藏';
    cliText.textContent = `当前处于 CLI 模式（${cliAgentNames.join('、')}${countSuffix}）${hiddenSuffix}`;
  } else {
    cliDot.className = 'conn-dot is-off';
    cliText.textContent = settings.showCli ? '当前未检测到 CLI 会话（仅桌面端）' : '当前无 CLI 会话 · 仅显示桌面端';
  }
  cliStatusWrap.append(cliDot, cliText);
  cliRow.querySelector('.setting-info').appendChild(cliStatusWrap);
  winCard.appendChild(cliRow);

  winGroup.append(winEyebrow, winCard);
  nodes.push(winGroup);

  // 分组 2：智能体连接
  const connGroup = document.createElement('section');
  connGroup.className = 'setting-group';
  const connEyebrow = document.createElement('div');
  connEyebrow.className = 'setting-eyebrow';
  const connTitle = document.createElement('span');
  connTitle.textContent = '智能体连接';
  const connCount = document.createElement('span');
  const readyCount = AGENTS.filter((a) => isAgentConnected(a, agentsMeta[a])).length;
  connCount.textContent = latestData ? `${readyCount}/${AGENTS.length} 已连` : '检测中';
  connEyebrow.append(connTitle, connCount);

  const connCard = document.createElement('div');
  connCard.className = 'setting-card';

  for (const agent of AGENTS) {
    const meta = agentsMeta[agent] || {};
    const enabled = isAgentEnabled(agent);
    const row = document.createElement('div');
    row.className = `agent-conn-row${enabled ? '' : ' is-disabled'}`;

    const ico = makeIcon(agent, 'row');
    const info = document.createElement('div');
    info.className = 'agent-conn-info';

    const name = document.createElement('div');
    name.className = 'agent-conn-name';
    name.textContent = AGENT_LABELS[agent];

    const statusLine = document.createElement('div');
    statusLine.className = 'agent-conn-meta';
    if (meta.hook_path) statusLine.title = meta.hook_path;

    const dot = document.createElement('i');
    const statusText = document.createElement('span');

    const runningSuffix = (m) => {
      if (m.app_running && m.cli_running) return ' · 桌面+CLI';
      if (m.cli_running) return ' · CLI 运行中';
      if (m.app_running) return ' · 运行中';
      return '';
    };
    const hookSupported = meta.hook_supported !== undefined ? meta.hook_supported : agent !== 'dsh';
    if (!latestData) {
      dot.className = 'conn-dot is-off';
      statusText.textContent = '正在检测…';
    } else if (!hookSupported) {
      const ok = Boolean(meta.app_running || meta.cli_running || meta.source_ready);
      dot.className = `conn-dot ${ok ? 'is-ok' : 'is-off'}`;
      statusText.textContent = meta.app_running || meta.cli_running
        ? `本地直连${runningSuffix(meta)}`
        : meta.source_ready
          ? '本地直连 · 已就绪'
          : '本地直连 · 无会话';
    } else if (meta.hook_ready) {
      dot.className = 'conn-dot is-ok';
      const prefix = agent === 'dsh' ? '插件已连接' : 'Hook 已连接';
      statusText.textContent = `${prefix}${runningSuffix(meta)}`;
    } else {
      dot.className = 'conn-dot is-warn';
      const prefix = agent === 'dsh' ? '未安装插件' : '未配置 Hook';
      const suffix = runningSuffix(meta) || (meta.source_ready ? ' · 仅本地' : '');
      statusText.textContent = `${prefix}${suffix}`;
    }

    statusLine.append(dot, statusText);
    info.append(name, statusLine);

    const ctrl = document.createElement('div');
    ctrl.className = 'agent-conn-ctrl';

    if (hookSupported) {
      const busy = Boolean(hookBusy[agent]);
      const connected = Boolean(meta.hook_ready);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `conn-btn ${connected ? 'is-disconnect' : 'is-connect'}`;
      btn.disabled = busy || !latestData;
      btn.textContent = busy ? '处理中…' : connected ? '断开' : '连接';
      if (agent === 'dsh') {
        btn.title = `${connected ? '移除' : '安装'} DSH 桥接插件（重启 DSH 生效）`;
      } else if (meta.hook_path) {
        btn.title = `${connected ? '移除' : '写入'} ${meta.hook_path} 中的状态 Hook`;
      }
      btn.addEventListener('click', () => toggleAgentHook(agent, !connected));
      ctrl.appendChild(btn);
    } else {
      const pill = document.createElement('span');
      pill.className = 'conn-pill';
      pill.textContent = '直连';
      pill.title = '直接读取 ~/.dsh/sessions，无需安装 Hook';
      ctrl.appendChild(pill);
    }

    ctrl.appendChild(
      makeSwitch({
        checked: enabled,
        label: `显示 ${AGENT_LABELS[agent]}`,
        onToggle: (next) => {
          saveSettings({
            enabledAgents: { ...settings.enabledAgents, [agent]: next },
          });
        },
      })
    );

    row.append(ico, info, ctrl);
    connCard.appendChild(row);
  }

  connGroup.append(connEyebrow, connCard);
  nodes.push(connGroup);

  el.settingsView.replaceChildren(...nodes);
}

function tickTimers() {
  if (!latestData) return;
  const nowSec = Date.now() / 1000;
  for (const node of el.listScroll.querySelectorAll('.row-time[data-sid], .done-time[data-sid]')) {
    const s = sessionMap.get(node.dataset.sid);
    if (!s) continue;
    const tInfo = formatTimeCol(s, nowSec);
    node.textContent = tInfo.text;
    if (node.classList.contains('row-time')) {
      node.className = `row-time ${tInfo.cls}`;
    }
  }
}

function computeSignature(rawSessions, activeItems, idleItems, agentsMeta) {
  const rowSig = (s) => `${s.id}|${s.status}|${s.title}|${s.action}|${s.model || ''}|${s.effort || ''}|${s.subagent}|${s.is_cli ? 1 : 0}|${s.project}|${s.app_name}|${s.tty}|${s.deep_link ? 1 : 0}|${s.jump_session_id ? 1 : 0}`;
  const dockSig = AGENTS.map((a) => {
    const own = rawSessions.filter((s) => s.agent === a);
    const meta = (agentsMeta && agentsMeta[a]) || {};
    return `${a}:${isAgentEnabled(a) ? 1 : 0}:${meta.hook_ready ? 1 : 0}:${meta.app_running ? 1 : 0}:${meta.cli_running ? 1 : 0}:${own.filter((s) => s.status !== 'idle').length}:${own.map((s) => s.status).join(',')}`;
  }).join(';');
  return [
    filterAgent,
    idleOpen ? '1' : '0',
    settings.showCli ? '1' : '0',
    dockSig,
    activeItems.map(rowSig).join(','),
    idleItems.map(rowSig).join(','),
  ].join('#');
}

function render() {
  if (!latestData) return;
  const nowSec = Date.now() / 1000;
  const enabledList = AGENTS.filter(isAgentEnabled);
  if (filterAgent !== 'all' && !isAgentEnabled(filterAgent)) {
    filterAgent = 'all';
  }
  const rawSessions = (latestData.sessions || []).filter(isSessionVisible);
  sessionMap = new Map(rawSessions.map((s) => [s.id, s]));

  const filtered = filterAgent === 'all'
    ? rawSessions
    : rawSessions.filter((s) => s.agent === filterAgent);

  const activeItems = sortSessions(filtered.filter((s) => s.status !== 'idle'));
  const doneCount = activeItems.filter((s) => s.status === 'done').length;
  const idleItems = filtered
    .filter((s) => s.status === 'idle')
    .sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));

  const sig = computeSignature(rawSessions, activeItems, idleItems, latestData.agents || {});
  if (sig === lastRenderSig) {
    tickTimers();
    evaluateAutoCollapse();
    return;
  }
  lastRenderSig = sig;

  renderDock(rawSessions, latestData.agents || {});
  if (settingsOpen) renderSettings();

  const showFilter = filterAgent !== 'all' && activeItems.length > 0;
  const showClearDone = doneCount > 0;
  if (showFilter || showClearDone) {
    el.filterBar.hidden = false;
    el.filterLabel.hidden = !showFilter;
    if (showFilter) {
      el.filterLabel.textContent = `仅看 ${AGENT_LABELS[filterAgent]}`;
    }
    el.filterReset.hidden = !showFilter;
    el.clearDone.hidden = !showClearDone;
    if (showClearDone) {
      el.clearDone.textContent = doneCount > 1 ? `清空完成 (${doneCount})` : '清空完成';
    }
  } else {
    el.filterBar.hidden = true;
    el.filterReset.hidden = true;
    el.clearDone.hidden = true;
  }

  renderActiveList(activeItems, nowSec);

  if (enabledList.length === 0) {
    el.emptyState.hidden = false;
    el.emptyState.replaceChildren();
    const titleDiv = document.createElement('div');
    titleDiv.textContent = '已隐藏全部智能体';
    const subDiv = document.createElement('div');
    subDiv.className = 'empty-sub';
    subDiv.textContent = '在设置中重新开启需要显示的智能体';
    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'empty-reset';
    openBtn.textContent = '打开设置';
    openBtn.addEventListener('click', () => setSettingsOpen(true));
    el.emptyState.append(titleDiv, subDiv, openBtn);
  } else if (activeItems.length === 0) {
    el.emptyState.hidden = false;
    const totalOther = rawSessions.filter((s) => s.status !== 'idle').length;
    const hiddenCliCount = !settings.showCli
      ? (latestData.sessions || []).filter(
          (s) =>
            isAgentEnabled(s.agent)
            && !isDismissed(s)
            && isCliSession(s)
            && (filterAgent === 'all' || s.agent === filterAgent)
        ).length
      : 0;
    const label = filterAgent === 'all' ? '当前没有运行中的智能体' : `${AGENT_LABELS[filterAgent]} 当前无活跃任务`;
    el.emptyState.replaceChildren();
    const titleDiv = document.createElement('div');
    titleDiv.textContent = label;
    const subDiv = document.createElement('div');
    subDiv.className = 'empty-sub';
    subDiv.textContent = hiddenCliCount > 0
      ? `已隐藏 ${hiddenCliCount} 个 CLI 会话`
      : filterAgent !== 'all' && totalOther > 0
        ? `其他智能体共有 ${totalOther} 个任务`
        : '启动任务后自动出现';
    el.emptyState.append(titleDiv, subDiv);

    if (hiddenCliCount > 0) {
      const showCliBtn = document.createElement('button');
      showCliBtn.type = 'button';
      showCliBtn.className = 'empty-reset';
      showCliBtn.textContent = '显示 CLI 会话';
      showCliBtn.addEventListener('click', () => saveSettings({ showCli: true }));
      el.emptyState.appendChild(showCliBtn);
    } else if (filterAgent !== 'all' && totalOther > 0) {
      const resetBtn = document.createElement('button');
      resetBtn.type = 'button';
      resetBtn.className = 'empty-reset';
      resetBtn.textContent = `查看全部 (${totalOther})`;
      resetBtn.addEventListener('click', () => {
        filterAgent = 'all';
        frozenOrder = [];
        lastRenderSig = '';
        render();
      });
      el.emptyState.appendChild(resetBtn);
    }
  } else {
    el.emptyState.hidden = true;
  }

  if (idleItems.length > 0) {
    el.idleSection.hidden = false;
    el.idleLabel.textContent = `空闲 · ${idleItems.length}`;
    el.idleToggle.setAttribute('aria-expanded', String(idleOpen));
    el.idleList.hidden = !idleOpen;
    if (idleOpen) {
      renderIdleList(idleItems, nowSec);
    } else {
      renderIdleList([], nowSec);
    }
  } else {
    el.idleSection.hidden = true;
    renderIdleList([], nowSec);
  }

  evaluateAutoCollapse();
}

async function refresh() {
  if (collecting) return;
  collecting = true;
  try {
    const res = await gadget.exec('collect', { timeout: 5 });
    if (res.code === 0 && res.stdout) {
      latestData = JSON.parse(res.stdout);
      render();
    } else if (!latestData) {
      el.emptyState.hidden = false;
      el.emptyState.innerHTML = '<div>采集失败</div><div class="empty-sub">请查看组件日志</div>';
    }
  } catch (err) {
    console.warn('collect failed:', err);
    if (!latestData) {
      el.emptyState.hidden = false;
      el.emptyState.innerHTML = '<div>采集异常</div><div class="empty-sub">请查看组件日志</div>';
    }
  } finally {
    collecting = false;
  }
}

el.listScroll.addEventListener('click', (e) => {
  if (e.target.closest('.row-quick')) return;
  const trigger = e.target.closest('.row-trigger[data-sid]');
  if (!trigger) return;
  const session = sessionMap.get(trigger.dataset.sid);
  if (!session) return;
  openSessionApp(session, trigger.closest('.active-card, .done-row'));
});

el.toggleSettings.innerHTML = ICON_SETTINGS;
el.toggleSettings.addEventListener('click', () => {
  setSettingsOpen(!settingsOpen);
});

el.toggleMini.addEventListener('click', () => {
  if (isMiniMode()) {
    manualCollapseLock = false;
    expandFromMini();
  } else {
    collapseToMini({ manual: true });
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && settingsOpen) {
    setSettingsOpen(false);
  }
});

function handlePointerEnter() {
  pointerInWindow = true;
  clearTimeout(autoCollapseTimer);
  autoCollapseTimer = 0;
  if (collapsingToMini && collapsedByAuto && !manualCollapseLock) {
    expandFromMini();
    return;
  }
  if (isMiniMode() && settings.autoCollapse && settings.collapseMode === 'leave' && settings.hoverExpand && !manualCollapseLock) {
    clearTimeout(hoverExpandTimer);
    hoverExpandTimer = setTimeout(() => {
      hoverExpandTimer = 0;
      if (pointerInWindow && isMiniMode() && !manualCollapseLock) {
        expandFromMini();
      }
    }, 220);
  }
}

function handlePointerLeave() {
  pointerInWindow = false;
  manualCollapseLock = false;
  clearTimeout(hoverExpandTimer);
  hoverExpandTimer = 0;
  if (pointerInList) {
    pointerInList = false;
    render();
  }
  evaluateAutoCollapse();
}

if (typeof gadget.onHover === 'function') {
  gadget.onHover((hovered) => {
    if (hovered) handlePointerEnter();
    else handlePointerLeave();
  });
} else {
  document.documentElement.addEventListener('mouseenter', handlePointerEnter);
  document.documentElement.addEventListener('mousemove', () => {
    if (!pointerInWindow) {
      pointerInWindow = true;
      clearTimeout(autoCollapseTimer);
      autoCollapseTimer = 0;
    }
  }, { once: true });
  document.documentElement.addEventListener('mouseleave', handlePointerLeave);
}

el.filterReset.addEventListener('click', () => {
  filterAgent = 'all';
  frozenOrder = [];
  lastRenderSig = '';
  render();
});

el.clearDone.addEventListener('click', () => {
  if (!latestData || !latestData.sessions) return;
  const visibleDone = latestData.sessions.filter(
    (s) =>
      isSessionVisible(s)
      && (filterAgent === 'all' || s.agent === filterAgent)
      && s.status === 'done'
  );
  clearAllDone(visibleDone);
});

el.idleToggle.addEventListener('click', () => {
  idleOpen = !idleOpen;
  gadget.state.set('idleOpen', idleOpen);
  lastRenderSig = '';
  render();
});

el.listScroll.addEventListener('mouseenter', () => {
  pointerInList = true;
});
el.listScroll.addEventListener('mouseleave', () => {
  pointerInList = false;
  render();
});

let pingTimer = 0;
gadget.watch('hook-ping.json', () => {
  clearTimeout(pingTimer);
  pingTimer = setTimeout(refresh, 150);
});

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    refresh();
  } else {
    clearTimeout(autoCollapseTimer);
    autoCollapseTimer = 0;
  }
});
window.addEventListener('focus', refresh);
window.addEventListener('resize', () => {
  syncToggleButton();
  if (window.innerHeight > 64) {
    if (!collapsingToMini) {
      collapsedByAuto = false;
      manualCollapseLock = false;
    }
    expandingToSettings = false;
    clearTimeout(expandSettingsTimer);
    expandSettingsTimer = 0;
    if (!collapsingToMini) {
      evaluateAutoCollapse();
    }
  } else {
    collapsingToMini = false;
    clearTimeout(collapseAnimTimer);
    collapseAnimTimer = 0;
    if (settingsOpen && !expandingToSettings) {
      setSettingsOpen(false);
    }
  }
});

renderDock([], {});
syncToggleButton();
refresh();
setInterval(refresh, 3000);
setInterval(() => {
  if (latestData && !document.hidden) tickTimers();
}, 1000);
