import { Button, Modal, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { sessionDeadline, type SessionMetadata } from '../types/auth'

export function useIdleSession(session: SessionMetadata | undefined, enabled: boolean, offset: number,
  onActivity: (force?: boolean) => Promise<void>, onDeadline: () => Promise<void>) {
  const latest = useRef({ session, offset, onActivity, onDeadline })
  latest.current = { session, offset, onActivity, onDeadline }
  const [remaining, setRemaining] = useState<number | null>(null)
  const expired = useRef('')
  useEffect(() => {
    if (!enabled || !session) { setRemaining(null); return }
    const tick = () => {
      const current = latest.current
      if (!current.session) return
      const deadline = sessionDeadline(current.session)
      const seconds = Math.max(0, Math.ceil((deadline - Date.now() - current.offset) / 1000))
      setRemaining(seconds)
      if (!Number.isFinite(seconds) || seconds <= 0) {
        const key = `${current.session.session_id}:${deadline}`
        if (expired.current !== key) { expired.current = key; void current.onDeadline() }
      }
    }
    tick()
    const timer = window.setInterval(tick, 1000)
    window.addEventListener('focus', tick)
    document.addEventListener('visibilitychange', tick)
    return () => {
      clearInterval(timer)
      window.removeEventListener('focus', tick)
      document.removeEventListener('visibilitychange', tick)
    }
  }, [enabled, session])
  useEffect(() => {
    if (!enabled || !session) return
    let lastIntent = -Infinity
    const activity = (event: Event) => {
      if (!event.isTrusted || document.visibilityState !== 'visible') return
      if (event.target instanceof Element && event.target.closest('[data-session-action]')) return
      if (event.type === 'scroll' && Date.now() - lastIntent > 1500) return
      lastIntent = Date.now()
      void latest.current.onActivity()
    }
    const events = ['pointerdown', 'pointermove', 'keydown', 'input', 'wheel', 'touchstart', 'scroll']
    for (const event of events) document.addEventListener(event, activity, { capture: true, passive: true })
    return () => { for (const event of events) document.removeEventListener(event, activity, true) }
  }, [enabled, session?.session_id])
  return remaining
}

export function IdleSessionWarning({ seconds, onContinue, onLogout }: {
  seconds: number | null; onContinue: () => Promise<void>; onLogout: () => Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  return <Modal open={seconds !== null} title="会话即将到期" closable={false} maskClosable={false}
    width="min(520px, calc(100vw - 32px))" style={{ maxWidth: 'calc(100vw - 32px)' }}
    footer={<><Button data-session-action onClick={() => void onLogout()}>退出登录</Button>
      <Button data-session-action type="primary" aria-label="继续使用" loading={busy} onClick={async () => {
        setBusy(true)
        try { await onContinue() } finally { setBusy(false) }
      }}>继续使用</Button></>}>
    <Typography.Paragraph>将在 {seconds ?? 0} 秒后因闲置或会话到期退出。继续使用可延长闲置时间，会话最长有效期不变。</Typography.Paragraph>
  </Modal>
}
