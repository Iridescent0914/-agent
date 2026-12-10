import { Alert, Button, Modal, Space, Spin, Typography, message } from 'antd'
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Link, Navigate, Outlet, useLocation } from 'react-router-dom'
import { ApiError, apiGet, apiPost } from '../api/client'
import { changeSession, sessionGeneration } from '../api/session'
import { frozenExportPath, safeReturnTo } from '../utils/authNavigation'
import { clearPrivateTaskStorage } from '../utils/privateStorage'
import { mergeSession, sessionDeadline, type SessionMetadata } from '../types/auth'
import { IdleSessionWarning, useIdleSession } from './IdleSession'

export interface Teacher { id: string; username: string; is_admin: boolean; auth_enabled?: boolean; session?: SessionMetadata }
type Status = 'checking' | 'authenticated' | 'anonymous' | 'error'
interface AccessState {
  teacher: Teacher | null; status: Status; error: string; locked: boolean
  refresh: () => Promise<void>; retry: () => Promise<void>
  login: (values: { username: string; password: string }) => Promise<void>
  register: (values: { username: string; password: string; invite_code?: string }) => Promise<void>
  logout: () => Promise<void>
  acceptRevocation: () => void
}
const Access = createContext<AccessState | null>(null)
const channelName = 'math-agent:auth'
const storageEventKey = 'math-agent:auth-event'
// Event IDs are deduplication hints, never credentials. The isolated PDF
// renderer also loads this module on an internal HTTP origin.
const eventId = () => typeof crypto.randomUUID === 'function'
  ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('')

