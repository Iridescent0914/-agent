import { Alert, Button, Card, Progress, Space, Tag, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { apiGet, apiPost, downloadAssignmentExport } from '../api/client'
import { useTeachingAccess } from './TeachingAccess'

interface ExportJob {
  export_kind: 'full' | 'required' | 'personalized'
  id: string; status: string; total_count: number; completed_count: number
  queue_position: number | null; attempt_count: number; expires_at: string | null
  filename: string; error_message: string | null; can_download: boolean
}
const active = (job: ExportJob | null) => !!job && ['queued', 'preparing', 'rendering', 'packaging'].includes(job.status)
const labels: Record<string, string> = {
  queued: '排队中', preparing: '准备试卷中', rendering: '生成 PDF 中', packaging: '打包中', completed: '导出完成',
  failed: '导出失败', cancelled: '已取消', expired: '文件已过期', stale: '试卷已变化',
}

export function AssignmentExportPanel({ assignmentId, ready }: { assignmentId: string; ready: boolean }) {
  return <Card size="small" title="作业导出">
    <Space direction="vertical" size="large" style={{ width: '100%' }}>
      <Typography.Text type="secondary">必做题统一打印；个性作业按学号分文件夹发放。每人 PDF 包含个性化、历史回顾题目及完整答题卡，必做题也填写在自己的答题卡上。</Typography.Text>
      <ExportOption assignmentId={assignmentId} ready={ready} kind="required" />
      <ExportOption assignmentId={assignmentId} ready={ready} kind="personalized" />
      <Typography.Text type="secondary">提交后可离开页面，返回此作业可查看进度和下载结果。导出文件默认保留 24 小时。</Typography.Text>
    </Space>
  </Card>
}

function ExportOption({ assignmentId, ready, kind }: { assignmentId: string; ready: boolean; kind: 'required' | 'personalized' }) {
  const common = kind === 'required'
  const buttonText = common ? '打印必做题' : '一键导出全班个性作业'
  const { locked, status: authStatus } = useTeachingAccess()
  const [job, setJob] = useState<ExportJob | null>(null)
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [statusError, setStatusError] = useState('')
  const [revision, setRevision] = useState(0)
  const mutation = useRef(false)
  const controller = useRef<AbortController | null>(null)
  const base = `/assignments/${assignmentId}/export-jobs`
  useEffect(() => {
    if (locked || authStatus !== 'authenticated') return
    const abort = new AbortController()
    controller.current = abort
    let timer: ReturnType<typeof setTimeout> | undefined
    let pending = false
    async function refresh() {
      if (document.hidden || pending || abort.signal.aborted || mutation.current) return
      pending = true
      let retry = false
      try {
        const result = await apiGet<{ items: ExportJob[] }>(`${base}?export_kind=${kind}`, abort.signal)
        if (!abort.signal.aborted && !mutation.current) { setJob(result.items[0] ?? null); setStatusError(''); retry = active(result.items[0] ?? null) }
      } catch (reason) {
        if (!abort.signal.aborted) { setStatusError((reason as Error).message); retry = true }
      } finally {
        pending = false
        if (!abort.signal.aborted) {
          setLoading(false)
          // Polling does not send activity/keep-alive requests or reset idle logout.
          if (retry) timer = setTimeout(refresh, 3000)
        }
      }
    }
    const visible = () => { if (!document.hidden) { clearTimeout(timer); void refresh() } }
    void refresh()
    document.addEventListener('visibilitychange', visible)
    return () => { abort.abort(); clearTimeout(timer); document.removeEventListener('visibilitychange', visible) }
  }, [base, kind, locked, authStatus, revision])
  async function act(action: 'create' | 'cancel' | 'download') {
    if (busy || locked) return
    mutation.current = true
    // Discard an older GET so it cannot overwrite a newer POST result.
    controller.current?.abort()
    const abort = new AbortController()
    controller.current = abort
    setBusy(true); setError('')
    try {
      if (action === 'download' && job) await downloadAssignmentExport(assignmentId, job.id, job.filename, abort.signal)
      else setJob(await apiPost<ExportJob>(action === 'cancel' && job ? `${base}/${job.id}/cancel` : base,
        action === 'create' ? { export_kind: kind } : {}, abort.signal))
    } catch (reason) { if (!abort.signal.aborted) setError((reason as Error).message) }
    finally { mutation.current = false; setBusy(false); setRevision(value => value + 1) }
  }
  useEffect(() => () => { controller.current?.abort() }, [assignmentId])
  const running = active(job)
  const percent = job ? Math.min(job.status === 'completed' ? 100 : 95, Math.round(job.completed_count / Math.max(job.total_count, 1) * 100)) : 0
  return <section aria-label={common ? '必做题导出' : '个性作业导出'}>
    <Space direction="vertical" style={{ width: '100%' }}>
      <Space wrap>
        <Button loading={busy} disabled={!ready || loading || running || locked} onClick={() => void act('create')}
          title={ready ? common ? '核对全班必做题一致后，生成一份共用 PDF' : '生成全部学生的个性化、历史回顾题目及完整答题卡，按学号分文件夹打包' : '请先确认并发布所有学生的试卷'}>{buttonText}</Button>
        {job && <Tag color={job.status === 'completed' ? 'green' : job.status === 'failed' ? 'red' : 'blue'}>{labels[job.status] ?? job.status}</Tag>}
        {running && <Button disabled={busy || locked} onClick={() => void act('cancel')}>取消导出</Button>}
        {job?.can_download && !statusError && <Button type="primary" loading={busy} disabled={locked} onClick={() => void act('download')}>{common ? '下载必做题 PDF' : '下载个性作业 ZIP'}</Button>}
        {(error || statusError) && <Button disabled={busy || locked} onClick={() => { setError(''); setLoading(true); setRevision(value => value + 1) }}>刷新导出状态</Button>}
      </Space>
      {job?.status === 'queued' && <Typography.Text>等待生成{job.queue_position ? `，当前排队第 ${job.queue_position} 位` : ''}{job.attempt_count > 0 ? '（上次生成中断，自动重试中）' : ''}。</Typography.Text>}
      {job && (running && job.status !== 'queued' || job.status === 'completed') && <div>
        <Typography.Text>已生成 {job.completed_count} / {job.total_count} 份{common ? '共用必做题' : '学生'} PDF{job.status === 'packaging' ? '，正在打包' : ''}</Typography.Text>
        <Progress percent={percent} status={job.status === 'completed' ? 'success' : 'active'} />
      </div>}
      {job?.status === 'completed' && job.expires_at && <Typography.Text type="secondary">可重复下载，有效期至 {new Date(job.expires_at).toLocaleString('zh-CN')}。</Typography.Text>}
      {job && ['failed', 'stale', 'expired', 'cancelled'].includes(job.status) && <Alert type={job.status === 'failed' ? 'error' : 'info'} showIcon
        message={job.status === 'expired' ? `导出文件已过期，请重新点击“${buttonText}”` : job.status === 'stale' ? '试卷或学生状态已变化，请重新导出' : job.status === 'cancelled' ? '已取消本次导出，可重新提交' : job.error_message || '导出失败，请重试'} />}
      {(error || statusError) && <Alert type="error" showIcon message="导出操作失败" description={error || statusError} />}
    </Space>
  </section>
}
