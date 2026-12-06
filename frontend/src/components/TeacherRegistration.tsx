import { Alert, Button, Form, Input, Typography } from 'antd'
import { useState } from 'react'

type RegistrationFields = { username: string; password: string; confirm_password: string }

export function TeacherRegistration({ onRegister, onBack }: {
  onRegister: (values: { username: string; password: string }) => Promise<void>
  onBack: () => void
}) {
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const register = async (values: RegistrationFields) => {
    setSubmitting(true); setError('')
    try { await onRegister({ username: values.username.trim(), password: values.password }) }
    catch (cause) { setError(cause instanceof Error ? cause.message : '注册失败，请重试') }
    finally { setSubmitting(false) }
  }
  return <>
    <Typography.Paragraph>注册教师账号后可使用学情、组卷、批改和题目导入。班级、学生、作业和导入批次各自管理，正式题库共享。</Typography.Paragraph>
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
    <Form<RegistrationFields> layout="vertical" onFinish={register} disabled={submitting}>
      <Form.Item label="教师账号" name="username" extra="3–40 位英文字母、数字、点、下划线或短横线，登录时不区分大小写。"
        rules={[{ required: true, message: '请输入教师账号' },
          { pattern: /^[a-zA-Z0-9_.-]{3,40}$/, transform: value => value?.trim(), message: '账号须为 3–40 位英文字母、数字、点、下划线或短横线' }]}>
        <Input aria-label="教师账号" autoComplete="username" maxLength={40} />
      </Form.Item>
      <Form.Item label="密码" name="password" rules={[{ required: true, message: '请输入密码' },
        { min: 12, max: 128, message: '密码长度须为 12–128 位' }]}>
        <Input.Password aria-label="密码" autoComplete="new-password" maxLength={128} />
      </Form.Item>
      <Form.Item label="确认密码" name="confirm_password" dependencies={['password']}
        rules={[{ required: true, message: '请再次输入密码' }, ({ getFieldValue }) => ({
          validator: (_, value) => !value || getFieldValue('password') === value
            ? Promise.resolve() : Promise.reject(new Error('两次输入的密码不一致')),
        })]}>
        <Input.Password aria-label="确认密码" autoComplete="new-password" maxLength={128} />
      </Form.Item>
      <Button type="primary" htmlType="submit" aria-label="注册并登录" loading={submitting} disabled={submitting} block>注册并登录</Button>
    </Form>
    <Button type="link" disabled={submitting} onClick={onBack}>返回登录</Button>
  </>
}
