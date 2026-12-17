import { Alert, Button, Card, Checkbox, Progress, Space, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { apiGet, apiPost, apiPostForm } from '../api/client'
import type { AnswerUploadBatch, AnswerUploadImage, AnswerUploadOverview } from '../types/answerUploads'
import { AssignmentBatchGradingPanel } from '../components/AssignmentBatchGradingPanel'
import { privateStorageKey } from '../utils/privateStorage'
import { notifyGradingProgress, watchGradingProgress } from '../utils/gradingProgress'

interface UploadSession {
  operation_id: string
  batch_id?: string
  files: string[]
  external_images_reviewed: boolean
  expected_count?: number
  recovered_files?: Array<{ file_index: number; filename: string }>
}

const fileKey = (file: File) => JSON.stringify([file.name, file.size, file.lastModified])

function readSession(key: string): UploadSession | null {
  try {
    const value = JSON.parse(localStorage.getItem(key) || 'null')
    return value && typeof value.operation_id === 'string' && Array.isArray(value.files) ? value : null
  } catch { return null }
}

export function AssignmentAnswerUploadPage() {
  const { assignmentId } = useParams()
  const [searchParams] = useSearchParams()
  const paperInstanceId = searchParams.get('paper_instance_id') ?? undefined
  const base = `/internal/stage6/assignments/${assignmentId}/answer-uploads`
  const storageKey = privateStorageKey(`answer-card-upload:${assignmentId}${paperInstanceId ? `:${paperInstanceId}` : ''}`)
  const [overview, setOverview] = useState<AnswerUploadOverview | null>(null)
  const [batchId, setBatchId] = useState<string>()
  const [batch, setBatch] = useState<AnswerUploadBatch | null>(null)
  const [files, setFiles] = useState<File[]>([])
  const [session, setSession] = useState<UploadSession | null>(() => readSession(storageKey))
  const [externalReviewed, setExternalReviewed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [processing, setProcessing] = useState(false)
  const [progress, setProgress] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)
  const abort = useRef(new AbortController())
  const input = useRef<HTMLInputElement>(null)
  const [refreshVersion, setRefreshVersion] = useState(0)

  useEffect(() => {
    if (!assignmentId) return
    return watchGradingProgress(assignmentId, () => setRefreshVersion(value => value + 1))
  }, [assignmentId, storageKey])

  useEffect(() => {
    const controller = new AbortController()
    abort.current = controller
    setOverview(null); setBatchId(undefined); setBatch(null); setFiles([]); setError(null)
    const saved = readSession(storageKey)
    setSession(saved)
    apiGet<AnswerUploadOverview>(base, controller.signal).then(value => {
      if (controller.signal.aborted) return
      setOverview(value)
      setBatchId(saved?.batch_id ?? value.batches.find(batch => paperInstanceId
        ? batch.paper_instance_id === paperInstanceId : !batch.paper_instance_id)?.id ?? (!paperInstanceId ? value.batches[0]?.id : undefined))
      if (saved?.batch_id && value.batches.some(b => b.id === saved.batch_id && b.status !== 'uploading')) {
        localStorage.removeItem(storageKey); setSession(null)
      }
    }).catch(value => { if (!controller.signal.aborted) setError((value as Error).message) })
    return () => controller.abort()
  }, [base, storageKey])

  useEffect(() => {
    setBatch(value => value?.id === batchId ? value : null); setPollError(null)
    if (!batchId || busy) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let failures = 0
    const poll = async () => {
      try {
        const value = await apiGet<AnswerUploadBatch>(`${base}/${batchId}`, controller.signal)
        if (controller.signal.aborted) return
        setBatch(value)
        const summary = await apiGet<AnswerUploadOverview>(base, controller.signal)
        if (controller.signal.aborted) return
        setOverview(summary); setPollError(null); failures = 0
        if (['queued', 'running', 'needs_attention'].includes(value.status) || value.auto_resume_pending) timer = setTimeout(poll, 2000)
      } catch {
        if (controller.signal.aborted) return
        if (++failures >= 3) setPollError('\u5339\u914d\u8fdb\u5ea6\u6682\u65f6\u65e0\u6cd5\u8bfb\u53d6\uff0c\u540e\u53f0\u4efb\u52a1\u4f1a\u7ee7\u7eed\u5904\u7406\uff0c\u9875\u9762\u5c06\u81ea\u52a8\u91cd\u65b0\u8fde\u63a5\u3002')
        timer = setTimeout(poll, failures >= 3 ? 30000 : 2000)
      }
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [base, batchId, refreshVersion, busy])

  const refresh = async () => {
    setRefreshVersion(value => value + 1)
    try { setOverview(await apiGet<AnswerUploadOverview>(base, abort.current.signal)) }
    catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
  }
  const remember = (value: UploadSession | null) => {
    if (value) localStorage.setItem(storageKey, JSON.stringify(value))
    else localStorage.removeItem(storageKey)
    setSession(value)
  }
  const upload = async () => {
    if (!overview || !files.length || busy) return
    setBusy(true); setError(null); setProgress(0)
    try {
      if (files.length > overview.max_images) throw new Error(`一次最多选择${overview.max_images}张照片`)
      if (files.some(file => file.size > overview.max_file_bytes)) throw new Error('部分照片超过单文件大小限制，请缩小图片后重试')
      if (files.reduce((sum, file) => sum + file.size, 0) > overview.max_batch_bytes) throw new Error('所选照片总大小超过512MB，请分批上传')
      let current = session
      const keys = files.map(fileKey)
      let uploadFiles = files
      if (current?.recovered_files) {
        if (files.length !== current.expected_count) throw new Error(`请重新选择本批全部 ${current.expected_count} 张原照片`)
        const remaining = [...files]
        const ordered: Array<File | undefined> = Array.from({ length: files.length })
        for (const saved of current.recovered_files) {
          const matches = remaining.filter(file => file.name === saved.filename)
          if (matches.length !== 1) throw new Error('无法唯一对应已上传照片，请选择本批全部原照片；同名文件无法恢复时可取消本批后重新上传')
          ordered[saved.file_index] = matches[0]
          remaining.splice(remaining.indexOf(matches[0]), 1)
        }
        uploadFiles = ordered.map(file => file ?? remaining.shift()!)
        current = { ...current, files: uploadFiles.map(fileKey), recovered_files: undefined }
        remember(current)
      }
      if (current) {
        const pool = new Map<string, File[]>()
        for (const file of files) pool.set(fileKey(file), [...(pool.get(fileKey(file)) ?? []), file])
        const ordered = current.files.map(key => pool.get(key)?.shift())
        if (files.length !== current.files.length || ordered.some(file => !file)) {
          throw new Error('有未完成的上传，请重新选择原批次的全部照片，或先取消未完成上传')
        }
        uploadFiles = ordered as File[]
      }
      if (!current) {
        current = { operation_id: crypto.randomUUID(), files: keys, external_images_reviewed: externalReviewed }
        remember(current)
      }
      const created = await apiPost<AnswerUploadBatch>(base, {
        operation_id: current.operation_id, expected_count: current.files.length,
        external_images_reviewed: current.external_images_reviewed,
      }, abort.current.signal)
      if (abort.current.signal.aborted) return
      current = { ...current, batch_id: created.id }; remember(current)
      setBatchId(created.id); setBatch(created)
      // One selection, bounded individual requests. Replays retain file indexes
      // and operation IDs, including when the previous HTTP result was lost.
      if (created.status === 'uploading') {
        for (let index = 0; index < uploadFiles.length; index++) {
          const form = new FormData()
          form.append('file', uploadFiles[index]); form.append('file_index', String(index))
          await apiPostForm(`${base}/${created.id}/images`, form, abort.current.signal)
          if (abort.current.signal.aborted) return
          setProgress(index + 1)
        }
      }
      const started = await apiPost<AnswerUploadBatch>(`${base}/${created.id}/start-and-grade`, {
        external_processing_authorized: true, paper_instance_id: paperInstanceId ?? null,
      }, abort.current.signal)
      if (abort.current.signal.aborted) return
      setBatch(started); remember(null); setFiles([]); setExternalReviewed(false)
      notifyGradingProgress(assignmentId!)
      setRefreshVersion(value => value + 1)
      if (input.current) input.current.value = ''
      setOverview(await apiGet<AnswerUploadOverview>(base, abort.current.signal))
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }
  const cancel = async (id?: string) => {
    setBusy(true); setError(null)
    try {
      // If create's response was lost, replay its operation ID before cancelling.
      let targetId = id ?? session?.batch_id
      if (!targetId && session) {
        const restored = await apiPost<AnswerUploadBatch>(base, {
          operation_id: session.operation_id, expected_count: session.expected_count ?? session.files.length,
          external_images_reviewed: session.external_images_reviewed,
        }, abort.current.signal)
        targetId = restored.id
      }
      if (targetId) setBatch(await apiPost<AnswerUploadBatch>(`${base}/${targetId}/cancel`, {}, abort.current.signal))
      if (!id || session?.batch_id === id) { remember(null); setFiles([]); if (input.current) input.current.value = '' }
      await refresh()
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }
  const act = async (image: AnswerUploadImage, action: 'retry' | 'ignore' | 'use') => {
    const targetBatch = image.batch_id ?? batchId
    if (!targetBatch) return
    setBusy(true); setError(null)
    try {
      const updated = await apiPost<AnswerUploadBatch>(`${base}/${targetBatch}/images/${image.id}/${action}`,
        { expected_revision_no: image.revision_no }, abort.current.signal)
      if (targetBatch === batchId) setBatch(updated)
      setRefreshVersion(value => value + 1)
      notifyGradingProgress(assignmentId!)
      setOverview(await apiGet<AnswerUploadOverview>(base, abort.current.signal))
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }

  const continueGrading = async () => {
    if (!batchId || busy) return
    setBusy(true); setError(null)
    try {
      // Legacy matching-only batches can use the same durable, idempotent
      // handoff without reuploading or changing their operation identifier.
      setBatch(await apiPost<AnswerUploadBatch>(`${base}/${batchId}/start-and-grade`, {
        external_processing_authorized: true, paper_instance_id: paperInstanceId ?? null,
      }, abort.current.signal))
      notifyGradingProgress(assignmentId!)
      setRefreshVersion(value => value + 1)
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }

  const realProvider = overview?.configuration.provider === 'bailian'
  const targetStudent = overview?.students.find(student => student.paper_instance_id === paperInstanceId)
  const students = paperInstanceId ? overview?.students.filter(student => student.paper_instance_id === paperInstanceId) : overview?.students
  return <Space direction="vertical" size="large" className="page-stack">
    <Link to={`/grading/assignments/${assignmentId}`}>返回本批学生列表</Link>
    <div><Typography.Title level={2}>{overview?.title ?? '作业'} · 上传并批改</Typography.Title>
      <Typography.Paragraph>{paperInstanceId
        ? `本次仅处理 ${targetStudent?.student_code ?? ''} ${targetStudent?.student_name ?? '所选学生'} 的作业，请选择该学生全部答题页。`
        : '一次选择本次作业全部学生的答题卡照片，照片可以乱序选择。'}
        上传完成后自动匹配学生和页码，再提取答案并批改，无需再次点击批改。</Typography.Paragraph></div>
    {error && <Alert type="error" showIcon message={error} />}
    {overview?.configuration.error_code && <Alert type="error" message="视觉识别配置暂不可用，请联系项目维护人员" />}
    {overview?.configuration.synthetic && <Alert type="info" showIcon message="当前为模拟模式" description="可验证上传流程；模拟结果不会自动归入真实学生试卷。" />}
    <Card title={paperInstanceId ? '上传学生答题卡照片' : '上传整批答题卡照片'}>
      <Space direction="vertical" className="full-width">
        <input ref={input} type="file" multiple accept="image/jpeg,image/png,image/webp" aria-label={paperInstanceId ? '选择学生答题卡照片' : '选择全班答题卡照片'}
          style={{ maxWidth: '100%' }} disabled={busy || (processing && !session) || !overview} onChange={event => {
            setFiles(Array.from(event.target.files ?? [])); setError(null)
            if (!session) setExternalReviewed(false)
          }} />
        <Typography.Text type="secondary">支持 JPEG、PNG、WebP；最多 {overview?.max_images ?? 1000} 张，每张 {Math.floor((overview?.max_file_bytes ?? 8388608) / 1048576)}MB。每张照片应包含一页完整答题区及纸面编号。</Typography.Text>
        {files.length > 0 && <Typography.Text>已选择 {files.length} 张照片</Typography.Text>}
        {realProvider && <Checkbox checked={externalReviewed} disabled={busy || !!session} onChange={event => setExternalReviewed(event.target.checked)}>
          已核对照片并遮挡姓名、学号等个人信息，保留试卷短码及页码；照片将发送至百炼识别
        </Checkbox>}
        {overview?.unfinished_uploads?.filter(upload => upload.id !== session?.batch_id).map(upload => <Alert key={upload.id} type="warning" showIcon
          message={`有未完成上传：已上传 ${upload.uploaded_count} / ${upload.expected_count} 张`}
          description={<Space direction="vertical"><Typography.Text>可选择本批全部原照片继续，或取消此批上传以解除对后续处理的等待。</Typography.Text>
          <Space wrap><Button disabled={busy} onClick={() => {
            remember({ operation_id: upload.operation_id, batch_id: upload.id, files: [], expected_count: upload.expected_count,
              recovered_files: upload.uploaded_files, external_images_reviewed: upload.external_images_reviewed })
            setBatchId(upload.id); setFiles([]); setExternalReviewed(upload.external_images_reviewed)
            if (input.current) input.current.value = ''
          }}>继续此批上传</Button><Button disabled={busy} onClick={() => cancel(upload.id)}>取消此批上传</Button></Space></Space>} />)}
        {session && <Alert type="info" message={`有一批 ${session.expected_count ?? session.files.length} 张照片的上传尚未完成，可重新选择原照片继续。`}
          action={<Button disabled={busy} onClick={() => cancel()}>取消未完成上传</Button>} />}
        {busy && files.length > 0 && <Progress percent={Math.round(progress / files.length * 100)} format={() => `已上传 ${progress} / ${files.length}`} />}
        <Space wrap>
          <Button type="primary" loading={busy} disabled={(processing && !session) || !files.length || !overview || !!overview.configuration.error_code
            || !realProvider || (paperInstanceId != null && !targetStudent)
            || (realProvider && !externalReviewed && !session?.external_images_reviewed)} onClick={upload}>
            {session ? '继续上传并批改' : '上传并批改'}
          </Button>
        </Space>
      </Space>
    </Card>
    {pollError && <Alert type="warning" showIcon message={pollError} />}
    {assignmentId && <AssignmentBatchGradingPanel key={`${assignmentId}:${paperInstanceId ?? 'all'}`} assignmentId={assignmentId}
      batch={batch} students={students ?? []} studentScoped={!!paperInstanceId} busy={busy} onPhotoAction={act}
      onContinueGrading={continueGrading}
      refreshKey={refreshVersion} onSettled={() => { void refresh() }} onRunningChange={setProcessing} />}
  </Space>
}
