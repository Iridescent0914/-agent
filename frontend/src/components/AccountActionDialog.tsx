import { Alert, Button, Form, Input, Modal, Space, Typography } from 'antd'
import { useEffect, useState } from 'react'
import { apiPost } from '../api/client'
import { useTeachingAccess } from './TeachingAccess'

export const accountActionNames: Record<string, string> = {
  enable: '启用账号', disable: '停用账号', 'revoke-sessions': '退出全部会话', 'reset-password': '生成重置码',
  'grant-admin': '设为管理员', 'revoke-admin': '改为普通教师',
}
export interface AccountAction { id: string; username: string; action: string }

export function AccountActionDialog({ target, onClose, onChanged }: {
  target: AccountAction | null; onClose: () => void; onChanged: () => void
}) {
  const access = useTeachingAccess()
  const [form] = Form.useForm()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [recovery, setRecovery] = useState<{ username: string; code: string } | null>(null)
  useEffect(() => { form.resetFields(); setError('') }, [target, form])
  useEffect(() => {
    if (access.locked || access.status !== 'authenticated') { form.resetFields(); setRecovery(null); onClose() }
  }, [access.locked, access.status, form, onClose])
  const submit = async (values: { password: string; reason: string }) => {
    if (!target || busy) return
    setBusy(true); setError('')
    try {
      const value = await apiPost<{ reset_code?: string; self_revoked: boolean }>(`/admin/accounts/${target.id}/${target.action}`, values)
      form.resetFields()
      if (value.reset_code) setRecovery({ username: target.username, code: value.reset_code })
      onChanged(); onClose()
      if (value.self_revoked) access.acceptRevocation()
    } catch (cause) { setError(cause instanceof Error ? cause.message : '操作失败，请重试') }
    finally { setBusy(false) }
  }
  const visible = !access.locked && access.status === 'authenticated'
  return <>
    {target && visible && <Modal open title={`${accountActionNames[target.action]} · ${target.username}`} footer={null}
      onCancel={() => { if (!busy) { form.resetFields(); onClose() } }} closable={!busy} maskClosable={!busy} width="min(520px, calc(100vw - 32px))">
      <Typography.Paragraph>请重新验证管理员密码。操作会记录到管理日志。停用、改角色、退出会话或重置密码会撤销该账号现有会话。</Typography.Paragraph>
      {target.action === 'disable' && <Alert type="warning" message="停用后暂停后续任务派发，班级、成绩和画像继续保留。" />}
      {target.action === 'reset-password' && <Alert type="warning" message="原密码立即停止登录。重置码仅显示一次，请私下交给该教师；不要发送给无关人员。" />}
      {error && <Alert type="error" showIcon message={error} />}
      <Form form={form} layout="vertical" onFinish={submit} autoComplete="off" disabled={busy} style={{ marginTop: 16 }}>
        <Form.Item label="管理员当前密码" name="password" rules={[{ required: true, message: '请输入管理员当前密码' }]}><Input.Password maxLength={128} autoComplete="current-password" /></Form.Item>
        <Form.Item label="操作原因" name="reason" extra="请勿填写密码或学生隐私。" rules={[{ required: true, min: 2, max: 200, whitespace: true, message: '请填写 2–200 字的原因' }]}><Input.TextArea rows={2} maxLength={200} /></Form.Item>
        <Button type="primary" danger={target.action !== 'enable'} htmlType="submit" aria-label="确认账号操作" loading={busy}>确认操作</Button>
      </Form>
    </Modal>}
    {recovery && visible && <Modal open title="重置码仅显示一次" footer={<Button onClick={() => setRecovery(null)}>已保存，关闭</Button>}
      onCancel={() => setRecovery(null)} width="min(520px, calc(100vw - 32px))">
      <Space direction="vertical"><Typography.Text>账号：{recovery.username} · 一小时内有效</Typography.Text>
        <Typography.Paragraph>请教师从登录页进入“重置密码”，输入账号、重置码和新密码。关闭后无法再次查看。</Typography.Paragraph>
        <Input.TextArea aria-label="一次性密码重置码" value={recovery.code} readOnly autoSize />
      </Space>
    </Modal>}
  </>
}
