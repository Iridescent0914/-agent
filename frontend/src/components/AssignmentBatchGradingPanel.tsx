import { Alert, Button, Card, Image, Progress, Space, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiGet, apiPost, apiUrl } from '../api/client'
import type { AnswerUploadBatch, AnswerUploadImage, AnswerUploadStudent } from '../types/answerUploads'

interface ExtractionPage {
  page_no: number
  status: string
  error_code?: string | null
  error_message?: string | null
  task_id: string | null
  task_revision_no: number | null
  can_retry: boolean
}
interface GradingJob {
  id: string
  run_id?: string | null
  paper_instance_id?: string
  status: string
  student_code: string
  student_name: string
  submission_id: string | null
  error_code?: string | null
  error_message: string | null
  grading_url: string
  recognition_url: string
  issues?: Array<{ order_no: number; subquestion_no?: number | null; blank_no?: number | null; page_no?: number | null; message: string; advice: string }>
  pages?: ExtractionPage[]
}
interface GradingRun {
  id: string
  has_runs?: boolean
  photo_issues?: AnswerUploadImage[]
  status: string
  workflow_status?: string
  retrying_count?: number
  total_count: number
  completed_count: number
  graded_count: number
  attention_count: number
  skipped_count: number
  cancelled_count: number
  pending_count: number
  jobs: GradingJob[]
}
const active = (status?: string) => status === 'queued' || status === 'running' || status === 'uploading'
const labels: Record<string, string> = {
  uploading: '等待上传完成', queued: '排队中', running: '处理中', processing: '处理中', retrying: '自动重试中',
  completed: '完成', needs_attention: '需人工处理', cancelled: '已停止',
}

