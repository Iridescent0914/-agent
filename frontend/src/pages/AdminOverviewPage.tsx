import { Alert, Button, Card, Dropdown, Input, Select, Space, Table, Tabs, Tag, Typography } from 'antd'
import type { TableProps } from 'antd'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiGet } from '../api/client'
import { AccountActionDialog, accountActionNames, type AccountAction } from '../components/AccountActionDialog'

type Section = 'accounts' | 'classes' | 'imports' | 'security-events' | 'business-events'
interface Row {
  id: string; username?: string | null; teacher_id?: string | null; teacher_username?: string | null
  is_admin?: boolean; is_active?: boolean; active_sessions?: number; last_login_at?: string | null
  created_at?: string; name?: string; grade?: string; school_year?: string
  student_count?: number; assignment_count?: number; status?: string; stage?: string
  candidate_count?: number; question_count?: number; files_purged_at?: string | null
  action?: string; outcome?: string; occurred_at?: string
  password_reset_required?: boolean; actor_username?: string; object_type?: string; object_id?: string; reason?: string
}
interface PageResult { items: Row[]; total: number }
interface Summary { question_count: number; readiness_counts: Record<string, number>; import_status_counts: Record<string, number> }
const sections: { key: Section; label: string }[] = [
  { key: 'accounts', label: '账号与会话' }, { key: 'classes', label: '全部班级' },
  { key: 'imports', label: '导入与题库' }, { key: 'security-events', label: '认证日志' },
  { key: 'business-events', label: '业务与管理日志' },
]
const actions: Record<string, string> = { login: '登录', register: '注册', logout: '退出登录', invite_create: '创建邀请', invite_revoke: '撤销邀请',
  admin_action: '管理员再次验证', password_change: '修改密码', password_reset: '重置密码',
  account_enable: '启用账号', account_disable: '停用账号', account_revoke_sessions: '退出全部会话',
  account_reset_password: '生成密码重置码', account_grant_admin: '设为管理员', account_revoke_admin: '改为普通教师',
  grading_job_completed: '学生作业批改完成', grading_job_failed: '学生作业批改失败', grading_job_needs_attention: '学生作业批改异常',
  grading_job_skipped: '跳过已有成绩', grading_job_cancelled: '学生作业批改取消', import_commit: '正式题目入库',
  account_cli_create_or_reset: '维护人员创建或重置账号', administrator_cli_password_reset: '维护人员重置管理员密码' }
const outcomes: Record<string, string> = { success: '成功', invalid_credentials: '账号或密码错误', throttled: '触发限流', denied: '拒绝', duplicate: '账号重名',
  transaction_committed: '事务已提交', request_failed: '请求失败', transaction_failed: '事务失败' }
const importStatuses: Record<string, string> = { uploaded: '进行中', completed: '已完成', completed_with_unassigned: '已完成（有未分配材料）',
  ended_partial: '已结束（部分入库）', cancelled: '已取消', failed: '失败' }
const importStages: Record<string, string> = { files_saved: '文件已保存', validating_files: '文件校验中', awaiting_s2: '等待题目识别',
  s2_queued: '题目识别排队中', s2_processing: '题目识别中', s2_completed: '题目已识别，后续整理或审核中',
  s2_budget_paused: '题目识别已暂停', s2_failed: '题目识别失败', expired: '临时文件已过期' }
const time = (value?: string | null) => value ? new Date(value).toLocaleString() : '—'
const objectTypes: Record<string, string> = { teacher: '账号', paper: '学生试卷', import_batch: '导入批次',
  class: '班级', student: '学生', assignment: '作业', system: '系统' }

