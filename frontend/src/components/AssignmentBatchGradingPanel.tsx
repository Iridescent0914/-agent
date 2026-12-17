import { Alert, Button, Card, Progress, Select, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiGet, apiPost } from '../api/client'
import { privateStorageKey } from '../utils/privateStorage'

interface ExtractionPage {
  page_no: number
  status: 'waiting' | 'missing' | 'extracting' | 'extracted' | 'failed'
  error_code?: string | null
  error_message: string | null
  task_id: string | null
  task_revision_no: number | null
  can_retry: boolean
}
interface GradingJob {
  id: string
  status: string
  student_code: string
  student_name: string
  submission_id: string | null
  error_code?: string | null
  error_message: string | null
  grading_url: string
  recognition_url: string
  summary: { correct_count?: number; incorrect_count?: number; needs_review_count?: number }
  pages?: ExtractionPage[]
}
interface GradingRun {
  id: string
  operation_id: string
  status: string
  revision_no: number
  total_count: number
  completed_count: number
  graded_count: number
  attention_count: number
  skipped_count: number
  cancelled_count: number
  pending_count: number
  jobs: GradingJob[]
}
interface GradingOverview {
  ready_count: number
  student_count: number
  matching_in_progress: boolean
  can_start: boolean
  configuration: { real_provider_available: boolean }
  active_run_id: string | null
  runs: Array<{ id: string; status: string; created_at: string }>
}
const labels: Record<string, string> = {
  queued: '等待批改', running: '批改中', extracting: '提取答案中', equivalence: '判分中',
  completed: '批改完成', needs_attention: '未完成', failed: '批改失败', skipped: '已有成绩，已跳过', cancelled: '已停止',
}
const pageLabels: Record<ExtractionPage['status'], string> = {
  waiting: '等待提取', missing: '缺少照片', extracting: '提取中', extracted: '提取完成', failed: '提取失败',
}

