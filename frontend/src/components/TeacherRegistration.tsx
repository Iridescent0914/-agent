import { Alert, Button, Form, Input, Typography } from 'antd'
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiGet } from '../api/client'

type RegistrationFields = { username: string; password: string; confirm_password: string; invite_code?: string }
interface RegistrationPolicy { registration_enabled: boolean; invite_required: boolean; password_min_length: number; password_max_length: number }

export function TeacherRegistration({ onRegister, backLink }: {
  onRegister: (values: { username: string; password: string; invite_code?: string }) => Promise<void>
  backLink: string
}) {
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [policy, setPolicy] = useState<RegistrationPolicy | null>(null)
  const [policyError, setPolicyError] = useState('')
  const loadPolicy = useCallback(async (signal?: AbortSignal) => {
    setPolicyError('')
    try { setPolicy(await apiGet<RegistrationPolicy>('/auth/registration-policy', signal)) }
    catch (cause) { if (!signal?.aborted) setPolicyError('无法读取注册规则，请重试') }
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    void loadPolicy(controller.signal)
    return () => controller.abort()
  }, [loadPolicy])
  const register = async (values: RegistrationFields) => {
    setSubmitting(true); setError('')
    try { await onRegister({ username: values.username.trim(), password: values.password,
      ...(policy?.invite_required ? { invite_code: values.invite_code?.trim() } : {}) }) }
    catch (cause) { setError(cause instanceof Error ? cause.message : '注册失败，请重试') }
    finally { setSubmitting(false) }
  }
  return <>
    <Typography.Paragraph>注册教师账号后可使用学情、组卷、批改和题目导入。班级、学生、作业和导入批次各自管理，正式题库共享。</Typography.Paragraph>
    {policyError && <Alert type="error" message={policyError} action={<Button onClick={() => void loadPolicy()}>重试注册规则</Button>} />}
    {policy && !policy.registration_enabled && <Alert type="info" message="当前暂停注册，请联系管理员" />}
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
    {policy?.registration_enabled && <Form<RegistrationFields> layout="vertical" onFinish={register} disabled={submitting}>
      <Form.Item label="教师账号" name="username" extra="3–40 位英文字母、数字、点、下划线或短横线，登录时不区分大小写。"
        rules={[{ required: true, message: '请输入教师账号' },
          { pattern: /^[a-zA-Z0-9_.-]{3,40}$/, transform: value => value?.trim(), message: '账号须为 3–40 位英文字母、数字、点、下划线或短横线' }]}>
        <Input aria-label="教师账号" autoComplete="username" maxLength={40} />
      </Form.Item>
      <Form.Item label="密码" name="password" extra="15–128 位，可使用密码短语；请勿使用常见弱口令、账号或项目名称。已有账号密码不受新注册规则影响。"
        rules={[{ required: true, message: '请输入密码' }, { validator: (_, value: string) => !value
          || (Array.from(value).length >= policy.password_min_length && Array.from(value).length <= policy.password_max_length)
          ? Promise.resolve() : Promise.reject(new Error('密码长度须为 15–128 位')) }]}>
        <Input.Password aria-label="密码" autoComplete="new-password" maxLength={128} />
      </Form.Item>
      <Form.Item label="确认密码" name="confirm_password" dependencies={['password']}
        rules={[{ required: true, message: '请再次输入密码' }, ({ getFieldValue }) => ({
          validator: (_, value) => !value || getFieldValue('password') === value
            ? Promise.resolve() : Promise.reject(new Error('两次输入的密码不一致')),
        })]}>
        <Input.Password aria-label="确认密码" autoComplete="new-password" maxLength={128} />
      </Form.Item>
      {policy.invite_required && <Form.Item label="邀请码" name="invite_code" extra="请向管理员申请一次性邀请码，使用后即失效。"
        rules={[{ required: true, whitespace: true, message: '请输入管理员提供的邀请码' }]}>
        <Input.Password aria-label="邀请码" autoComplete="off" maxLength={128} />
      </Form.Item>}
      <Button type="primary" htmlType="submit" aria-label="注册并登录" loading={submitting} disabled={submitting} block>注册并登录</Button>
    </Form>}
    <Link to={backLink}>返回登录</Link>
  </>
}
