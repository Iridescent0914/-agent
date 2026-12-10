import { Alert, Button, Card, Form, Input, InputNumber, Modal, Space, Table, Typography, message } from 'antd'
import { useCallback, useEffect, useState } from 'react'
import { apiGet, apiPost } from '../api/client'
import { useTeachingAccess } from '../components/TeachingAccess'

interface Invitation {
  id: string; label: string; created_at: string; expires_at: string
  status: 'active' | 'used' | 'revoked' | 'expired'
}
const statusNames = { active: '可使用', used: '已使用', revoked: '已撤销', expired: '已过期' }

export function AdminInvitationsPage() {
  const { teacher, locked, status } = useTeachingAccess()
  const [items, setItems] = useState<Invitation[]>([])
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [creating, setCreating] = useState(false)
  const [busyId, setBusyId] = useState('')
  const [created, setCreated] = useState<(Invitation & { code: string }) | null>(null)
  useEffect(() => { if (locked || status !== 'authenticated') setCreated(null) }, [locked, status])
  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (!teacher?.is_admin) return
    setLoading(true); setError('')
    try { setItems(await apiGet<Invitation[]>('/admin/invitations', signal)) }
    catch (cause) { if (!signal?.aborted) setError(cause instanceof Error ? cause.message : '无法读取邀请码') }
    finally { if (!signal?.aborted) setLoading(false) }
  }, [teacher?.is_admin])
  useEffect(() => {
    const controller = new AbortController()
    void refresh(controller.signal)
    return () => controller.abort()
  }, [refresh])
  if (!teacher?.is_admin) return <Alert type="error" message="此页面需要管理员权限" />
  const create = async (values: { label?: string; lifetime_hours: number }) => {
    if (creating) return
    setCreating(true); setError('')
    try {
      const value = await apiPost<Invitation & { code: string }>('/admin/invitations', values)
      const { code: _code, ...summary } = value
      setCreated(value)
      setItems(previous => [summary, ...previous].slice(0, 100))
    } catch (cause) { setError(cause instanceof Error ? cause.message : '创建失败，请重试') }
    finally { setCreating(false) }
  }
  const revoke = async (id: string) => {
    setBusyId(id); setError('')
    try {
      const value = await apiPost<Invitation>(`/admin/invitations/${id}/revoke`, {})
      setItems(previous => previous.map(item => item.id === id ? value : item))
      if (created?.id === id) setCreated(null)
    } catch (cause) { setError(cause instanceof Error ? cause.message : '撤销失败，请重试') }
    finally { setBusyId('') }
  }
  return <Space direction="vertical" size="large" className="page-stack admin-invitation-workspace">
    <Typography.Title level={2}>注册邀请</Typography.Title>
    <Typography.Paragraph>每个邀请码只允许一位教师注册。新账号独立管理自己的教学和未入库资料，正式题库共享。</Typography.Paragraph>
    {error && <Alert type="error" showIcon message={error} />}
    <Card title="生成一次性邀请码">
      <Form layout="vertical" onFinish={create} initialValues={{ lifetime_hours: 72 }} disabled={creating}>
        <Form.Item label="备注" name="label"><Input maxLength={80} placeholder="例如：试用教师，请勿填写学生隐私" /></Form.Item>
        <Form.Item label="有效小时数" name="lifetime_hours" rules={[{ required: true, message: '请填写有效小时数' }]}>
          <InputNumber min={1} max={168} precision={0} />
        </Form.Item>
        <Button htmlType="submit" type="primary" loading={creating}>生成邀请码</Button>
      </Form>
    </Card>
    <Card title="最近 100 条邀请记录" extra={<Button onClick={() => void refresh()} loading={loading}>刷新</Button>}>
      <Table<Invitation> rowKey="id" dataSource={items} loading={loading} scroll={{ x: 700 }} columns={[
        { title: '备注', dataIndex: 'label', render: value => value || '—' },
        { title: '状态', dataIndex: 'status', render: (value: Invitation['status']) => statusNames[value] },
        { title: '有效期至', dataIndex: 'expires_at', render: value => new Date(value).toLocaleString() },
        { title: '操作', render: (_, item) => <Button danger disabled={item.status !== 'active' || !!busyId}
          loading={busyId === item.id} onClick={() => void revoke(item.id)}>撤销</Button> },
      ]} />
    </Card>
    {created && !locked && status === 'authenticated' && <Modal open title="邀请码仅显示一次" onCancel={() => setCreated(null)}
      width="min(520px, calc(100vw - 32px))" footer={<Button type="primary" onClick={() => setCreated(null)}>已保存，关闭</Button>}>
      <Typography.Paragraph>请保存并私下提供给需要注册的教师。关闭后无法再次查看；遗失时可撤销后重新生成。</Typography.Paragraph>
      <Input.TextArea aria-label="新生成的邀请码" readOnly value={created?.code ?? ''} autoSize style={{ overflowWrap: 'anywhere' }} />
      <Button onClick={async () => {
        try { await navigator.clipboard.writeText(created?.code ?? ''); void message.success('已复制') }
        catch { void message.info('请选中上方邀请码手动复制') }
      }}>复制邀请码</Button>
    </Modal>}
  </Space>
}