export function TeachingAccessProvider({ children }: { children: ReactNode }) {
  const [teacher, setTeacher] = useState<Teacher | null>(null)
  const [status, setStatus] = useState<Status>('checking')
  const [error, setError] = useState('')
  const [retryLogout, setRetryLogout] = useState(false)
  const [locked, setLocked] = useState(false)
  // AntD renders business dialogs/dropdowns in body portals outside the hidden
  // workspace. Keep those hidden too while server session verification is pending.
  useLayoutEffect(() => {
    document.body.classList.toggle('auth-session-locked', locked)
    return () => document.body.classList.remove('auth-session-locked')
  }, [locked])
  const lockedRef = useRef(false)
  const verifying = useRef(false)
  const verifyRef = useRef<() => Promise<void>>(async () => undefined)
  const clockOffset = useRef(0)
  const lastActivity = useRef({ sessionId: '', at: 0 })
  const activityRequest = useRef<object | null>(null)
  const teacherRef = useRef<Teacher | null>(null)
  const generation = useRef(0)
  const authenticating = useRef(false)
  const pendingLogout = useRef(false)
  const source = useRef(eventId())
  const channel = useRef<BroadcastChannel | null>(null)
  const seenEvents = useRef(new Set<string>())

  const clearPage = useCallback(() => {
    changeSession(null)
    teacherRef.current = null
    setTeacher(null)
    lockedRef.current = false; setLocked(false)
    Modal.destroyAll()
    message.destroy()
  }, [])
  const mergeTeacher = useCallback((value: Teacher): Teacher => {
    const previous = teacherRef.current
    if (previous?.id === value.id && previous.session && value.session
      && previous.session.session_id === value.session.session_id) {
      if (Date.parse(previous.session.server_time) > Date.parse(value.session.server_time)) return previous
      return { ...value, session: mergeSession(previous.session, value.session) }
    }
    return value
  }, [])
  const updateTeacher = useCallback((incoming: Teacher) => {
    const value = mergeTeacher(incoming)
    const oldSession = teacherRef.current?.session
    if (value.session) {
      if (oldSession?.session_id !== value.session.session_id || oldSession.server_time !== value.session.server_time) {
        clockOffset.current = Date.parse(value.session.server_time) - Date.now()
      }
      if (lastActivity.current.sessionId !== value.session.session_id) {
        const lastTouch = Date.parse(value.session.idle_expires_at) - value.session.idle_timeout_seconds * 1000
        lastActivity.current = { sessionId: value.session.session_id,
          at: Date.now() - Math.max(0, Date.parse(value.session.server_time) - lastTouch) }
      }
    }
    teacherRef.current = value
    setTeacher(value)
  }, [mergeTeacher])
  const establish = useCallback((value: Teacher) => {
    clearPrivateTaskStorage()
    changeSession(value.id)
    lockedRef.current = false; setLocked(false)
    updateTeacher(value); setError(''); setStatus('authenticated'); setRetryLogout(false)
  }, [updateTeacher])
  const announce = useCallback((session?: SessionMetadata) => {
    const event = { source: source.current, id: eventId(), ...(session ? { kind: 'activity', session } : {}) }
    channel.current?.postMessage(event)
    try { localStorage.setItem(storageEventKey, JSON.stringify(event)) } catch { /* BroadcastChannel still works. */ }
  }, [])
  const expire = useCallback(() => {
    generation.current++
    clearPrivateTaskStorage(teacherRef.current?.id)
    clearPage(); setStatus('anonymous'); setError(''); setRetryLogout(false)
    announce()
  }, [announce, clearPage])
  const refresh = useCallback(async (blocking = true) => {
    if (authenticating.current || pendingLogout.current) return
    if (lockedRef.current) { await verifyRef.current(); return }
    const session = teacherRef.current?.session
    if (session && sessionDeadline(session) <= Date.now() + clockOffset.current) { await verifyRef.current(); return }
    const current = ++generation.current
    if (blocking) { clearPage(); setStatus('checking'); setError(''); setRetryLogout(false) }
    try {
      const value = mergeTeacher(await apiGet<Teacher>('/auth/me'))
      if (current === generation.current) {
        if (!blocking && teacherRef.current?.id === value.id && teacherRef.current.is_admin === value.is_admin
          && teacherRef.current.session?.session_id === value.session?.session_id) {
          updateTeacher(value); setError(''); setStatus('authenticated')
        } else establish(value)
      }
    } catch (cause) {
      if (current !== generation.current) return
      clearPage()
      if (cause instanceof ApiError && cause.status === 401) setStatus('anonymous')
      else {
        setStatus('error')
        setError(cause instanceof ApiError && cause.status === 403
          ? '当前账号无权进入系统，请联系管理员' : '无法确认登录状态，请检查网络后重试')
      }
    }
  }, [clearPage, establish, mergeTeacher, updateTeacher])

  const verifyIdle = useCallback(async () => {
    if (verifying.current || pendingLogout.current || authenticating.current || !teacherRef.current) return
    verifying.current = true
    const previous = teacherRef.current
    const current = ++generation.current
    clearPrivateTaskStorage(previous.id)
    changeSession(null)
    lockedRef.current = true; setLocked(true); setError('')
    Modal.destroyAll(); message.destroy()
    try {
      const value = mergeTeacher(await apiGet<Teacher>('/auth/me'))
      if (current !== generation.current) return
      if (value.session && sessionDeadline(value.session) <= Date.parse(value.session.server_time)) { expire(); return }
      if (previous.id === value.id && previous.session?.session_id === value.session?.session_id) {
        changeSession(value.id)
        updateTeacher(value)
        lockedRef.current = false; setLocked(false); setError('')
      } else establish(value)
    } catch (cause) {
      if (current !== generation.current) return
      if (cause instanceof ApiError && cause.status === 401) expire()
      else setError(cause instanceof ApiError && cause.status === 403
        ? '当前账号无权进入系统，请联系管理员' : '无法确认会话是否仍然有效，请检查网络后重试')
    } finally { verifying.current = false }
  }, [establish, expire, mergeTeacher, updateTeacher])
  verifyRef.current = verifyIdle

  const activity = useCallback(async (force = false) => {
    const previous = teacherRef.current
    const session = previous?.session
    if (!previous || !session || lockedRef.current || pendingLogout.current || authenticating.current
      || document.visibilityState !== 'visible' || activityRequest.current) return
    if (sessionDeadline(session) <= Date.now() + clockOffset.current) { await verifyIdle(); return }
    if (!force && Date.now() - lastActivity.current.at < session.activity_throttle_seconds * 1000) return
    lastActivity.current = { sessionId: session.session_id, at: Date.now() }
    const request = {}
    activityRequest.current = request
    const started = sessionGeneration()
    try {
      const value = await apiPost<Teacher>('/auth/activity', {})
      if (started !== sessionGeneration() || teacherRef.current?.session?.session_id !== session.session_id) return
      if (value.id !== previous.id || value.session?.session_id !== session.session_id) { await verifyIdle(); return }
      updateTeacher(value)
      announce(value.session)
    } catch (cause) {
      if (started !== sessionGeneration() || cause instanceof DOMException && cause.name === 'AbortError') return
      if (cause instanceof ApiError && cause.status === 401) expire()
      else {
        generation.current++
        clearPrivateTaskStorage(previous.id)
        changeSession(null)
        lockedRef.current = true; setLocked(true)
        setError(cause instanceof ApiError && cause.status === 403
          ? '当前账号无权继续此会话，请联系管理员' : '无法确认会话是否仍然有效，请检查网络后重试')
      }
    } finally { if (activityRequest.current === request) activityRequest.current = null }
  }, [announce, expire, updateTeacher, verifyIdle])
  const remaining = useIdleSession(teacher?.session, status === 'authenticated' && !locked && teacher?.auth_enabled !== false,
    clockOffset.current, activity, verifyIdle)

  useEffect(() => {
    // Isolated server print views never establish API authentication.
    if (frozenExportPath(window.location.pathname)) setStatus('anonymous')
    else void refresh()
    const focus = () => { if (!frozenExportPath(window.location.pathname)) void refresh(false) }
    const receive = (event: { source?: string; id?: string; kind?: string; session?: SessionMetadata }) => {
      if (!event.id || event.source === source.current || seenEvents.current.has(event.id)) return
      seenEvents.current.add(event.id)
      if (seenEvents.current.size > 100) seenEvents.current.delete(seenEvents.current.values().next().value!)
      // Deadlines are shared only after a successful activity response. Validate
      // this public session ID and confirm with the server before applying it.
      if (event.kind === 'activity') {
        if (event.session?.session_id === teacherRef.current?.session?.session_id) void refresh(false)
      } else void refresh()
    }
    const storage = (event: StorageEvent) => {
      if (event.key !== storageEventKey || !event.newValue) return
      try { receive(JSON.parse(event.newValue)) } catch { /* Ignore unrelated/invalid messages. */ }
    }
    const visibility = () => { if (document.visibilityState === 'visible') focus() }
    if ('BroadcastChannel' in window) {
      channel.current = new BroadcastChannel(channelName)
      channel.current.onmessage = event => receive(event.data ?? {})
    }
    window.addEventListener('session-expired', expire)
    window.addEventListener('focus', focus)
    window.addEventListener('storage', storage)
    document.addEventListener('visibilitychange', visibility)
    return () => {
      generation.current++
      changeSession(null)
      channel.current?.close(); channel.current = null
      window.removeEventListener('session-expired', expire)
      window.removeEventListener('focus', focus)
      window.removeEventListener('storage', storage)
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [expire, refresh])

  const establishSession = async (path: string, values: { username: string; password: string; invite_code?: string }) => {
    const current = ++generation.current
    pendingLogout.current = false
    authenticating.current = true
    clearPage()
    try {
      const value = await apiPost<Teacher>(path, values)
      if (current === generation.current) { establish(value); announce() }
    } finally { authenticating.current = false }
  }
  const logout = async () => {
    const current = ++generation.current
    pendingLogout.current = true
    authenticating.current = true
    clearPrivateTaskStorage(teacherRef.current?.id)
    clearPage(); setStatus('checking'); setError('')
    try {
      await apiPost('/auth/logout', {})
      if (current === generation.current) {
        pendingLogout.current = false
        setStatus('anonymous'); setRetryLogout(false); announce()
      }
    } catch {
      if (current === generation.current) {
        setStatus('error'); setError('退出登录未完成，请重试退出登录'); setRetryLogout(true)
      }
    } finally { authenticating.current = false }
  }
  const warning = status === 'authenticated' && teacher && !locked && remaining !== null && remaining > 0
    && remaining <= (teacher?.session?.warning_seconds ?? 60) ? remaining : null
  return <Access.Provider value={{ teacher, status, error, locked, refresh,
    retry: retryLogout ? logout : locked ? verifyIdle : refresh,
    login: values => establishSession('/auth/login', values),
    register: values => establishSession('/auth/register', values), logout, acceptRevocation: expire }}>{children}
    <IdleSessionWarning seconds={warning} onContinue={() => activity(true)} onLogout={logout} />
  </Access.Provider>
}

export function useTeachingAccess() {
  const access = useContext(Access)
  if (!access) throw new Error('登录状态尚未初始化')
  return access
}

export function SessionStatus() {
  const access = useTeachingAccess()
  if ((access.locked && !access.error) || access.status === 'checking') return <div className="auth-screen"><Spin tip="检查登录状态"><div style={{ minHeight: 160 }} /></Spin></div>
  if (access.status === 'error' || access.locked && access.error) return <div className="auth-screen"><Alert type="error" showIcon message={access.error}
    action={<Button aria-label="重试" onClick={() => void access.retry()}>重试</Button>} /></div>
  return null
}

export function TeachingAccount() {
  const access = useTeachingAccess()
  if (!access.teacher) return null
  return <Space wrap className="teaching-account">
    <span>当前教师：{access.teacher.username}</span>
    {access.teacher.is_admin && <Typography.Text type="secondary">管理员</Typography.Text>}
    {access.teacher.is_admin && <Link to="/admin/overview">管理员看板</Link>}
    {access.teacher.is_admin && <Link to="/admin/invitations">注册邀请</Link>}
    {access.teacher.auth_enabled !== false && <Link to="/account/security">修改密码</Link>}
    <Button data-session-action size="small" onClick={() => void access.logout()}>退出登录</Button>
  </Space>
}

export function TeachingAccess({ children }: { children?: ReactNode }) {
  const access = useTeachingAccess()
  const location = useLocation()
  if (frozenExportPath(location.pathname)) return <Outlet />
  if (access.status === 'checking' || access.status === 'error') return <SessionStatus />
  if (!access.teacher) {
    const target = safeReturnTo(`${location.pathname}${location.search}${location.hash}`)
    return <Navigate to={`/login?returnTo=${encodeURIComponent(target)}`} replace />
  }
  return <><div key={access.teacher.id} style={{ display: access.locked ? 'none' : undefined }} aria-hidden={access.locked || undefined}>{children ?? <Outlet />}</div>
    {access.locked && <SessionStatus />}</>
}