export function AssignmentBatchGradingPanel({ assignmentId, batch, students, studentScoped, refreshKey, busy, onPhotoAction, onContinueGrading, onSettled, onRunningChange }: {
  assignmentId: string; batch: AnswerUploadBatch | null; students: AnswerUploadStudent[]; studentScoped: boolean
  refreshKey: number; busy: boolean; onPhotoAction: (image: AnswerUploadImage, action: 'retry' | 'ignore' | 'use') => void
  onSettled: () => void
  onContinueGrading: () => void
  onRunningChange: (value: boolean) => void
}) {
  const base = `/internal/stage6/assignments/${assignmentId}/grading`
  const runId = batch?.grading_run_id
  const paperId = studentScoped ? students[0]?.paper_instance_id : undefined
  const [run, setRun] = useState<GradingRun | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [actionBusy, setActionBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const settled = useRef<string>()
  const onSettledRef = useRef(onSettled)
  onSettledRef.current = onSettled
  const operations = useRef(new Map<string, { operation_id: string; expected_task_id: string; expected_task_revision_no: number }>())
  const lifecycle = useRef(new AbortController())
  useEffect(() => {
    const controller = new AbortController()
    lifecycle.current = controller
    return () => controller.abort()
  }, [])

  useEffect(() => {
    setError(null)
    // Abort old reads during a mutation, then restart even if the previous
    // run had stopped polling in a terminal state.
    if (!batch || busy || actionBusy || studentScoped && !paperId) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let failures = 0
    const poll = async () => {
      try {
        const value = await apiGet<GradingRun>(`${base}/progress${paperId ? `?paper_instance_id=${paperId}` : ''}`, controller.signal)
        if (controller.signal.aborted) return
        setRun(value.has_runs === false ? null : value); setError(null); failures = 0
        if (active(value.status)) settled.current = undefined
        else {
          const signature = JSON.stringify([value.id, value.status, value.completed_count,
            value.attention_count, value.skipped_count, value.cancelled_count])
          if (settled.current !== signature) {
            settled.current = signature
            onSettledRef.current()
          }
        }
        if (active(value.status) || value.status === 'needs_attention') timer = setTimeout(poll, 2000)
      } catch (reason) {
        if (controller.signal.aborted) return
        if (++failures >= 3) setError('进度暂时无法读取，后台会继续处理，页面将自动重新连接。')
        timer = setTimeout(poll, failures >= 3 ? 30000 : 2000)
      }
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [base, batch?.id, runId, paperId, studentScoped, refreshKey, refresh, busy, actionBusy])

  const retryPage = async (job: GradingJob, page: ExtractionPage) => {
    if (!run || actionBusy || !page.task_id || page.task_revision_no == null) return
    const targetRun = job.run_id ?? runId
    if (!targetRun) return
    const key = `${targetRun}:${job.id}:${page.page_no}`
    const previous = operations.current.get(key)
    const request = previous?.expected_task_id === page.task_id && previous.expected_task_revision_no === page.task_revision_no ? previous : {
      operation_id: crypto.randomUUID(), expected_task_id: page.task_id, expected_task_revision_no: page.task_revision_no,
    }
    operations.current.set(key, request); setActionBusy(true)
    try {
      await apiPost<GradingRun>(`${base}/runs/${targetRun}/jobs/${job.id}/pages/${page.page_no}/retry-extraction`, request, lifecycle.current.signal)
      if (!lifecycle.current.signal.aborted) { operations.current.delete(key); settled.current = undefined; setRefresh(value => value + 1) }
    } catch (reason) {
      if (!lifecycle.current.signal.aborted) { setError((reason as Error).message); setRefresh(value => value + 1) }
    } finally { if (!lifecycle.current.signal.aborted) setActionBusy(false) }
  }

  const matching = batch?.status === 'queued' || batch?.status === 'running'
  const grading = !!batch?.auto_resume_pending || !!run && active(run.status) || !!runId && !run
  const final = !!batch && batch.status !== 'uploading' && !matching && !grading
  useEffect(() => { onRunningChange(matching || grading) }, [matching, grading, onRunningChange])
  const photos = final ? run?.photo_issues ?? batch.images.filter(image => ['failed', 'needs_attention'].includes(image.status)) : []
  const jobs = final ? run?.jobs.filter(job => ['failed', 'needs_attention', 'cancelled'].includes(job.status)) ?? [] : []
  const missing = final ? students.filter(student => !student.collected && !student.submission_id && !run?.jobs.some(job => job.paper_instance_id === student.paper_instance_id)) : []
  const total = students.length || run?.total_count || 0
  const collected = students.filter(student => student.collected).length
  const unsubmitted = students.filter(student => student.grading_status === 'unsubmitted')
  const legacyReviews = final && !runId ? students.filter(student => student.grading_status === 'needs_review') : []
  const saved = students.filter(student => !!student.submission_id).length
  const completed = students.filter(student => student.grading_status === 'completed').length
  const legacy = final && !runId && !run && batch.status !== 'cancelled'
  const legacyComplete = legacy && total > 0 && completed === total
  const legacyPending = legacy && unsubmitted.length > 0
  const matchingPercent = batch?.uploaded_count ? Math.round((batch.uploaded_count - batch.pending_count) / batch.uploaded_count * 100) : 0
  const gradingPercent = run?.total_count ? Math.round((run.total_count - run.pending_count) / run.total_count * 100) : legacy && total ? Math.round(completed / total * 100) : 0
  return <>
    <Card size="small" title="处理进度">
      <Space direction="vertical" size="middle" className="full-width">
        <section aria-label="匹配结果">
          <Typography.Text strong>匹配结果：</Typography.Text>
          <Typography.Text>{batch ? `${labels[batch.workflow_status ?? batch.status] ?? batch.status} · 已归入 ${batch.matched_count} 张，相同照片 ${batch.duplicate_count} 张` : '等待上传'}</Typography.Text>
          {!!batch?.retrying_count && <Typography.Text> · 重试 {batch.retrying_count} 张</Typography.Text>}
          <Progress size="small" percent={matchingPercent} status={matching ? 'active' : batch?.attention_count ? 'normal' : batch ? 'success' : 'normal'} />
        </section>
        <section aria-label="批改进度">
          <Typography.Text strong>批改进度：</Typography.Text>
          <Typography.Text>{run ? `${labels[run.workflow_status ?? run.status] ?? run.status} · 已完成 ${run.completed_count} / ${run.total_count} 人`
            : batch?.auto_resume_pending ? `正在自动继续批改 · 已有成绩 ${saved} / ${total} 人`
              : matching ? '等待匹配完成' : legacyComplete ? `完成 · 已有成绩 ${saved} / ${total} 人`
              : legacy ? `未关联批改任务 · 已有成绩 ${saved} / ${total} 人${unsubmitted.length ? ` · ${unsubmitted.length} 人未批改` : ''}` : '等待开始'}</Typography.Text>
          {!!run?.skipped_count && <Typography.Text> · 已有成绩 {run.skipped_count} 人</Typography.Text>}
          {!!run?.retrying_count && <Typography.Text> · 重试 {run.retrying_count} 项</Typography.Text>}
          {final && !!run?.attention_count && <Typography.Text type="warning"> · 需人工处理 {run.attention_count} 人</Typography.Text>}
          <Progress size="small" percent={gradingPercent} status={grading ? 'active' : run?.attention_count ? 'normal' : run || legacyComplete ? 'success' : 'normal'} />
        </section>
        <section aria-label="答题卡收齐情况"><Typography.Text strong>{studentScoped ? '学生' : '全班'}答题卡收齐情况 · {collected} / {total} 人</Typography.Text>
          {matching && <Typography.Text type="secondary"> · 正在匹配，结束后确认缺页情况</Typography.Text>}
        </section>
        {(matching || grading) && <Typography.Text type="secondary">正在后台处理并自动重试，进度会自动更新。可离开页面，稍后回来查看结果。</Typography.Text>}
        {final && (run?.status === 'completed' && !unsubmitted.length || legacyComplete) && !photos.length && !jobs.length && !missing.length && <Typography.Text type="success">本轮处理完成，无需人工处理。完整成绩可返回本批学生列表查看。</Typography.Text>}
        {legacy && !legacyComplete && <Alert type="warning" showIcon
          message={legacyPending ? `照片已匹配，但仍有 ${unsubmitted.length} 份作业尚未批改` : legacyReviews.length ? '已有成绩中仍有题目需要人工判分' : '照片已匹配，尚未确认批改结果'}
          description={legacyPending ? '这是未关联自动批改任务的上传批次。继续后会复用已有照片进行识别和自动批改，保留已有成绩，无需重新上传。'
            : legacyReviews.length ? '请对照答题卡直接人工判定对错。' : '匹配完成不代表批改完成，请返回本批学生列表查看成绩或处理异常。'}
          action={legacyPending && <Button disabled={busy || batch.synthetic} onClick={onContinueGrading}>继续批改未完成作业</Button>} />}
        {error && <Alert type="warning" showIcon message={error} />}
      </Space>
    </Card>
    {(photos.length > 0 || jobs.length > 0 || missing.length > 0 || legacyReviews.length > 0) && <Card size="small" title="需要人工处理">
      <Space direction="vertical" size="middle" className="full-width">
        {legacyReviews.map(student => <Alert key={student.paper_instance_id} type="warning" showIcon
          message={`${student.student_code} · ${student.student_name}`} description={<Link to={`/paper-instances/${student.paper_instance_id}/grading`}>人工判对／错</Link>} />)}
        {photos.map(image => <Alert key={image.id} type="warning" showIcon message={image.filename} description={<Space direction="vertical">
          <Typography.Text>{image.error_message || '照片未能匹配到有效答题页'}</Typography.Text>
          <Typography.Text>{image.error_code && /BUDGET|USAGE_UNKNOWN|AUTH|PERMISSION|CONFIG|MODEL_NOT_FOUND/.test(image.error_code)
            ? '请联系维护人员核对识别额度、调用用量或服务配置，修复后再处理本张照片。'
            : '请核对短码与页码；编号不清时重新选择清晰照片上传，重复答题页请选择采用哪张。'}</Typography.Text>
          {image.image_url && <Image width={90} src={apiUrl(image.image_url)} alt={`异常照片 ${image.filename}`} />}
          <Space wrap>
            {image.can_retry && <Button size="small" disabled={busy} onClick={() => onPhotoAction(image, 'retry')}>重试本张识别</Button>}
            {image.can_use && <Button size="small" disabled={busy} onClick={() => onPhotoAction(image, 'use')}>使用这张照片</Button>}
            {image.can_ignore && <Button size="small" disabled={busy} onClick={() => onPhotoAction(image, 'ignore')}>忽略照片</Button>}
          </Space>
        </Space>} />)}
        {jobs.map(job => <Alert key={job.id} type="warning" showIcon message={`${job.student_code} · ${job.student_name}`} description={<Space direction="vertical">
          {job.error_code && /BUDGET|USAGE_UNKNOWN|AUTH|PERMISSION|CONFIG/.test(job.error_code) && <Typography.Text type="warning">{job.error_message}</Typography.Text>}
          {!job.submission_id && students.find(student => student.paper_instance_id === job.paper_instance_id)?.artifacts
            .filter(artifact => artifact.missing_page_nos.length > 0).map(artifact => <Typography.Text key={artifact.artifact_id}>
              缺答题页 {artifact.missing_page_nos.join('、')}，请补齐对应照片后继续。
            </Typography.Text>)}
          {job.issues?.length ? job.issues.map((issue, index) => <div key={index}>
            <Typography.Text>{issue.page_no ? `第 ${issue.page_no} 页 · ` : ''}第 {issue.order_no} 题{issue.subquestion_no ? `（${issue.subquestion_no}）第 ${issue.blank_no} 空` : ''}：{issue.message}</Typography.Text>
            <div><Typography.Text type="secondary">{issue.advice}</Typography.Text></div>
          </div>) : <Typography.Text>{job.error_message || '本份作业未能自动处理完成，请检查答题卡或联系维护人员。'}</Typography.Text>}
          {job.pages?.filter(page => ['failed', 'missing'].includes(page.status)).map(page => <Space key={page.page_no} wrap>
            <Typography.Text>答题页 {page.page_no}：{page.error_message || '缺少有效照片'}</Typography.Text>
            {page.can_retry && <Button size="small" disabled={actionBusy} aria-label={`重新提取 ${job.student_code} 第 ${page.page_no} 页`} onClick={() => retryPage(job, page)}>重新提取本页</Button>}
          </Space>)}
          <Link to={job.grading_url}>人工判对／错</Link>
          {!job.submission_id || job.pages?.some(page => ['failed', 'missing'].includes(page.status)) ? <>
            <Typography.Text type="secondary">请按上述原因补齐清晰答题页，或调整识别服务配置后处理本页。</Typography.Text>
            <Link to={job.recognition_url}>查看或补传答题卡</Link>
          </> : null}
        </Space>} />)}
        {missing.map(student => <Alert key={student.paper_instance_id} type="warning" showIcon message={`${student.student_code} · ${student.student_name}`} description={
          student.artifacts.length ? student.artifacts.filter(artifact => artifact.missing_page_nos.length).map(artifact => <div key={artifact.artifact_id}>
            缺答题页 {artifact.missing_page_nos.join('、')}，请选择缺少的照片后点击“上传并批改”。
          </div>) : '尚无可匹配的答题卡，请确认已生成并使用本次作业的答题卡。'
        } />)}
      </Space>
    </Card>}
  </>
}