export function AdminOverviewPage() {
  const [section, setSection] = useState<Section>('accounts')
  const [owner, setOwner] = useState<{ id: string; name: string } | null>(null)
  const [summary, setSummary] = useState<Summary | null>(null)
  const [summaryError, setSummaryError] = useState('')
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setSummaryError('')
    void apiGet<Summary>('/admin/overview/summary', controller.signal).then(setSummary).catch(cause => {
      if (!controller.signal.aborted) { setSummary(null); setSummaryError(cause instanceof Error ? cause.message : '无法读取题库概况') }
    })
    return () => controller.abort()
  }, [revision])
  const inspect = (row: Row, next: Section) => {
    setOwner({ id: row.id, name: row.username || row.id }); setSection(next)
  }
  return <Space direction="vertical" size="large" className="page-stack">
    <Typography.Title level={2}>管理员看板</Typography.Title>
    <Typography.Paragraph type="secondary">管理账号并查看各教师班级和导入状况。班级与导入概况只读，敏感账号操作需要重新验证管理员密码。</Typography.Paragraph>
    <Space wrap><Link to="/admin/invitations">管理注册邀请</Link><Button onClick={() => setRevision(value => value + 1)}>刷新看板</Button></Space>
    {summaryError && <Alert type="error" showIcon message={summaryError} />}
    {summary && <Card size="small"><Space wrap>
      <span>当前正式题库：{summary.question_count} 题</span>
      <span>可机器批改：{summary.readiness_counts.machine_ready ?? 0} 题</span>
      <span>导入批次：{Object.values(summary.import_status_counts).reduce((sum, value) => sum + value, 0)} 批</span>
    </Space></Card>}
    <Tabs activeKey={section} onChange={value => setSection(value as Section)} items={sections} />
    {section !== 'accounts' && owner && <Space wrap><Tag>筛选教师：{owner.name}</Tag>
      <Button onClick={() => setOwner(null)}>查看全部教师</Button></Space>}
    <AdminRecords key={`${section}:${owner?.id ?? ''}:${revision}`} section={section}
      teacherId={owner?.id} inspect={inspect} availableStatuses={Object.keys(summary?.import_status_counts ?? {})} />
  </Space>
}