export function AssignmentBatchGradingPanel({ assignmentId, refreshKey, uploadDriven = false, initialRunId, studentScoped = false }: {
  assignmentId: string; refreshKey: string; uploadDriven?: boolean; initialRunId?: string; studentScoped?: boolean
}) {
  const base = `/internal/stage6/assignments/${assignmentId}/grading`
  const operationKey = privateStorageKey(`assignment-grading-operation:${assignmentId}`)
  const [overview, setOverview] = useState<GradingOverview | null>(null)
  const [runId, setRunId] = useState<string>()
  const [run, setRun] = useState<GradingRun | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const abort = useRef(new AbortController())
  const pageOperations = useRef(new Map<string, {
    operation_id: string; expected_task_id: string; expected_task_revision_no: number
  }>())

  useEffect(() => { if (uploadDriven || initialRunId) setRunId(initialRunId) }, [initialRunId, uploadDriven])

  useEffect(() => {
    const controller = new AbortController()
    abort.current = controller
    return () => controller.abort()
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    apiGet<GradingOverview>(base, controller.signal).then(value => {
      if (controller.signal.aborted) return
      setOverview(value)
      setRunId(current => current ?? (uploadDriven ? undefined : value.active_run_id ?? value.runs[0]?.id))
      setError(null)
    }).catch(value => { if (!controller.signal.aborted) setError((value as Error).message) })
    return () => controller.abort()
  }, [base, refreshKey, refresh, uploadDriven])

  useEffect(() => {
    if (!runId) { setRun(null); return }
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let failures = 0
    const poll = async () => {
      try {
        const value = await apiGet<GradingRun>(`${base}/runs/${runId}`, controller.signal)
        if (controller.signal.aborted) return
        setRun(value); setPollError(null); failures = 0
        if (localStorage.getItem(operationKey) === value.operation_id) localStorage.removeItem(operationKey)
        if (['queued', 'running'].includes(value.status)) timer = setTimeout(poll, 2000)
        else {
          const summary = await apiGet<GradingOverview>(base, controller.signal)
          if (!controller.signal.aborted) setOverview(summary)
        }
      } catch (value) {
        if (controller.signal.aborted) return
        if (++failures >= 3) setPollError('批改进度暂时无法读取，后台会继续处理，请稍后刷新。')
        else timer = setTimeout(poll, 2000)
      }
    }
    setRun(current => current?.id === runId ? current : null)
    setPollError(null)
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [base, runId, operationKey, refresh])

  const start = async () => {
    if (busy) return
    setBusy(true); setError(null)
    try {
      const operation = localStorage.getItem(operationKey) ?? crypto.randomUUID()
      localStorage.setItem(operationKey, operation)
      const value = await apiPost<GradingRun>(`${base}/runs`, {
        operation_id: operation, external_processing_authorized: true,
      }, abort.current.signal)
      if (abort.current.signal.aborted) return
      localStorage.removeItem(operationKey)
      setRunId(value.id); setRun(value); setRefresh(current => current + 1)
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }
  const act = async (action: 'retry' | 'cancel') => {
    if (!run || busy) return
    setBusy(true); setError(null)
    try {
      const value = await apiPost<GradingRun>(`${base}/runs/${run.id}/${action}`,
        { expected_revision_no: run.revision_no }, abort.current.signal)
      if (abort.current.signal.aborted) return
      setRun(value); setRefresh(current => current + 1)
    } catch (value) { if (!abort.current.signal.aborted) { setError((value as Error).message); setRefresh(current => current + 1) } }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }
  const running = !!run && ['queued', 'running'].includes(run.status)
  const retryableRun = !!run && !running && (run.attention_count > 0 || run.cancelled_count > 0)
  const canGrade = !!overview && overview.configuration.real_provider_available && !overview.matching_in_progress
    && (overview.can_start || retryableRun && !overview.active_run_id)
  const retryPage = async (job: GradingJob, page: ExtractionPage) => {
    if (!run || busy || !page.can_retry || !page.task_id || page.task_revision_no == null) return
    const key = `${run.id}:${job.id}:${page.page_no}`
    const previous = pageOperations.current.get(key)
    const request = previous?.expected_task_id === page.task_id && previous.expected_task_revision_no === page.task_revision_no
      ? previous : { operation_id: crypto.randomUUID(), expected_task_id: page.task_id, expected_task_revision_no: page.task_revision_no }
    pageOperations.current.set(key, request)
    setBusy(true); setError(null)
    try {
      const value = await apiPost<GradingRun>(`${base}/runs/${run.id}/jobs/${job.id}/pages/${page.page_no}/retry-extraction`,
        request, abort.current.signal)
      if (abort.current.signal.aborted) return
      pageOperations.current.delete(key)
      setRun(value); setRefresh(current => current + 1)
    } catch (value) {
      if (!abort.current.signal.aborted) { setError((value as Error).message); setRefresh(current => current + 1) }
    } finally { if (!abort.current.signal.aborted) setBusy(false) }
  }
  const columns: ColumnsType<GradingJob> = [
    { title: '学生', width: 170, render: (_, row) => `${row.student_code} · ${row.student_name}` },
    { title: '批改状态', width: 150, render: (_, row) => <Tag color={row.status === 'completed' ? 'green'
      : ['needs_attention', 'failed'].includes(row.status) ? 'orange' : undefined}>{labels[row.status] ?? row.status}</Tag> },
    { title: '结果', width: 200, render: (_, row) => row.submission_id && row.status !== 'skipped' ? <Space wrap>
      <span>正确 {row.summary.correct_count ?? 0}</span><span>错误 {row.summary.incorrect_count ?? 0}</span>
      {!!row.summary.needs_review_count && <span>{row.status === 'equivalence' ? '等价模型判分中' : '模型未完成'} {row.summary.needs_review_count}</span>}
    </Space> : '—' },
    { title: '详情', render: (_, row) => <Space direction="vertical">
      {row.pages?.map(page => <Space key={page.page_no} wrap>
        <Tag color={page.status === 'extracted' ? 'green' : page.status === 'failed' || page.status === 'missing' ? 'orange' : undefined}>
          答题页 {page.page_no} · {pageLabels[page.status]}
        </Tag>
        {page.can_retry && <Button size="small" disabled={busy || overview?.matching_in_progress}
          aria-label={`重新提取 ${row.student_code} 第 ${page.page_no} 页`} onClick={() => retryPage(row, page)}>重新提取</Button>}
        {page.error_message && <Typography.Text type="warning">{page.error_message}</Typography.Text>}
      </Space>)}
      {row.error_message && !row.pages?.some(page => page.status === 'failed')
        && !(row.pages?.length && row.pages.every(page => page.status === 'extracted') && !row.submission_id)
        && <Typography.Text type="warning">{row.error_message}</Typography.Text>}
      {!row.submission_id && row.status === 'needs_attention' && !!row.pages?.length
        && row.pages.every(page => page.status === 'extracted')
        && <Typography.Text>答案提取完成，点击“重试批改异常”即可继续。</Typography.Text>}
      <Space wrap>
        {row.submission_id && <Link to={row.grading_url}>查看成绩</Link>}
        {!row.submission_id && row.pages?.some(page => page.error_code === 'ANSWERS_UNREADABLE')
          && <Link to={`${row.recognition_url}${row.recognition_url.includes('?') ? '&' : '?'}page_no=${row.pages.find(page => page.error_code === 'ANSWERS_UNREADABLE')!.page_no}`}>重新上传答题卡</Link>}
        {['needs_attention', 'failed'].includes(row.status) && (!row.pages?.length || row.pages.some(page => page.status === 'missing'))
          && <Link to={row.recognition_url}>补传答题卡</Link>}
      </Space>
    </Space> },
  ]
  return <Card title={uploadDriven ? '批改进度' : '全部批改'}>
    <Space direction="vertical" size="middle" className="full-width">
      <Typography.Paragraph style={{ marginBottom: 0 }}>
        {uploadDriven ? '点击“上传并批改”后，后台会在匹配结束后自动提取、批改并保存成绩。' : '点击“全部批改”后，已提取的答案直接判分，其余页面自动提取后批改并保存成绩。'}
        提取失败时可点击对应页的“重新提取”；若提示涂改、字迹不清或未拍全，请按提示重新上传答题页后再批改。
        照片将用于已配置的识别服务，已有成绩会跳过。
      </Typography.Paragraph>
      {error && <Alert type="error" showIcon message={error} />}
      {pollError && <Alert type="warning" showIcon message={pollError} />}
      {overview?.matching_in_progress && <Typography.Text type="secondary">照片正在上传或匹配，请完成后再批改。</Typography.Text>}
      {overview && !overview.configuration.real_provider_available && <Typography.Text type="secondary">启用真实视觉模型后可批改正式作业。</Typography.Text>}
      <Space wrap>
        {!uploadDriven && <Button type="primary" aria-label="全部批改" loading={busy} disabled={busy || !canGrade || running}
          onClick={() => retryableRun ? act('retry') : start()}>全部批改</Button>}
        {uploadDriven && retryableRun && <Button loading={busy} disabled={busy || !canGrade || running}
          onClick={() => act('retry')}>重试批改异常</Button>}
        <Typography.Text>可批改 {overview?.ready_count ?? 0} / {overview?.student_count ?? 0} 人</Typography.Text>
        <Button disabled={busy} onClick={() => setRefresh(value => value + 1)}>刷新批改进度</Button>
        {running && <Button disabled={busy} onClick={() => act('cancel')}>停止后续批改</Button>}
      </Space>
      {!studentScoped && !!overview?.runs.length && <Select aria-label="选择批改批次" value={runId} style={{ width: 300, maxWidth: '100%' }}
        options={overview.runs.map(value => ({ value: value.id, label: `${new Date(value.created_at).toLocaleString()} · ${labels[value.status]}` }))}
        onChange={setRunId} />}
      {run && <>
        <Space wrap><Tag>{labels[run.status]}</Tag><span>完成 {run.completed_count} 人</span>
          <span>未完成 {run.attention_count} 人</span><span>已跳过 {run.skipped_count} 人</span></Space>
        <Progress percent={run.total_count ? Math.round((run.total_count - run.pending_count) / run.total_count * 100) : 0}
          status={running ? 'active' : run.attention_count || run.cancelled_count ? 'normal' : 'success'} />
        {running && <Typography.Text type="secondary">正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。</Typography.Text>}
        <Table rowKey="id" columns={columns} dataSource={run.jobs} pagination={{ defaultPageSize: 20, showSizeChanger: true }} scroll={{ x: 700 }} />
      </>}
    </Space>
  </Card>
}
