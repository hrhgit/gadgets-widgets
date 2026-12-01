/** Host Cordis plugin bridging DSH session status, read state, and direct navigation to Gadgets. */

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'gadgets-dsh-bridge'

const SAFE_ID_RE = /^[A-Za-z0-9_-]{1,128}$/
const QUESTION_TOOLS = new Set(['ask_user_question', 'request_user_input'])
const METADATA_EVENTS = new Set(['session/title', 'user/message', 'request/context', 'request/header'])
const COMMAND_TTL_S = 15
const VIEWED_LIMIT = 100
const STATES_LIMIT = 200
const PING_DEBOUNCE_MS = 80

function safeFileId(raw) {
  const cleaned = String(raw || '').trim().replace(/[^A-Za-z0-9._-]+/g, '_')
  return cleaned.slice(0, 96) || 'unknown'
}

function cleanLine(text, limit = 72) {
  if (typeof text !== 'string') return ''
  for (const line of text.split(/\r?\n/)) {
    const s = line.trim().replace(/\s+/g, ' ')
    if (s) {
      return s.length > limit ? `${s.slice(0, limit - 1)}…` : s
    }
  }
  return ''
}

function parseTimestampSec(raw, fallback) {
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    return raw > 1e12 ? raw / 1000 : raw
  }
  if (typeof raw === 'string' && raw) {
    const ms = Date.parse(raw)
    if (Number.isFinite(ms)) return ms / 1000
  }
  return fallback
}

function describeTool(toolName, rawArgs) {
  if (!toolName) return '执行工具'
  let args = rawArgs
  if (typeof args === 'string') {
    try {
      args = JSON.parse(args)
    } catch {
      args = null
    }
  }
  if (args && typeof args === 'object') {
    for (const key of ['command', 'cmd', 'path', 'file_path', 'pattern', 'query', 'url', 'description']) {
      if (typeof args[key] === 'string' && args[key].trim()) {
        return `${toolName}: ${cleanLine(args[key], 44)}`
      }
    }
  }
  return `执行 ${toolName}`
}

function extractToolCallIdFromResult(data) {
  if (typeof data?.callId === 'string' && data.callId) return data.callId
  const msg = data?.message
  if (msg && typeof msg === 'object') {
    if (typeof msg.toolCallId === 'string' && msg.toolCallId) return msg.toolCallId
    if (typeof msg.source?.callId === 'string' && msg.source.callId) return msg.source.callId
  }
  return ''
}

function atomicWriteJson(filePath, obj) {
  try {
    const dir = path.dirname(filePath)
    fs.mkdirSync(dir, { recursive: true })
    const tmp = path.join(dir, `.${path.basename(filePath)}.${process.pid}.${Math.random().toString(36).slice(2, 8)}.tmp`)
    fs.writeFileSync(tmp, JSON.stringify(obj), 'utf8')
    fs.renameSync(tmp, filePath)
  } catch {
    // Passive bridge must never interrupt DSH Host execution.
  }
}

function readJsonSafe(filePath, fallback) {
  try {
    const raw = fs.readFileSync(filePath, 'utf8')
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : fallback
  } catch {
    return fallback
  }
}

function hydrateFromSessionSnapshot(session, st) {
  if (typeof session?.snapshotEvents !== 'function') return
  try {
    const events = session.snapshotEvents()
    if (!Array.isArray(events)) return
    let fallbackTitle = ''
    for (const ev of events) {
      if (!ev || typeof ev !== 'object') continue
      const data = ev.data && typeof ev.data === 'object' ? ev.data : {}
      if (ev.type === 'session/title' && typeof data.title === 'string' && data.title.trim()) {
        st.title = cleanLine(data.title, 72)
      } else if (ev.type === 'user/message' && !fallbackTitle && Array.isArray(data.content)) {
        for (const blk of data.content) {
          if (blk && typeof blk === 'object' && blk.type === 'text' && typeof blk.text === 'string') {
            fallbackTitle = cleanLine(blk.text, 72)
            if (fallbackTitle) break
          }
        }
      } else if (ev.type === 'request/context' && data.model) {
        st.model = String(data.model)
      } else if (ev.type === 'request/header') {
        const cfg = data.header && typeof data.header === 'object' ? data.header.config : null
        if (cfg && typeof cfg === 'object') {
          if (cfg.model) st.model = String(cfg.model)
          if (cfg.reasoningEffort) st.effort = String(cfg.reasoningEffort)
        }
      }
    }
    if (!st.title && fallbackTitle) st.title = fallbackTitle
  } catch {
    // Ignore snapshot read errors on unhydrated sessions.
  }
}