function AdminRecords({ section, teacherId, inspect, availableStatuses }: {
  section: Section; teacherId?: string; inspect: (row: Row, section: Section) => void; availableStatuses: string[]
}) {
  const [page, setPage] = useState(1)
  const [keyword, setKeyword] = useState('')
  const [stateFilter, setStateFilter] = useState('')
  const [action, setAction] = useState('')
  const [legacy, setLegacy] = useState(false)
  const [since, setSince] = useState('')
  const [until, setUntil] = useState('')
  const [result, setResult] = useState<PageResult>({ items: [], total: 0 })
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [revision, setRevision] = useState(0)
  const [selectedAction, setSelectedAction] = useState<AccountAction | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    const params = new URLSearchParams({ page: String(page), page_size: '20' })
    if (section === 'accounts') {
      if (keyword) params.set('keyword', keyword)
      if (stateFilter) params.set('active', stateFilter)
    } else {
      if (teacherId) params.set('teacher_id', teacherId)
      else if (legacy) params.set('legacy_only', 'true')
      if (section === 'imports' && stateFilter) params.set('status', stateFilter)
      if (section === 'security-events' || section === 'business-events') {
        if (action) params.set('action', action)
        if (stateFilter) params.set('outcome', stateFilter)
        if (since) params.set('since', new Date(`${since}T00:00:00`).toISOString())
        if (until) params.set('until', new Date(`${until}T23:59:59.999`).toISOString())
      }
    }
    setLoading(true); setError(''); setResult({ items: [], total: 0 })
    void apiGet<PageResult>(`/admin/overview/${section}?${params}`, controller.signal).then(setResult).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '读取失败，请重试')
    }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [section, teacherId, page, keyword, stateFilter, action, legacy, since, until, revision])
  const columns: TableProps<Row>['columns'] = section === 'accounts' ? [
    { title: '账号', dataIndex: 'username' },
    { title: '角色', render: (_, row) => row.is_admin ? '管理员' : '教师' },
    { title: '状态', render: (_, row) => row.is_active ? row.password_reset_required ? '等待重置密码' : '启用' : '停用' },
    { title: '有效会话', dataIndex: 'active_sessions' },
    { title: '最近成功登录', dataIndex: 'last_login_at', render: time },
    { title: '创建时间', dataIndex: 'created_at', render: time },
    { title: '查看', render: (_, row) => <Space wrap>
      <Button aria-label={`查看 ${row.username} 的班级`} size="small" onClick={() => inspect(row, 'classes')}>班级</Button>
      <Button aria-label={`查看 ${row.username} 的导入`} size="small" onClick={() => inspect(row, 'imports')}>导入</Button>
      <Button aria-label={`查看 ${row.username} 的日志`} size="small" onClick={() => inspect(row, 'security-events')}>日志</Button>
      <Button aria-label={`查看 ${row.username} 的业务日志`} size="small" onClick={() => inspect(row, 'business-events')}>业务日志</Button>
    </Space> },
    { title: '账号管理', render: (_, row) => <Dropdown trigger={['click']} menu={{ items: [row.is_active ? 'disable' : 'enable', 'revoke-sessions', 'reset-password', row.is_admin ? 'revoke-admin' : 'grant-admin']
      .map(action => ({ key: action, label: accountActionNames[action], disabled: action === 'reset-password' && !row.is_active })),
      onClick: ({ key }) => setSelectedAction({ id: row.id, username: row.username || row.id, action: key }) }}>
      <Button aria-label={`管理账号 ${row.username}`} size="small">管理账号</Button>
    </Dropdown> },
  ] : section === 'classes' ? [
    { title: '所属账号', render: (_, row) => row.teacher_username || '历史未归属' },
    { title: '班级', dataIndex: 'name' }, { title: '年级', dataIndex: 'grade' }, { title: '学年', dataIndex: 'school_year' },
    { title: '在班学生', dataIndex: 'student_count' }, { title: '作业数', dataIndex: 'assignment_count' },
  ] : section === 'imports' ? [
    { title: '所属账号', render: (_, row) => row.teacher_username || '历史未归属' },
    { title: '批次', dataIndex: 'id', ellipsis: true },
    { title: '状态', dataIndex: 'status', render: value => importStatuses[value] || value },
    { title: '阶段', render: (_, row) => ['completed', 'completed_with_unassigned', 'ended_partial', 'cancelled', 'failed'].includes(row.status || '')
      ? importStatuses[row.status!] : importStages[row.stage!] || row.stage },
    { title: '当前候选题数', dataIndex: 'candidate_count' }, { title: '当前正式题数', dataIndex: 'question_count' },
    { title: '源文件', render: (_, row) => row.files_purged_at ? '已清理' : '未清理' },
    { title: '创建时间', dataIndex: 'created_at', render: time },
  ] : section === 'business-events' ? [
    { title: '时间', dataIndex: 'occurred_at', render: time },
    { title: '操作账号', dataIndex: 'actor_username' },
    { title: '操作', dataIndex: 'action', render: value => actions[value] || value },
    { title: '对象类型', dataIndex: 'object_type', render: value => objectTypes[value] || value },
    { title: '对象编号', dataIndex: 'object_id', ellipsis: true },
    { title: '结果', dataIndex: 'outcome', render: value => outcomes[value] || value },
    { title: '原因', dataIndex: 'reason', render: value => value || '—' },
  ] : [
    { title: '时间', dataIndex: 'occurred_at', render: time },
    { title: '已验证账号', render: (_, row) => row.username || '未建立身份' },
    { title: '事件', dataIndex: 'action', render: value => actions[value] || value },
    { title: '结果', dataIndex: 'outcome', render: value => outcomes[value] || value },
  ]
  return <Card>
    <Space wrap style={{ marginBottom: 16 }}>
      {section === 'accounts' && <>
        <Input.Search aria-label="搜索教师账号" placeholder="搜索教师账号" allowClear onSearch={value => { setKeyword(value.trim()); setPage(1) }} style={{ width: 220 }} />
        <Select virtual={false} aria-label="账号状态" value={stateFilter} style={{ width: 140 }} onChange={value => { setStateFilter(value); setPage(1) }}
          options={[{ value: '', label: '全部状态' }, { value: 'true', label: '启用' }, { value: 'false', label: '停用' }]} />
      </>}
      {(section === 'classes' || section === 'imports') && !teacherId && <Select virtual={false} aria-label="资料归属" value={legacy ? 'legacy' : 'all'} style={{ width: 160 }}
        onChange={value => { setLegacy(value === 'legacy'); setPage(1) }} options={[{ value: 'all', label: '全部归属' }, { value: 'legacy', label: '历史未归属' }]} />}
      {section === 'imports' && <Select virtual={false} aria-label="筛选导入状态" value={stateFilter} style={{ width: 220 }}
        onChange={value => { setStateFilter(value); setPage(1) }} options={[{ value: '', label: '全部导入状态' },
          ...Array.from(new Set([...Object.keys(importStatuses), ...availableStatuses])).map(value => ({ value, label: importStatuses[value] || value }))]} />}
      {section === 'security-events' && <>
        <Select virtual={false} aria-label="日志事件" value={action} style={{ width: 160 }} onChange={value => { setAction(value); setPage(1) }}
          options={[{ value: '', label: '全部事件' }, ...Object.entries(actions).filter(([key]) => ['login', 'register', 'invite_create', 'invite_revoke',
            'admin_action', 'password_change', 'password_reset'].includes(key)).map(([value, label]) => ({ value, label }))]} />
      </>}
      {section === 'business-events' && <Input.Search aria-label="筛选业务操作" placeholder="操作名称或接口路径" allowClear style={{ width: 220 }}
        onSearch={value => { setAction(Object.keys(actions).find(key => actions[key] === value.trim()) || value.trim()); setPage(1) }} />}
      {(section === 'security-events' || section === 'business-events') && <>
        <Select virtual={false} aria-label="日志结果" value={stateFilter} style={{ width: 180 }} onChange={value => { setStateFilter(value); setPage(1) }}
          options={[{ value: '', label: '全部结果' }, ...Object.entries(outcomes).map(([value, label]) => ({ value, label }))]} />
        <label>开始日期<Input type="date" aria-label="日志开始日期" value={since} style={{ width: 155 }} onChange={event => { setSince(event.target.value); setPage(1) }} /></label>
        <label>结束日期<Input type="date" aria-label="日志结束日期" value={until} style={{ width: 155 }} onChange={event => { setUntil(event.target.value); setPage(1) }} /></label>
      </>}
      <Button aria-label="重新读取" onClick={() => setRevision(value => value + 1)} loading={loading}>重新读取</Button>
    </Space>
    {section === 'accounts' && <Typography.Paragraph type="secondary">有效会话只统计未闲置过期、未到绝对期限且账号启用的会话，不等同于当前在线人数。旧数据可能没有登录日志。</Typography.Paragraph>}
    {section === 'imports' && <Typography.Paragraph type="secondary">统计当前保留的候选题及来源为该批次的未归档正式题；不是历史累计成功入库次数，去重合并不重复计数。</Typography.Paragraph>}
    {section === 'security-events' && <Typography.Paragraph type="secondary">此处为认证与邀请事件，不包含完整教学操作日志。失败登录可能未建立身份；按账号筛选会包含该账号摘要对应的失败记录。</Typography.Paragraph>}
    {section === 'business-events' && <Typography.Paragraph type="secondary">记录管理操作及教学、批改、题库和导入请求的事务提交或失败。后台处理详情仍在对应任务记录中；日志不记录请求正文、密码、重置码或学生答案。</Typography.Paragraph>}
    {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} />}
    <Table<Row> rowKey="id" columns={columns} dataSource={result.items} loading={loading} scroll={{ x: ['imports', 'accounts', 'business-events'].includes(section) ? 1200 : 850 }}
      pagination={{ current: page, pageSize: 20, total: result.total, showSizeChanger: false, onChange: setPage }} />
    <AccountActionDialog target={selectedAction} onClose={() => setSelectedAction(null)} onChanged={() => setRevision(value => value + 1)} />
  </Card>
}
