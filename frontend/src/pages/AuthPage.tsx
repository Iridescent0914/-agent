import { Alert, Button, Card, Form, Input, Typography } from 'antd'
import { useState } from 'react'
import { Link, Navigate, useSearchParams } from 'react-router-dom'
import { SessionStatus, useTeachingAccess } from '../components/TeachingAccess'
import { TeacherRegistration } from '../components/TeacherRegistration'
import { returnToForAccount, safeReturnTo } from '../utils/authNavigation'

export function AuthPage({ registering = false }: { registering?: boolean }) {
  const access = useTeachingAccess()
  const [params] = useSearchParams()
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const returnTo = safeReturnTo(params.get('returnTo'))
  if (access.locked || access.status === 'checking' || access.status === 'error') return <SessionStatus />
  if (access.teacher) return <Navigate to={returnToForAccount(returnTo, access.teacher.is_admin)} replace />
  const login = async (values: { username: string; password: string }) => {
    setSubmitting(true); setError('')
    try { await access.login(values) }
    catch (cause) { setError(cause instanceof Error ? cause.message : '登录失败，请重试') }
    finally { setSubmitting(false) }
  }
  return <main className="auth-screen"><Card className="auth-card">
    <Typography.Title level={2}>{registering ? '注册教师账号' : '登录数学教学 Agent'}</Typography.Title>
    {registering ? <TeacherRegistration onRegister={access.register}
      backLink={`/login?returnTo=${encodeURIComponent(returnTo)}`} /> : <>
      <Typography.Paragraph type="secondary">登录后可使用题库、导入、学情、组卷和批改。</Typography.Paragraph>
      {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
      <Form layout="vertical" onFinish={login} autoComplete="on" disabled={submitting}>
        <Form.Item label="教师账号" name="username" rules={[{ required: true, message: '请输入教师账号' }]}>
          <Input aria-label="教师账号" autoComplete="username" maxLength={80} />
        </Form.Item>
        <Form.Item label="密码" name="password" rules={[{ required: true, message: '请输入密码' }]}>
          <Input.Password aria-label="密码" autoComplete="current-password" maxLength={128} />
        </Form.Item>
        <Button type="primary" htmlType="submit" aria-label="登录" loading={submitting} disabled={submitting} block>登录</Button>
      </Form>
      <Link to={`/register?returnTo=${encodeURIComponent(returnToForAccount(returnTo, false))}`}>注册教师账号</Link>
      <Typography.Paragraph style={{ marginTop: 12 }}><Link to="/reset-password">忘记密码？使用管理员提供的重置码</Link></Typography.Paragraph>
    </>}
  </Card></main>
}
