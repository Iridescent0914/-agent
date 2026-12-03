import { Alert, Button, Card, Progress, Select, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiGet, apiPost } from '../api/client'

interface GradingJob {
  id: string
  status: string
  student_code: string
  student_name: string
  submission_id: string | null
  error_message: string | null
  grading_url: string
  recognition_url: string
  summary: { correct_count?: number; incorrect_count?: number; needs_review_count?: number }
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
  completed: '批改完成', needs_attention: '需要处理', failed: '批改失败', skipped: '已有成绩，已跳过', cancelled: '已停止',
}

export function AssignmentBatchGradingPanel({ assignmentId, refreshKey }: { assignmentId: string; refreshKey: string }) {
  const base = `/internal/stage6/assignments/${assignmentId}/grading`
  const operationKey = `assignment-grading-operation:${assignmentId}`
  const [overview, setOverview] = useState<GradingOverview | null>(null)
  const [runId, setRunId] = useState<string>()
  const [run, setRun] = useState<GradingRun | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const abort = useRef(new AbortController())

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
      setRunId(current => current ?? value.active_run_id ?? value.runs[0]?.id)
      setError(null)
    }).catch(value => { if (!controller.signal.aborted) setError((value as Error).message) })
    return () => controller.abort()
  }, [base, refreshKey, refresh])

  useEffect(() => {
    if (!runId) return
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
  const columns: ColumnsType<GradingJob> = [
    { title: '学生', width: 170, render: (_, row) => `${row.student_code} · ${row.student_name}` },
    { title: '批改状态', width: 150, render: (_, row) => <Tag color={row.status === 'completed' ? 'green'
      : ['needs_attention', 'failed'].includes(row.status) ? 'orange' : undefined}>{labels[row.status] ?? row.status}</Tag> },
    { title: '结果', width: 200, render: (_, row) => row.submission_id && row.status !== 'skipped' ? <Space wrap>
      <span>正确 {row.summary.correct_count ?? 0}</span><span>错误 {row.summary.incorrect_count ?? 0}</span>
      {!!row.summary.needs_review_count && <span>{row.status === 'equivalence' ? '待判定' : '待处理'} {row.summary.needs_review_count}</span>}
    </Space> : '—' },
    { title: '详情', render: (_, row) => <Space direction="vertical">
      {row.error_message && <Typography.Text type="warning">{row.error_message}</Typography.Text>}
      <Space wrap>
        {row.submission_id && <Link to={row.grading_url}>查看成绩</Link>}
        {['needs_attention', 'failed'].includes(row.status) && <Link to={row.recognition_url}>查看答题卡</Link>}
      </Space>
    </Space> },
  ]
  return <Card title="全部批改">
    <Space direction="vertical" size="middle" className="full-width">
      <Typography.Paragraph style={{ marginBottom: 0 }}>
        匹配完成后点击“全部批改”，系统会自动提取答案、判分并保存成绩，无需逐页确认或逐题采用。
        照片将用于已配置的识别服务，已有成绩会跳过；缺页、无法辨认或无法确定的题目单独提示。
      </Typography.Paragraph>
      {error && <Alert type="error" showIcon message={error} />}
      {pollError && <Alert type="warning" showIcon message={pollError} />}
      {overview?.matching_in_progress && <Typography.Text type="secondary">照片正在上传或匹配，请完成后再批改。</Typography.Text>}
      {overview && !overview.configuration.real_provider_available && <Typography.Text type="secondary">启用真实视觉模型后可批改正式作业。</Typography.Text>}
      <Space wrap>
        <Button type="primary" aria-label="全部批改" loading={busy} disabled={busy || !overview?.can_start || running} onClick={start}>全部批改</Button>
        <Typography.Text>可批改 {overview?.ready_count ?? 0} / {overview?.student_count ?? 0} 人</Typography.Text>
        <Button disabled={busy} onClick={() => setRefresh(value => value + 1)}>刷新批改进度</Button>
        {running && <Button disabled={busy} onClick={() => act('cancel')}>停止后续批改</Button>}
        {run && !running && (run.attention_count > 0 || run.cancelled_count > 0) && <Button disabled={busy || overview?.matching_in_progress}
          onClick={() => act('retry')}>重试异常批改</Button>}
      </Space>
      {!!overview?.runs.length && <Select aria-label="选择批改批次" value={runId} style={{ width: 300, maxWidth: '100%' }}
        options={overview.runs.map(value => ({ value: value.id, label: `${new Date(value.created_at).toLocaleString()} · ${labels[value.status]}` }))}
        onChange={setRunId} />}
      {run && <>
        <Space wrap><Tag>{labels[run.status]}</Tag><span>完成 {run.completed_count} 人</span>
          <span>待处理 {run.attention_count} 人</span><span>已跳过 {run.skipped_count} 人</span></Space>
        <Progress percent={run.total_count ? Math.round((run.total_count - run.pending_count) / run.total_count * 100) : 0}
          status={running ? 'active' : run.attention_count || run.cancelled_count ? 'normal' : 'success'} />
        {running && <Typography.Text type="secondary">正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。</Typography.Text>}
        <Table rowKey="id" columns={columns} dataSource={run.jobs} pagination={{ defaultPageSize: 20, showSizeChanger: true }} scroll={{ x: 700 }} />
      </>}
    </Space>
  </Card>
}