function resolveRunningAction(st) {
  if (st.pendingApprovals.size > 0) {
    const last = Array.from(st.pendingApprovals.values()).at(-1)
    return {
      status: 'waiting',
      action: last?.toolName ? `等待审批: ${last.toolName}` : '等待审批',
    }
  }
  const calls = Array.from(st.pendingCalls.values())
  const waitCall = [...calls]
    .reverse()
    .find((c) => QUESTION_TOOLS.has(c.name) || c.name === 'exit_plan_mode')
  if (waitCall) {
    return {
      status: 'waiting',
      action: waitCall.name === 'exit_plan_mode' ? '等待审批方案' : '等待你回答问题',
    }
  }
  const lastCall = calls.at(-1)
  if (lastCall) {
    return {
      status: 'running',
      action: lastCall.action || `执行 ${lastCall.name}`,
    }
  }
  return {
    status: 'running',
    action: st.activeTool ? `执行 ${st.activeTool}` : '正在思考与执行',
  }
}

/**
 * Mount the DSH host bridge inside Cordis.
 * @param {import('@deepseek-ai/cordis').Context} ctx
 * @param {{ stateRoot?: string, pingFile?: string | null }} [config]
 */
export function apply(ctx, config = {}) {
  const stateRoot = config?.stateRoot || path.join(os.homedir(), '.local', 'state', 'gadgets-agents')
  const sessionsDir = path.join(stateRoot, 'sessions')
  const viewedFile = path.join(stateRoot, 'dsh-viewed.json')
  const commandFile = path.join(stateRoot, 'dsh-command.json')
  const selfPath = (() => {
    const raw = fileURLToPath(import.meta.url)
    try {
      return fs.realpathSync(raw)
    } catch {
      return raw
    }
  })()
  const defaultPing = path.resolve(path.dirname(selfPath), '..', 'hook-ping.json')
  const pingFile = config?.pingFile !== undefined ? config.pingFile : defaultPing

  let pingTimer = null
  const touchPing = (eventName) => {
    if (!pingFile) return
    try {
      if (!fs.existsSync(path.dirname(pingFile))) return
    } catch {
      return
    }
    if (pingTimer) return
    pingTimer = setTimeout(() => {
      pingTimer = null
      atomicWriteJson(pingFile, { ts: Date.now(), agent: 'dsh', event: eventName })
    }, PING_DEBOUNCE_MS)
    if (typeof pingTimer.unref === 'function') pingTimer.unref()
  }

  ctx.effect(() => () => {
    if (pingTimer) {
      clearTimeout(pingTimer)
      pingTimer = null
    }
  })

  const states = new Map()
  const TRACKED_EVENTS = new Set([
    'session/title',
    'user/message',
    'request/context',
    'request/header',
    'turn/start',
    'turn/end',
    'approval/asked',
    'approval/decided',
    'tool/call',
    'tool/result',
  ])

  const persistState = (st, eventType) => {
    const outPath = path.join(sessionsDir, `dsh__${safeFileId(st.sessionId)}.json`)
    atomicWriteJson(outPath, {
      agent: 'dsh',
      session_id: st.sessionId,
      status: st.status,
      action: st.action,
      title: st.title,
      cwd: st.cwd,
      model: st.model,
      effort: st.effort || '',
      transcript_path: '',
      pid: process.pid,
      tty: '',
      event: eventType,
      started_at: st.startedAt,
      status_since: st.statusSince,
      updated_at: st.updatedAt,
      source: 'dsh-plugin',
    })
    touchPing(eventType)
  }

  ctx.on('session/event', (session, event) => {
    try {
      const sid = String(session?.id || '')
      if (!sid || !SAFE_ID_RE.test(sid)) return
      if (session?.header?.origin === 'subagent') return

      const evType = String(event?.type || '')
      if (!TRACKED_EVENTS.has(evType)) return

      const now = Date.now() / 1000
      const evTs = parseTimestampSec(event?.time, now)
      const data = event?.data && typeof event.data === 'object' ? event.data : {}

      let st = states.get(sid)
      if (!st) {
        st = {
          sessionId: sid,
          cwd: String(session?.header?.cwd || ''),
          title: '',
          model: '',
          effort: '',
          startedAt: parseTimestampSec(session?.header?.createdAt, evTs),
          status: 'idle',
          statusSince: evTs,
          action: '',
          activeTool: '',
          pendingApprovals: new Map(),
          pendingCalls: new Map(),
          updatedAt: evTs,
        }
        hydrateFromSessionSnapshot(session, st)
        states.set(sid, st)
        if (states.size > STATES_LIMIT) {
          const oldest = states.keys().next().value
          if (oldest !== undefined) states.delete(oldest)
        }
      }
      if (!st.cwd && session?.header?.cwd) {
        st.cwd = String(session.header.cwd)
      }

      const prevStatus = st.status
      let changed = false

      if (evType === 'session/title' && typeof data.title === 'string' && data.title.trim()) {
        const nextTitle = cleanLine(data.title, 72)
        if (nextTitle && nextTitle !== st.title) {
          st.title = nextTitle
          changed = true
        }
      } else if (evType === 'user/message' && !st.title && Array.isArray(data.content)) {
        for (const blk of data.content) {
          if (blk && typeof blk === 'object' && blk.type === 'text' && typeof blk.text === 'string') {
            const nextTitle = cleanLine(blk.text, 72)
            if (nextTitle) {
              st.title = nextTitle
              changed = true
            }
            break
          }
        }
      } else if (evType === 'request/context' && data.model) {
        const nextModel = String(data.model)
        if (nextModel !== st.model) {
          st.model = nextModel
          changed = true
        }
      } else if (evType === 'request/header') {
        const cfg = data.header && typeof data.header === 'object' ? data.header.config : null
        if (cfg && typeof cfg === 'object') {
          if (cfg.model) {
            const nextModel = String(cfg.model)
            if (nextModel !== st.model) {
              st.model = nextModel
              changed = true
            }
          }
          if (cfg.reasoningEffort) {
            const nextEffort = String(cfg.reasoningEffort)
            if (nextEffort !== st.effort) {
              st.effort = nextEffort
              changed = true
            }
          }
        }
      } else if (evType === 'turn/start') {
        st.pendingApprovals.clear()
        st.pendingCalls.clear()
        st.activeTool = ''
        st.status = 'running'
        st.action = '正在思考与执行'
        changed = true
      } else if (evType === 'tool/call') {
        const toolName = String(data.name || 'tool')
        const toolAction = describeTool(toolName, data.arguments)
        st.activeTool = toolName
        const callId = String(data.callId || '')
        if (callId) {
          st.pendingCalls.set(callId, { name: toolName, action: toolAction, ts: evTs })
        }
        if (QUESTION_TOOLS.has(toolName)) {
          st.status = 'waiting'
          st.action = '等待你回答问题'
        } else if (toolName === 'exit_plan_mode') {
          st.status = 'waiting'
          st.action = '等待审批方案'
        } else if (st.pendingApprovals.size > 0) {
          const nextState = resolveRunningAction(st)
          st.status = nextState.status
          st.action = nextState.action
        } else {
          st.status = 'running'
          st.action = toolAction
        }
        changed = true
      } else if (evType === 'approval/asked') {
        const aid = String(data.id || data.callId || st.pendingApprovals.size)
        const toolName = String(data.toolName || '')
        st.pendingApprovals.set(aid, { toolName, ts: evTs })
        st.status = 'waiting'
        st.action = toolName ? `等待审批: ${toolName}` : '等待审批'
        changed = true
      } else if (evType === 'approval/decided') {
        const aid = String(data.id || data.callId || '')
        if (aid) st.pendingApprovals.delete(aid)
        const nextState = resolveRunningAction(st)
        st.status = nextState.status
        st.action = nextState.action
        changed = true
      } else if (evType === 'tool/result') {
        const callId = extractToolCallIdFromResult(data)
        if (callId) st.pendingCalls.delete(callId)
        const remainingLast = Array.from(st.pendingCalls.values()).at(-1)
        st.activeTool = remainingLast?.name || ''
        const nextState = resolveRunningAction(st)
        st.status = nextState.status
        st.action = nextState.action
        changed = true
      } else if (evType === 'turn/end') {
        st.pendingApprovals.clear()
        st.pendingCalls.clear()
        st.activeTool = ''
        const rawReason = data.reason && typeof data.reason === 'object' ? data.reason.kind : data.reason
        const reason = String(rawReason || 'completed').toLowerCase()
        if (reason === 'error' || reason === 'failed') {
          st.status = 'error'
          st.action = '执行出错'
        } else if (reason === 'cancelled' || reason === 'aborted') {
          st.status = 'idle'
          st.action = '已取消'
        } else {
          st.status = 'done'
          st.action = '已完成'
        }
        changed = true
      }

      if (!changed) return
      if (st.status !== prevStatus || evType === 'turn/start' || evType === 'turn/end') {
        st.statusSince = evTs
      }
      if (!(METADATA_EVENTS.has(evType) && (st.status === 'done' || st.status === 'idle'))) {
        st.updatedAt = Math.max(now, evTs)
      }
      persistState(st, evType)
    } catch {
      // Passive status reporting must never affect DSH host flow.
    }
  })

  // Short-lived request routes for read-state reporting and direct session jump.
  // Never keep long-lived streaming connections on /api so DSH update lock never hangs.
  ctx.inject(['connection'], (connCtx) => {
    const viewedMap = { ...readJsonSafe(viewedFile, {}) }
    let lastCommandId = ''

    const unlinkCommandSafe = () => {
      try {
        fs.unlinkSync(commandFile)
      } catch {
        // ignore missing or locked file
      }
    }

    const recordViewed = (sessionId, viewedAt) => {
      const prev = Number(viewedMap[sessionId] || 0)
      viewedMap[sessionId] = Math.max(prev, viewedAt)
      const trimmed = Object.entries(viewedMap)
        .filter(([k, v]) => SAFE_ID_RE.test(k) && typeof v === 'number' && Number.isFinite(v))
        .sort((a, b) => b[1] - a[1])
        .slice(0, VIEWED_LIMIT)
      for (const k of Object.keys(viewedMap)) delete viewedMap[k]
      for (const [k, v] of trimmed) viewedMap[k] = v
      atomicWriteJson(viewedFile, viewedMap)
      touchPing('viewed')
    }

    const consumePendingCommand = () => {
      const data = readJsonSafe(commandFile, null)
      if (!data) return null
      const id = String(data.id || '')
      const action = String(data.action || '')
      const sessionId = String(data.session_id || '')
      const ts = Number(data.ts || 0)
      const ageS = Math.abs(Date.now() / 1000 - ts)
      if (!id || action !== 'open_session' || !SAFE_ID_RE.test(sessionId) || !Number.isFinite(ts) || ageS > COMMAND_TTL_S) {
        if (ts > 0 && ageS > COMMAND_TTL_S) unlinkCommandSafe()
        return null
      }
      if (id === lastCommandId) {
        unlinkCommandSafe()
        return null
      }
      lastCommandId = id
      unlinkCommandSafe()
      return { type: 'open_session', sessionId, id, ts }
    }

    const noStoreHeaders = { 'cache-control': 'no-store' }

    const unregCommand = connCtx.connection.fetch.register({
      path: '/api/gadgets-agent-bridge/command',
      methods: ['GET'],
      requestBody: 'buffered',
      async fetch() {
        const command = consumePendingCommand()
        return Response.json({ ok: true, command }, { headers: noStoreHeaders })
      },
    })

    const unregViewed = connCtx.connection.fetch.register({
      path: '/api/gadgets-agent-bridge/viewed',
      methods: ['POST'],
      requestBody: 'buffered',
      async fetch(request) {
        let body = null
        try {
          body = await request.json()
        } catch {
          return Response.json({ ok: false, error: 'invalid json' }, { status: 400, headers: noStoreHeaders })
        }
        const sessionId = String(body?.sessionId || '')
        if (!SAFE_ID_RE.test(sessionId)) {
          return Response.json({ ok: false, error: 'invalid sessionId' }, { status: 400, headers: noStoreHeaders })
        }
        const rawTs = Number(body?.viewedAt)
        const now = Date.now() / 1000
        const viewedAt = Number.isFinite(rawTs) && rawTs > 0 ? Math.min(rawTs > 1e12 ? rawTs / 1000 : rawTs, now + 5) : now
        recordViewed(sessionId, viewedAt)
        return Response.json({ ok: true }, { headers: noStoreHeaders })
      },
    })

    connCtx.effect(() => () => {
      Promise.resolve(unregCommand).then((fn) => fn?.()).catch(() => {})
      Promise.resolve(unregViewed).then((fn) => fn?.()).catch(() => {})
    })
  })
}
