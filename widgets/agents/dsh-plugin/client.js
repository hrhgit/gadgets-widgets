/** Client Cordis plugin reporting DSH session view times and handling direct session jumps. */

const COMMAND_URL = 'api/gadgets-agent-bridge/command'
const VIEWED_URL = 'api/gadgets-agent-bridge/viewed'
const SAFE_ID_RE = /^[A-Za-z0-9_-]{1,128}$/
const VIEWED_DEDUPE_MS = 1500
const INTERACTION_THROTTLE_MS = 3000
const POLL_INTERVAL_MS = 800

window.__ModuleLoader__.load({
  id: '@local/gadgets-dsh-bridge',
  factory(require) {
    const React = require('react')

    const lastSentBySession = new Map()
    const pendingTimers = new Set()

    function reportViewed(sessionId, force = false) {
      if (typeof sessionId !== 'string' || !SAFE_ID_RE.test(sessionId)) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      const nowMs = Date.now()
      const last = lastSentBySession.get(sessionId) || 0
      if (!force && nowMs - last < VIEWED_DEDUPE_MS) return
      lastSentBySession.set(sessionId, nowMs)
      if (lastSentBySession.size > 100) {
        const oldest = lastSentBySession.keys().next().value
        if (oldest !== undefined) lastSentBySession.delete(oldest)
      }
      fetch(VIEWED_URL, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ sessionId, viewedAt: nowMs / 1000 }),
      }).catch(() => {})
    }

    function ViewedTracker(props) {
      const sid = props?.trackedSessionId || props?.sessionId

      React.useEffect(() => {
        if (!sid || !SAFE_ID_RE.test(sid)) return undefined
        if (typeof document !== 'undefined' && document.visibilityState !== 'hidden' && (typeof document.hasFocus !== 'function' || document.hasFocus())) {
          reportViewed(sid, true)
        }

        let lastInteractAt = 0
        const onFocus = () => {
          if (document.visibilityState !== 'hidden') reportViewed(sid, true)
        }
        const onVisibility = () => {
          if (document.visibilityState !== 'hidden' && (typeof document.hasFocus !== 'function' || document.hasFocus())) {
            reportViewed(sid, true)
          }
        }
        const onInteract = () => {
          const nowMs = Date.now()
          if (nowMs - lastInteractAt < INTERACTION_THROTTLE_MS) return
          if (document.visibilityState === 'hidden') return
          if (typeof document.hasFocus === 'function' && !document.hasFocus()) return
          lastInteractAt = nowMs
          reportViewed(sid, false)
        }

        window.addEventListener('focus', onFocus)
        document.addEventListener('visibilitychange', onVisibility)
        window.addEventListener('pointerdown', onInteract, { passive: true })
        window.addEventListener('keydown', onInteract, { passive: true })
        return () => {
          window.removeEventListener('focus', onFocus)
          document.removeEventListener('visibilitychange', onVisibility)
          window.removeEventListener('pointerdown', onInteract)
          window.removeEventListener('keydown', onInteract)
        }
      }, [sid])

      return null
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('conversation.composer.dock', () =>
          ctx.slots.register(
            {
              name: 'conversation.composer.dock',
              id: 'gadgets-dsh-viewed',
              order: 99,
              inject: (sessionId) => ({ trackedSessionId: sessionId }),
            },
            ViewedTracker,
          ),
        )

        ctx.inject(['uiWorkspace'], (wsCtx) => {
          wsCtx.effect(() => {
            const ac = new AbortController()
            let inFlight = false

            const handleCommand = (cmd) => {
              if (!cmd || cmd.type !== 'open_session' || typeof cmd.sessionId !== 'string' || !SAFE_ID_RE.test(cmd.sessionId)) {
                return
              }
              const sid = cmd.sessionId
              try {
                wsCtx.uiWorkspace.openSession(sid)
              } catch {
                return
              }
              const tid = setTimeout(() => {
                pendingTimers.delete(tid)
                if (!ac.signal.aborted) reportViewed(sid, true)
              }, 300)
              pendingTimers.add(tid)
            }

            const pollCommand = async () => {
              if (ac.signal.aborted || inFlight) return
              inFlight = true
              try {
                const res = await fetch(COMMAND_URL, {
                  signal: ac.signal,
                  cache: 'no-store',
                })
                if (!res.ok) return
                const payload = await res.json()
                handleCommand(payload?.command)
              } catch {
                // Ignore transient errors while DSH Host reconnects or updates.
              } finally {
                inFlight = false
              }
            }

            const onWake = () => {
              if (document.visibilityState !== 'hidden') void pollCommand()
            }

            window.addEventListener('focus', onWake)
            document.addEventListener('visibilitychange', onWake)
            const pollTimer = setInterval(() => {
              if (document.visibilityState !== 'hidden') void pollCommand()
            }, POLL_INTERVAL_MS)

            const unsubReset = typeof ctx.on === 'function'
              ? ctx.on('connection/reset', () => { void pollCommand() })
              : null

            void pollCommand()

            return () => {
              ac.abort()
              clearInterval(pollTimer)
              window.removeEventListener('focus', onWake)
              document.removeEventListener('visibilitychange', onWake)
              if (typeof unsubReset === 'function') unsubReset()
              for (const tid of pendingTimers) clearTimeout(tid)
              pendingTimers.clear()
            }
          })
        })
      },
    }
  },
})
