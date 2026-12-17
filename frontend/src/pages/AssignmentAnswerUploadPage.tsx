import { Alert, Button, Card, Checkbox, Image, Progress, Select, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { apiGet, apiPost, apiPostForm, apiUrl } from '../api/client'
import type { AnswerUploadBatch, AnswerUploadImage, AnswerUploadOverview, AnswerUploadStudent } from '../types/answerUploads'
import { AssignmentBatchGradingPanel } from '../components/AssignmentBatchGradingPanel'
import { privateStorageKey } from '../utils/privateStorage'

interface UploadSession {
  operation_id: string
  batch_id?: string
  files: string[]
  external_images_reviewed: boolean
}

const labels: Record<string, string> = {
  uploading: '待上传完成', uploaded: '已上传', queued: '等待识别', running: '正在匹配', identified: '已读取编号',
  matched: '已归入试卷', completed: '匹配完成', needs_attention: '需要处理', failed: '识别失败',
  duplicate: '相同照片已合并', ignored: '已忽略', cancelled: '已取消',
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
  const [progress, setProgress] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)
  const [onlyExceptions, setOnlyExceptions] = useState(false)
  const abort = useRef(new AbortController())
  const input = useRef<HTMLInputElement>(null)
  const [refreshVersion, setRefreshVersion] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    abort.current = controller
    setOverview(null); setBatchId(undefined); setBatch(null); setFiles([]); setError(null)
    const saved = readSession(storageKey)
    setSession(saved)
    apiGet<AnswerUploadOverview>(base, controller.signal).then(value => {
      if (controller.signal.aborted) return
      setOverview(value)
      setBatchId(saved?.batch_id ?? value.batches.find(batch => !paperInstanceId || batch.paper_instance_id === paperInstanceId)?.id)
      if (saved?.batch_id && value.batches.some(b => b.id === saved.batch_id && b.status !== 'uploading')) {
        localStorage.removeItem(storageKey); setSession(null)
      }
    }).catch(value => { if (!controller.signal.aborted) setError((value as Error).message) })
    return () => controller.abort()
  }, [base, storageKey])

  const running = batch?.status === 'queued' || batch?.status === 'running'
  useEffect(() => {
    setBatch(null); setPollError(null)
    if (!batchId) return
    const controller = new AbortController()
    apiGet<AnswerUploadBatch>(`${base}/${batchId}`, controller.signal)
      .then(value => { if (!controller.signal.aborted) setBatch(value) })
      .catch(value => { if (!controller.signal.aborted) setPollError((value as Error).message) })
    return () => controller.abort()
  }, [base, batchId, refreshVersion])

  useEffect(() => {
    if (!batchId || !running) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let failures = 0
    const poll = async () => {
      try {
        const value = await apiGet<AnswerUploadBatch>(`${base}/${batchId}`, controller.signal)
        if (controller.signal.aborted) return
        setBatch(value); setPollError(null); failures = 0
        const summary = await apiGet<AnswerUploadOverview>(base, controller.signal)
        if (controller.signal.aborted) return
        setOverview(summary)
        if (value.status === 'queued' || value.status === 'running') timer = setTimeout(poll, 2000)
      } catch (value) {
        if (controller.signal.aborted) return
        if (++failures >= 3) setPollError('进度暂时无法读取，请点击刷新；后台任务会继续处理。')
        else timer = setTimeout(poll, 2000)
      }
    }
    timer = setTimeout(poll, 1500)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [base, batchId, running, refreshVersion])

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
      let targetId = id
      if (!targetId && session) {
        const restored = await apiPost<AnswerUploadBatch>(base, {
          operation_id: session.operation_id, expected_count: session.files.length,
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
    if (!batchId) return
    setBusy(true); setError(null)
    try {
      setBatch(await apiPost<AnswerUploadBatch>(`${base}/${batchId}/images/${image.id}/${action}`,
        { expected_revision_no: image.revision_no }, abort.current.signal))
      setOverview(await apiGet<AnswerUploadOverview>(base, abort.current.signal))
    } catch (value) { if (!abort.current.signal.aborted) setError((value as Error).message) }
    finally { if (!abort.current.signal.aborted) setBusy(false) }
  }

  const photoColumns: ColumnsType<AnswerUploadImage> = [
    { title: '照片', width: 150, render: (_, row) => <Space direction="vertical">
      {row.image_url && <Image src={apiUrl(row.image_url)} width={90} height={110} style={{ objectFit: 'contain' }} alt={row.filename} />}
      <Typography.Text style={{ maxWidth: 130 }} ellipsis={{ tooltip: true }}>{row.filename}</Typography.Text>
    </Space> },
    { title: '状态', width: 150, render: (_, row) => <Tag color={row.status === 'matched' ? 'green' : row.can_retry || row.can_use ? 'orange' : undefined}>{labels[row.status] ?? row.status}</Tag> },
    { title: '归属学生 / 短码 / 答题页', width: 220, render: (_, row) => <Space direction="vertical">
      {row.student_code && <Typography.Text>{row.student_code} · {row.student_name}</Typography.Text>}
      <Typography.Text>{row.observed_identity?.instance_code ?? '—'}</Typography.Text>
      <Typography.Text>{row.observed_identity?.page_no ? `答题页 ${row.observed_identity.page_no} / ${row.observed_identity.total_pages ?? '?'}` : '页码未确定'}</Typography.Text>
    </Space> },
    { title: '处理', render: (_, row) => <Space direction="vertical">
      {row.error_message && <Typography.Text type="warning">{row.error_message}</Typography.Text>}
      <Space wrap>
        {row.can_retry && <Button size="small" disabled={busy} onClick={() => act(row, 'retry')}>重试识别</Button>}
        {row.can_use && <Button size="small" disabled={busy} title="使用本张照片作为本页答题卡，原照片保留在历史中"
          onClick={() => act(row, 'use')}>使用这张照片</Button>}
        {row.can_ignore && <Button size="small" disabled={busy} onClick={() => act(row, 'ignore')}>忽略照片</Button>}
      </Space>
    </Space> },
  ]
  const studentColumns: ColumnsType<AnswerUploadStudent> = [
    { title: '学生', width: 170, render: (_, row) => `${row.student_code} · ${row.student_name}` },
    { title: '试卷短码', width: 180, dataIndex: 'instance_code' },
    { title: '答题卡', render: (_, row) => row.artifacts.length ? <Space direction="vertical">
      {row.artifacts.filter(a => a.uploaded_count > 0 || row.artifacts.every(v => v.uploaded_count === 0)).map(a => <Space key={a.artifact_id} wrap>
        {row.artifacts.length > 1 && <Typography.Text type="secondary">打印编号 {a.artifact_code}</Typography.Text>}
        <Tag color={a.missing_page_nos.length ? 'orange' : 'green'}>{a.uploaded_count} / {a.total_pages} 页</Tag>
        {a.missing_page_nos.length > 0 && <Typography.Text type="secondary">缺答题页 {a.missing_page_nos.join('、')}</Typography.Text>}
        <Link to={a.recognition_url}>查看答题卡</Link>
      </Space>)}
    </Space> : '尚未生成打印答题卡' },
  ]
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
          style={{ maxWidth: '100%' }} disabled={busy || !overview} onChange={event => {
            setFiles(Array.from(event.target.files ?? [])); setError(null)
            if (!session) setExternalReviewed(false)
          }} />
        <Typography.Text type="secondary">支持 JPEG、PNG、WebP；最多 {overview?.max_images ?? 1000} 张，每张 {Math.floor((overview?.max_file_bytes ?? 8388608) / 1048576)}MB。每张照片应包含一页完整答题区及纸面编号。</Typography.Text>
        {files.length > 0 && <Typography.Text>已选择 {files.length} 张照片</Typography.Text>}
        {realProvider && <Checkbox checked={externalReviewed} disabled={busy || !!session} onChange={event => setExternalReviewed(event.target.checked)}>
          已核对照片并遮挡姓名、学号等个人信息，保留试卷短码及页码；照片将发送至百炼识别
        </Checkbox>}
        {session && <Alert type="info" message={`有一批 ${session.files.length} 张照片的上传尚未完成，可重新选择原照片继续。`} />}
        {busy && files.length > 0 && <Progress percent={Math.round(progress / files.length * 100)} format={() => `已上传 ${progress} / ${files.length}`} />}
        <Space wrap>
          <Button type="primary" loading={busy} disabled={!files.length || !overview || !!overview.configuration.error_code
            || !realProvider || (paperInstanceId != null && !targetStudent)
            || (realProvider && !externalReviewed && !session?.external_images_reviewed)} onClick={upload}>
            {session ? '继续上传并批改' : '上传并批改'}
          </Button>
          {session && <Button disabled={busy} onClick={() => cancel()}>取消未完成上传</Button>}
          <Button disabled={busy} onClick={refresh}>刷新进度</Button>
        </Space>
      </Space>
    </Card>
    <Card title="匹配结果" extra={<Select aria-label="选择上传批次" value={batchId} style={{ width: 250, maxWidth: '50vw' }} disabled={busy}
      options={overview?.batches.filter(b => !paperInstanceId || b.paper_instance_id === paperInstanceId).map(b => ({ value: b.id, label: `${new Date(b.created_at).toLocaleString()} · ${labels[b.status] ?? b.status}` }))}
      onChange={setBatchId} />}>
      <Space direction="vertical" className="full-width" size="middle">
        {pollError && <Alert type="warning" message={pollError} />}
        {batch ? <>
          <Space wrap><Tag>{labels[batch.status] ?? batch.status}</Tag><Typography.Text>本批共 {batch.expected_count} 张，已归入 {batch.matched_count} 张，相同照片 {batch.duplicate_count} 张，待处理 {batch.attention_count} 张</Typography.Text>
            {running && <Typography.Text type="secondary">正在后台匹配，进度会自动更新</Typography.Text>}
            {['uploading', 'queued', 'running'].includes(batch.status) && <Button size="small" disabled={busy} onClick={() => cancel(batch.id)}>取消本批</Button>}
          </Space>
          {batch.status !== 'uploading' && <Progress percent={batch.uploaded_count ? Math.round((batch.uploaded_count - batch.pending_count) / batch.uploaded_count * 100) : 0}
            status={running ? 'active' : batch.attention_count ? 'normal' : 'success'} format={percent => `匹配处理 ${percent}%`} />}
          <Checkbox checked={onlyExceptions} onChange={event => setOnlyExceptions(event.target.checked)}>只看需要处理的照片</Checkbox>
          <Table rowKey="id" columns={photoColumns} dataSource={batch.images.filter(i => !onlyExceptions || ['failed', 'needs_attention'].includes(i.status))}
            pagination={{ defaultPageSize: 10, showSizeChanger: true }} scroll={{ x: 750 }} />
        </> : <Typography.Text type="secondary">尚无上传批次</Typography.Text>}
      </Space>
    </Card>
    {assignmentId && <AssignmentBatchGradingPanel key={`${assignmentId}:${paperInstanceId ?? 'all'}`} assignmentId={assignmentId}
      uploadDriven studentScoped={!!paperInstanceId} initialRunId={batch?.grading_run_id ?? undefined}
      refreshKey={`${overview?.collected_student_count}:${batch?.status}:${refreshVersion}`} />}
    <Card title={`${paperInstanceId ? '学生' : '全班'}答题卡收齐情况 · ${students?.filter(student => student.collected).length ?? 0} / ${students?.length ?? 0} 人`}>
      <Table rowKey="paper_instance_id" columns={studentColumns} dataSource={students ?? []}
        pagination={{ defaultPageSize: 20, showSizeChanger: true }} scroll={{ x: 650 }} />
    </Card>
  </Space>
}
