import { Alert, Button, Card, Form, Input, Space, Spin, Typography } from 'antd'
import { useEffect, useState } from 'react'
import { ApiError, apiGet, apiPost } from '../api/client'
import { QuestionImportPage } from './QuestionImportPage'

type ImportTeacher = { id: string; username: string; is_admin: boolean }
type LoginFields = { username: string; password: string }

export function ImportAccessPage() {
  const [teacher, setTeacher] = useState<ImportTeacher | null>(null)
  const [loading, setLoading] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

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
  return <Card title="登录题目导入账号" style={{ maxWidth: 420, margin: '48px auto' }}>
    <Typography.Paragraph>每位老师只能查看和处理自己的导入批次；正式题库仍共同使用。</Typography.Paragraph>
    {error && <Alert type="error" message={error} style={{ marginBottom: 16 }} />}
    <Form<LoginFields> layout="vertical" onFinish={(values) => void login(values)}>
      <Form.Item name="username" label="账号" rules={[{ required: true }]}>
        <Input autoComplete="username" />
      </Form.Item>
      <Form.Item name="password" label="密码" rules={[{ required: true }]}>
        <Input.Password autoComplete="current-password" />
      </Form.Item>
      <Button type="primary" htmlType="submit" loading={submitting}>登录</Button>
    </Form>
  </Card>
}

export default ImportAccessPage
