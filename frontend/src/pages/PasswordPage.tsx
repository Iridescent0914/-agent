import { Alert, Button, Card, Form, Input, Space, Typography } from 'antd'
import { useEffect, useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { apiPost } from '../api/client'
import { SessionStatus, useTeachingAccess } from '../components/TeachingAccess'

export function PasswordPage({ recovery = false }: { recovery?: boolean }) {
  const access = useTeachingAccess()
  const [form] = Form.useForm()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)
  useEffect(() => { if (access.locked) form.resetFields() }, [access.locked, form])
  if (access.locked || access.status === 'checking' || access.status === 'error') return <SessionStatus />
  if (recovery && access.teacher) return <Navigate to="/account/security" replace />
  const submit = async (values: { username?: string; reset_code?: string; current_password?: string; new_password: string }) => {
    setBusy(true); setError('')
    try {
      const { username, reset_code, current_password, new_password } = values
      await apiPost(recovery ? '/auth/reset-password' : '/auth/change-password', recovery
        ? { username, reset_code, new_password } : { current_password, new_password })
      form.resetFields(); setDone(true)
      if (!recovery) access.acceptRevocation()
    } catch (cause) { setError(cause instanceof Error ? cause.message : '修改失败，请重试') }
    finally { setBusy(false) }
  }
  const content = <Card className="auth-card">
    <Typography.Title level={2}>{recovery ? '重置密码' : '修改密码'}</Typography.Title>
    <Typography.Paragraph>{recovery ? '请联系管理员取得一次性重置码。重置码一小时内有效，重新签发后旧码失效。' : '修改后，所有已登录会话都会退出，请使用新密码重新登录。'}</Typography.Paragraph>
    {done ? <Space direction="vertical"><Alert type="success" message="密码已更新，请重新登录" /><Link to="/login">返回登录</Link></Space> : <>
      {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
      <Form form={form} layout="vertical" autoComplete="off" disabled={busy} onFinish={submit}>
        {recovery ? <>
          <Form.Item label="教师账号" name="username" rules={[{ required: true, message: '请输入教师账号' }]}><Input maxLength={40} autoComplete="username" /></Form.Item>
          <Form.Item label="一次性重置码" name="reset_code" rules={[{ required: true, message: '请输入管理员提供的重置码' }]}><Input.Password maxLength={128} autoComplete="off" /></Form.Item>
        </> : <Form.Item label="当前密码" name="current_password" rules={[{ required: true, message: '请输入当前密码' }]}><Input.Password maxLength={128} autoComplete="current-password" /></Form.Item>}
        <Form.Item label="新密码" name="new_password" extra="15–128 位，可使用独立的密码短语。" rules={[{ required: true, min: 15, max: 128, message: '新密码长度须为 15–128 位' }]}>
          <Input.Password maxLength={128} autoComplete="new-password" />
        </Form.Item>
        <Form.Item label="确认新密码" name="confirm" dependencies={['new_password']} rules={[{ required: true, message: '请再次输入新密码' },
          ({ getFieldValue }) => ({ validator: (_, value) => !value || getFieldValue('new_password') === value ? Promise.resolve() : Promise.reject(new Error('两次新密码不一致')) })]}>
          <Input.Password maxLength={128} autoComplete="new-password" />
        </Form.Item>
        <Button type="primary" htmlType="submit" aria-label="更新密码" loading={busy}>更新密码</Button>
      </Form>
      {recovery && <Link to="/login">返回登录</Link>}
    </>}
  </Card>
  return recovery ? <main className="auth-screen">{content}</main> : content
}
