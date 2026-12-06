import { Alert, Button, Card, Form, Input, Space, Spin, Typography } from 'antd'
import { useEffect, useState } from 'react'
import { ApiError, apiGet, apiPost } from '../api/client'
import { QuestionImportPage } from './QuestionImportPage'
import { TeacherRegistration } from '../components/TeacherRegistration'

type ImportTeacher = { id: string; username: string; is_admin: boolean }
type LoginFields = { username: string; password: string }

export function ImportAccessPage() {
  const [teacher, setTeacher] = useState<ImportTeacher | null>(null)
  const [loading, setLoading] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [registering, setRegistering] = useState(false)

  useEffect(() => {
    let active = true
    apiGet<ImportTeacher>('/import-auth/me')
      .then((value) => { if (active) setTeacher(value) })
      .catch((cause) => {
        if (active) {
          setTeacher(null)
          if (!(cause instanceof ApiError && cause.status === 401)) {
            setError(cause instanceof Error ? cause.message : '无法检查登录状态')
          }
        }
      })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [])

  async function login(values: LoginFields) {
    setSubmitting(true)
    setError('')
    try {
      setTeacher(await apiPost<ImportTeacher>('/import-auth/login', values))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '登录失败')
    } finally {
      setSubmitting(false)
    }
  }

  async function logout() {
    try {
      await apiPost('/import-auth/logout', {})
      setTeacher(null)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '退出失败')
    }
  }

  if (loading) return <Spin />
  if (teacher) return <>
    <Space style={{ marginBottom: 16 }}>
      <Typography.Text>导入账号：{teacher.username}</Typography.Text>
      <Button onClick={() => void logout()}>退出登录</Button>
    </Space>
    {error && <Alert type="error" message={error} style={{ marginBottom: 16 }} />}
    <QuestionImportPage />
  </>
  if (registering) return <Card title="注册教师账号" className="teaching-login">
    <TeacherRegistration onRegister={async values => {
      setTeacher(await apiPost<ImportTeacher>('/import-auth/register', values))
      setRegistering(false); setError('')
    }} onBack={() => { setRegistering(false); setError('') }} />
  </Card>
  return <Card title="登录题目导入账号" className="teaching-login">
    <Typography.Paragraph>每位老师只能查看和处理自己的导入批次；正式题库仍共同使用。</Typography.Paragraph>
    {error && <Alert type="error" message={error} style={{ marginBottom: 16 }} />}
    <Form<LoginFields> layout="vertical" onFinish={(values) => void login(values)}>
      <Form.Item name="username" label="账号" rules={[{ required: true }]}>
        <Input autoComplete="username" />
      </Form.Item>
      <Form.Item name="password" label="密码" rules={[{ required: true }]}>
        <Input.Password autoComplete="current-password" />
      </Form.Item>
      <Button type="primary" htmlType="submit" aria-label="登录" loading={submitting} disabled={submitting}>登录</Button>
    </Form>
    <Button type="link" disabled={submitting} onClick={() => { setError(''); setRegistering(true) }}>注册教师账号</Button>
    <Typography.Paragraph type="secondary">与教学模块共用账号，登录后可直接切换学情、组卷和批改。</Typography.Paragraph>
  </Card>
}

export default ImportAccessPage
