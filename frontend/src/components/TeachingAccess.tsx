import { Alert, Button, Card, Form, Input, Space, Spin, Typography } from 'antd'
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import { ApiError, apiGet, apiPost } from '../api/client'
import { TeacherRegistration } from './TeacherRegistration'

interface Teacher { id: string; username: string; is_admin: boolean; auth_enabled: boolean }
interface AccessState {
  teacher: Teacher | null; checking: boolean; error: string
  refresh: () => Promise<void>; login: (values: { username: string; password: string }) => Promise<void>
  register: (values: { username: string; password: string }) => Promise<void>
  logout: () => Promise<void>
}
const Access = createContext<AccessState | null>(null)

export function TeachingAccessProvider({ children }: { children: ReactNode }) {
  const [teacher, setTeacher] = useState<Teacher | null>(null)
  const [checking, setChecking] = useState(true)
  const [error, setError] = useState('')
  const generation = useRef(0)
  const refresh = useCallback(async () => {
    const current = ++generation.current
    try {
      const value = await apiGet<Teacher>('/teaching-auth/me')
      if (current === generation.current) { setTeacher(value); setError('') }
    } catch (cause) {
      if (current === generation.current) {
        setTeacher(null)
        setError(cause instanceof ApiError && cause.status === 401 ? '' : '无法检查登录状态，请重试')
      }
    } finally { if (current === generation.current) setChecking(false) }
  }, [])
  useEffect(() => {
    if (window.__PAPER_EXPORT__) { setChecking(false); return }
    void refresh()
    const expire = () => { generation.current++; setTeacher(null); setChecking(false) }
    const focus = () => { void refresh() }
    window.addEventListener('teaching-session-expired', expire)
    window.addEventListener('focus', focus)
    return () => {
      generation.current++
      window.removeEventListener('teaching-session-expired', expire)
      window.removeEventListener('focus', focus)
    }
  }, [refresh])
  const establishSession = async (path: string, values: { username: string; password: string }) => {
    const current = ++generation.current
    const value = await apiPost<Teacher>(path, values)
    if (current === generation.current) { setTeacher(value); setError(''); setChecking(false) }
  }
  const login = (values: { username: string; password: string }) => establishSession('/teaching-auth/login', values)
  const register = (values: { username: string; password: string }) => establishSession('/teaching-auth/register', values)
  const logout = async () => {
    generation.current++
    await apiPost('/teaching-auth/logout', {})
    setTeacher(null); setError('')
  }
  return <Access.Provider value={{ teacher, checking, error, refresh, login, register, logout }}>{children}</Access.Provider>
}

export function TeachingAccount() {
  const access = useContext(Access)
  const location = useLocation()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  if (!access?.teacher || !access.teacher.auth_enabled) return null
  if (location.pathname.startsWith('/questions') || location.pathname.startsWith('/question-imports')) return null
  const logout = async () => {
    setBusy(true); setError('')
    try { await access.logout() }
    catch { setError('退出失败，请重试') }
    finally { setBusy(false) }
  }
  return <Space wrap className="teaching-account">
    <span>当前教师：{access.teacher.username}</span>
    <Button size="small" onClick={logout} loading={busy}>退出登录</Button>
    {error && <Typography.Text type="danger">{error}</Typography.Text>}
  </Space>
}

export function TeachingAccess() {
  const access = useContext(Access)!
  const location = useLocation()
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [registering, setRegistering] = useState(false)
  // Re-check a session established/changed in the separately maintained import
  // module when entering another teaching page. It uses the same account ID.
  useEffect(() => { if (!window.__PAPER_EXPORT__) void access.refresh() }, [location.pathname, access.refresh])
  const frozenPrint = location.pathname.endsWith('/print')
    && location.pathname === `/paper-instances/${window.__PAPER_EXPORT__?.view.paper_instance_id}/print`
  if (frozenPrint) return <Outlet />
  if (access.checking) return <Spin tip="检查教学登录状态"><div style={{ minHeight: 200 }} /></Spin>
  if (access.teacher) return <div key={access.teacher.id}><Outlet /></div>
  if (registering) return <Card title="注册教师账号" className="teaching-login">
    <TeacherRegistration onRegister={async values => { await access.register(values); setRegistering(false) }}
      onBack={() => { setRegistering(false); setError('') }} />
  </Card>
  const login = async (values: { username: string; password: string }) => {
    setSubmitting(true); setError('')
    try { await access.login(values) }
    catch (cause) { setError(cause instanceof Error ? cause.message : '登录失败') }
    finally { setSubmitting(false) }
  }
  return <Card title="教学账号登录" className="teaching-login">
    <Typography.Paragraph>登录后可使用班级学情、学生学情、组卷和批改，无需重复登录。</Typography.Paragraph>
    {(error || access.error) && <Alert type="error" showIcon message={error || access.error} style={{ marginBottom: 16 }} />}
    <Form layout="vertical" onFinish={login} autoComplete="on">
      <Form.Item label="教师账号" name="username" rules={[{ required: true, message: '请输入教师账号' }]}>
        <Input autoComplete="username" maxLength={80} />
      </Form.Item>
      <Form.Item label="密码" name="password" rules={[{ required: true, message: '请输入密码' }]}>
        <Input.Password autoComplete="current-password" maxLength={128} />
      </Form.Item>
      <Button type="primary" htmlType="submit" aria-label="登录教学模块" loading={submitting} disabled={submitting} block>登录教学模块</Button>
    </Form>
    <Button type="link" disabled={submitting} onClick={() => { setError(''); setRegistering(true) }}>注册教师账号</Button>
    <Typography.Paragraph type="secondary">已有题目导入账号可直接登录。新注册账号只显示自己的教学资料。</Typography.Paragraph>
    {access.error && <Button type="link" onClick={() => void access.refresh()}>重新检查登录状态</Button>}
  </Card>
}
