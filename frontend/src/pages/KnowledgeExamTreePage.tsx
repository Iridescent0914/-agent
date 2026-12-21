import { DeleteOutlined, DownOutlined, EditOutlined, PlusOutlined, SearchOutlined, UpOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Checkbox, Input, InputNumber, Modal, Progress, Select, Space, Statistic, Table, Tag, Tree, Typography, message } from 'antd'
import type { DataNode } from 'antd/es/tree'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ApiError, apiDelete, apiGet, apiPost, apiPut } from '../api/client'
import { KnowledgeExamTreeHelp } from '../components/KnowledgeExamTreeHelp'
import { QuestionOptions } from '../components/QuestionOptions'
import { RichQuestionText } from '../components/RichQuestionText'
import type { AssetInfo } from '../types'

interface ExamPoint {
  id: string
  knowledge_point_key: string
  name: string
  is_default: boolean
  sort_order: number
  question_count: number
}
interface KnowledgePointNode { key: string; name: string; exam_points: ExamPoint[] }
interface SectionNode { name: string; knowledge_points: KnowledgePointNode[] }
interface ChapterNode { name: string; sections: SectionNode[] }
interface GradeNode { name: string; chapters: ChapterNode[] }
interface ExamTree { grades: GradeNode[] }
interface RelabelJob {
  id: string
  status: 'queued' | 'processing' | 'completed' | 'failed' | 'paused'
  can_resume: boolean
  model: string
  total_count: number
  processed_count: number
  confirmed_count: number
  updated_count: number
  unchanged_count: number
  uncertain_count: number
  skipped_count: number
  stale_count: number
  over_limit_count: number
  unreadable_image_count: number
  model_uncertain_count: number
  calls: number
  unpriced_calls: number
  budget_cny: number
  estimated_cny: number
  error_message: string | null
  requested_by: string
  pending_review_count?: number
  created_at: string
}
interface RelabelState { configured: boolean; default_budget_cny: number; max_budget_cny: number; job: RelabelJob | null }
interface RelabelJobPage { items: RelabelJob[]; total: number; page: number; page_size: number }
interface RelabelLabels {
  grade: string | null
  chapter: string | null
  section: string | null
  knowledge_point: string | null
  exam_point: string | null
  core_literacy: string | null
}
interface RelabelResult {
  question_id: string
  original_qid: string
  question_text: string
  options: unknown
  assets: AssetInfo[]
  grading_readiness: string | null
  current_labels: RelabelLabels | null
  current_exam_point_id: string | null
  suggested_exam_point_id: string | null
  suggested_labels: RelabelLabels | null
  comparison: 'same' | 'different' | 'unavailable'
  status: 'pending' | 'suggested' | 'needs_manual' | 'stale' | 'confirmed'
  uncertainty: string | null
  review_revision: number | null
  draft: { selection: PointSelection; decision: BulkReviewDecision | 'deferred' | null; review_revision: number } | null
}
interface RelabelResultPage { items: RelabelResult[]; total: number; page: number; page_size: number }
interface PointSelection {
  gradeIndex?: number
  chapterIndex?: number
  sectionIndex?: number
  knowledgeKey?: string
  examPointId?: string
}
type BulkReviewDecision = 'ai' | 'current' | 'manual'
type BulkDraftDecision = BulkReviewDecision | 'deferred'
interface BulkReviewDraft {
  items: RelabelResult[]
  total: number
  choices: Record<string, PointSelection>
  decisions: Record<string, BulkDraftDecision | undefined>
}

function selectionForPoint(tree: ExamTree | null, pointId: string | null | undefined): PointSelection {
  if (!tree || !pointId) return {}
  for (const [gradeIndex, grade] of tree.grades.entries()) {
    for (const [chapterIndex, chapter] of grade.chapters.entries()) {
      for (const [sectionIndex, section] of chapter.sections.entries()) {
        for (const knowledge of section.knowledge_points) {
          if (knowledge.exam_points.some(point => point.id === pointId)) {
            return { gradeIndex, chapterIndex, sectionIndex, knowledgeKey: knowledge.key, examPointId: pointId }
          }
        }
      }
    }
  }
  return {}
}

function ExamPointCascadeSelect({ tree, value, onChange, disabled = false, label }: {
  tree: ExamTree | null
  value: PointSelection
  onChange: (selection: PointSelection) => void
  disabled?: boolean
  label: string
}) {
  const grade = value.gradeIndex === undefined ? undefined : tree?.grades[value.gradeIndex]
  const chapter = value.chapterIndex === undefined ? undefined : grade?.chapters[value.chapterIndex]
  const section = value.sectionIndex === undefined ? undefined : chapter?.sections[value.sectionIndex]
  const knowledge = section?.knowledge_points.find(point => point.key === value.knowledgeKey)
  const selectStyle = { width: '100%' }
  return <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))', gap: 8, width: '100%' }}>
    <div><Typography.Text>年级</Typography.Text>
      <Select showSearch allowClear aria-label={`${label} 年级`} value={value.gradeIndex}
        disabled={disabled || !tree} options={(tree?.grades || []).map((item, index) => ({ value: index, label: item.name }))}
        optionFilterProp="label" placeholder="选择年级" style={selectStyle}
        onChange={gradeIndex => onChange(gradeIndex === undefined ? {} : { gradeIndex })} /></div>
    <div><Typography.Text>章</Typography.Text>
      <Select showSearch allowClear aria-label={`${label} 章`} value={value.chapterIndex}
        disabled={disabled || !grade} options={(grade?.chapters || []).map((item, index) => ({ value: index, label: item.name }))}
        optionFilterProp="label" placeholder="选择章" style={selectStyle}
        onChange={chapterIndex => onChange(chapterIndex === undefined ? { gradeIndex: value.gradeIndex }
          : { gradeIndex: value.gradeIndex, chapterIndex })} /></div>
    <div><Typography.Text>节</Typography.Text>
      <Select showSearch allowClear aria-label={`${label} 节`} value={value.sectionIndex}
        disabled={disabled || !chapter} options={(chapter?.sections || []).map((item, index) => ({ value: index, label: item.name }))}
        optionFilterProp="label" placeholder="选择节" style={selectStyle}
        onChange={sectionIndex => onChange(sectionIndex === undefined
          ? { gradeIndex: value.gradeIndex, chapterIndex: value.chapterIndex }
          : { gradeIndex: value.gradeIndex, chapterIndex: value.chapterIndex, sectionIndex })} /></div>
    <div><Typography.Text>知识点</Typography.Text>
      <Select showSearch allowClear aria-label={`${label} 知识点`} value={value.knowledgeKey}
        disabled={disabled || !section} options={(section?.knowledge_points || []).map(item => ({ value: item.key, label: item.name }))}
        optionFilterProp="label" placeholder="选择知识点" style={selectStyle}
        onChange={knowledgeKey => onChange(knowledgeKey === undefined
          ? { gradeIndex: value.gradeIndex, chapterIndex: value.chapterIndex, sectionIndex: value.sectionIndex }
          : { gradeIndex: value.gradeIndex, chapterIndex: value.chapterIndex, sectionIndex: value.sectionIndex, knowledgeKey })} /></div>
    <div><Typography.Text>考点</Typography.Text>
      <Select showSearch allowClear aria-label={`${label} 考点`} value={value.examPointId}
        disabled={disabled || !knowledge} options={(knowledge?.exam_points || []).map(item => ({ value: item.id, label: item.name }))}
        optionFilterProp="label" placeholder="选择考点" style={selectStyle}
        onChange={examPointId => onChange({ ...value, examPointId })} /></div>
  </div>
}

const relabelFields: { key: keyof RelabelLabels; name: string }[] = [
  { key: 'grade', name: '年级' },
  { key: 'chapter', name: '章' },
  { key: 'section', name: '节' },
  { key: 'knowledge_point', name: '知识点' },
  { key: 'exam_point', name: '考点' },
  { key: 'core_literacy', name: '核心素养' },
]

function RelabelLabelDetails({ labels, emptyText, compact = false }: {
  labels: RelabelLabels | null; emptyText: string; compact?: boolean
}) {
  if (!labels) return <Typography.Text type="secondary">{emptyText}</Typography.Text>
  return <div style={{ display: 'grid', gridTemplateColumns: compact ? '1fr' : 'repeat(auto-fit, minmax(180px, 1fr))', gap: compact ? 2 : 8 }}>
    {relabelFields.map(field => <div key={field.key} style={{ overflowWrap: 'anywhere' }}>
      <Typography.Text type="secondary">{field.name}：</Typography.Text>
      <Typography.Text>{labels[field.key] || '未标注'}</Typography.Text>
    </div>)}
  </div>
}

type Editor = { kind: 'add'; knowledgeKey: string; knowledgeName: string } |
  { kind: 'rename'; point: ExamPoint }

export function KnowledgeExamTreePage() {
  const [tree, setTree] = useState<ExamTree | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [expandedKeys, setExpandedKeys] = useState<React.Key[]>([])
  const [editor, setEditor] = useState<Editor | null>(null)
  const [name, setName] = useState('')
  const [saving, setSaving] = useState(false)
  const [messageApi, contextHolder] = message.useMessage()
  const [latestRelabel, setLatestRelabel] = useState<RelabelState | null>(null)
  const previousLatestJob = useRef<RelabelJob | null>(null)
  const followStartedJob = useRef(false)
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null)
  const selectedJobIdRef = useRef<string | null>(null)
  const [selectedJob, setSelectedJob] = useState<RelabelJob | null>(null)
  const [jobHistory, setJobHistory] = useState<RelabelJobPage | null>(null)
  const [jobHistoryOpen, setJobHistoryOpen] = useState(false)
  const [jobHistoryLoading, setJobHistoryLoading] = useState(false)
  const [jobHistoryPage, setJobHistoryPage] = useState(1)
  const [jobHistoryRefresh, setJobHistoryRefresh] = useState(0)
  const [startingRelabel, setStartingRelabel] = useState(false)
  const [resultsExpanded, setResultsExpanded] = useState(false)
  const [resultStatus, setResultStatus] = useState('all')
  const [resultReadiness, setResultReadiness] = useState('all')
  const [resultComparison, setResultComparison] = useState('all')
  const [resultPage, setResultPage] = useState(1)
  const [results, setResults] = useState<RelabelResultPage | null>(null)
  const [resultsLoading, setResultsLoading] = useState(false)
  const [reviewing, setReviewing] = useState<RelabelResult | null>(null)
  const [chosenSelection, setChosenSelection] = useState<PointSelection>({})
  const [confirming, setConfirming] = useState(false)
  const [resultRefresh, setResultRefresh] = useState(0)
  const [bulkReview, setBulkReview] = useState<BulkReviewDraft | null>(null)
  const [bulkPage, setBulkPage] = useState(1)
  const [bulkDraftFilter, setBulkDraftFilter] = useState<'all' | 'deferred'>('all')
  const [bulkLoading, setBulkLoading] = useState(false)
  const [bulkSaving, setBulkSaving] = useState(false)
  const [bulkConfirming, setBulkConfirming] = useState(false)
  useEffect(() => { selectedJobIdRef.current = selectedJobId }, [selectedJobId])

  const reload = useCallback(async () => {
    try {
      setTree(await apiGet<ExamTree>('/exam-points/tree'))
      setError(null)
    } catch (reason) {
      setError((reason as Error).message)
    }
  }, [])
  useEffect(() => { void reload() }, [reload])

  const loadRelabel = useCallback(async () => {
    try {
      const next = await apiGet<RelabelState>('/exam-points/relabel-jobs/latest')
      const previous = previousLatestJob.current
      if (previous && next.job && previous.id !== next.job.id && !followStartedJob.current) {
        if (selectedJobIdRef.current === null) {
          selectedJobIdRef.current = previous.id
          setSelectedJobId(previous.id)
          setSelectedJob(previous)
          messageApi.info(`${next.job.requested_by} 开启了新任务，原任务已变为只读`)
        }
      }
      if (!previous || previous.id !== next.job?.id) followStartedJob.current = false
      previousLatestJob.current = next.job
      setLatestRelabel(next)
    } catch (reason) {
      message.error((reason as Error).message)
    }
  }, [messageApi])
  useEffect(() => { void loadRelabel() }, [loadRelabel])
  useEffect(() => {
    const active = latestRelabel?.job && ['queued', 'processing'].includes(latestRelabel.job.status)
    const timer = window.setInterval(() => { void loadRelabel() }, active ? 3000 : 15000)
    return () => window.clearInterval(timer)
  }, [latestRelabel?.job?.id, latestRelabel?.job?.status, loadRelabel])
  useEffect(() => { setJobHistoryRefresh(value => value + 1) }, [latestRelabel?.job?.id])
  useEffect(() => {
    let active = true
    setJobHistoryLoading(true)
    apiGet<RelabelJobPage>(`/exam-points/relabel-jobs?page=${jobHistoryPage}&page_size=20`)
      .then(data => {
        if (!active) return
        setJobHistory(data)
        if (jobHistoryPage > Math.max(1, Math.ceil(data.total / 20))) {
          setJobHistoryPage(Math.max(1, Math.ceil(data.total / 20)))
        }
      })
      .catch((reason: Error) => { if (active) message.error(reason.message) })
      .finally(() => { if (active) setJobHistoryLoading(false) })
    return () => { active = false }
  }, [jobHistoryOpen, jobHistoryPage, jobHistoryRefresh])
  useEffect(() => {
    if (!selectedJobId || selectedJobId === latestRelabel?.job?.id) return
    let active = true
    apiGet<RelabelJob>(`/exam-points/relabel-jobs/${selectedJobId}`)
      .then(job => { if (active) setSelectedJob(job) })
      .catch((reason: Error) => {
        if (!active) return
        if (reason instanceof ApiError && reason.status === 404) {
          selectedJobIdRef.current = null
          setSelectedJobId(null)
          setSelectedJob(null)
          setJobHistoryRefresh(value => value + 1)
          messageApi.info('该历史任务已按保留规则清理，已返回最新任务')
        } else {
          messageApi.error(reason.message)
        }
      })
    return () => { active = false }
  }, [selectedJobId, latestRelabel, messageApi])
  const isLatestJob = !selectedJobId || selectedJobId === latestRelabel?.job?.id
  const relabel = latestRelabel && {
    ...latestRelabel,
    job: isLatestJob ? latestRelabel.job : selectedJob?.id === selectedJobId ? selectedJob : null,
  }
  useEffect(() => {
    if (latestRelabel?.job?.status === 'completed') void reload()
  }, [latestRelabel?.job?.id, latestRelabel?.job?.status, reload])

  const jobId = relabel?.job?.id
  const jobProgress = relabel?.job?.processed_count
  useEffect(() => { setBulkReview(null); setBulkPage(1); setBulkDraftFilter('all') }, [jobId])
  useEffect(() => {
    if (!jobId) { setResults(null); return }
    if (!resultsExpanded) return
    const controller = new AbortController()
    setResultsLoading(true)
    const query = new URLSearchParams({
      readiness: resultReadiness, comparison: resultComparison,
      status: resultStatus,
      page: String(resultPage), page_size: '20',
    })
    apiGet<RelabelResultPage>(`/exam-points/relabel-jobs/${jobId}/results?${query}`, controller.signal)
      .then(setResults)
      .catch((reason: Error) => { if (reason.name !== 'AbortError') messageApi.error(reason.message) })
      .finally(() => setResultsLoading(false))
    return () => controller.abort()
  }, [jobId, jobProgress, resultsExpanded, resultStatus,
    resultReadiness, resultComparison, resultPage, resultRefresh])

  const confirmResult = async () => {
    if (!isLatestJob || !relabel?.job || !reviewing || !chosenSelection.examPointId || reviewing.review_revision === null) return
    setConfirming(true)
    try {
      await apiPost(`/exam-points/relabel-jobs/${relabel.job.id}/results/${reviewing.question_id}/confirm`, {
        exam_point_id: chosenSelection.examPointId, expected_review_revision: reviewing.review_revision,
      })
      messageApi.success('标签已确认，题目原有入池状态保持不变')
      setReviewing(null)
      setResultRefresh(value => value + 1)
      await loadRelabel()
      await reload()
    } catch (reason) {
      messageApi.error((reason as Error).message)
      setResultRefresh(value => value + 1)
    } finally {
      setConfirming(false)
    }
  }

  const openBulkReview = async (pageNumber = 1, draftFilter: 'all' | 'deferred' = bulkDraftFilter) => {
    if (!jobId) return
    setBulkLoading(true)
    try {
      const query = new URLSearchParams({
        readiness: draftFilter === 'deferred' ? 'all' : resultReadiness,
        comparison: draftFilter === 'deferred' ? 'all' : resultComparison,
        status: draftFilter === 'deferred' ? 'all' : resultStatus,
        draft: draftFilter,
        reviewable: 'true', page: String(pageNumber), page_size: '100',
      })
      const page = await apiGet<RelabelResultPage>(`/exam-points/relabel-jobs/${jobId}/results?${query}`)
      if (draftFilter === 'deferred' && pageNumber > 1 && !page.items.length) {
        await openBulkReview(Math.max(1, Math.ceil(page.total / 100)), draftFilter)
        return
      }
      setBulkReview({
        items: page.items, total: page.total,
        choices: Object.fromEntries(page.items.map(row => [row.question_id,
          row.draft?.review_revision === row.review_revision
            ? row.draft.selection.examPointId
              ? selectionForPoint(tree, row.draft.selection.examPointId)
              : row.draft.selection
            : row.status === 'suggested' ? selectionForPoint(tree, row.suggested_exam_point_id) : {}])),
        decisions: Object.fromEntries(page.items.map(row => [row.question_id,
          row.draft?.review_revision === row.review_revision &&
          (!row.draft.selection.examPointId || selectionForPoint(tree, row.draft.selection.examPointId).examPointId)
            ? row.draft.decision ?? undefined
            : !row.draft && row.status === 'suggested' && selectionForPoint(tree, row.suggested_exam_point_id).examPointId
              ? 'ai' : undefined])),
      })
      setBulkPage(pageNumber)
      setBulkDraftFilter(draftFilter)
    } catch (reason) {
      messageApi.error((reason as Error).message)
    } finally {
      setBulkLoading(false)
    }
  }

  const setBulkChoice = async (row: RelabelResult, selection: PointSelection, decision?: BulkDraftDecision) => {
    if (!isLatestJob || !jobId || row.review_revision === null || bulkSaving) return
    const savedDecision = decision === 'deferred' ? decision : selection.examPointId ? decision : undefined
    setBulkSaving(true)
    try {
      await apiPut(`/exam-points/relabel-jobs/${jobId}/drafts/${row.question_id}`, {
        selection, decision: savedDecision ?? null, expected_review_revision: row.review_revision,
      })
      setBulkReview(current => current ? {
        ...current,
        choices: { ...current.choices, [row.question_id]: selection },
        decisions: { ...current.decisions, [row.question_id]: savedDecision },
      } : current)
      if (bulkDraftFilter === 'deferred' && savedDecision !== 'deferred') {
        await openBulkReview(bulkPage, 'deferred')
      }
    } catch (reason) {
      messageApi.error((reason as Error).message)
    } finally {
      setBulkSaving(false)
    }
  }

  const submitBulkReview = () => {
    if (!isLatestJob || !jobId || !bulkReview || bulkSaving) return
    const items = bulkReadyRows.map(row => ({
      question_id: row.question_id,
      exam_point_id: bulkReview.choices[row.question_id].examPointId,
      expected_review_revision: row.review_revision,
    }))
    if (!items.length) return
    const decisionCounts = {
      ai: bulkReadyRows.filter(row => bulkReview.decisions[row.question_id] === 'ai').length,
      current: bulkReadyRows.filter(row => bulkReview.decisions[row.question_id] === 'current').length,
      manual: bulkReadyRows.filter(row => bulkReview.decisions[row.question_id] === 'manual').length,
    }
    Modal.confirm({
      title: `确认应用 ${items.length} 道题的考点标签？`,
      content: `本页拟采用：AI 建议 ${decisionCounts.ai} 题，保留当前标签 ${decisionCounts.current} 题，手动指定 ${decisionCounts.manual} 题。未选定考点及暂缓审核的题不会提交。提交期间已变化或删除的题会跳过，其他题照常确认；考点目录变化等其他校验错误仍会整批回滚。题型、难度、必做标记和入池状态不变。`,
      okText: '整批确认并应用', cancelText: '返回核对',
      onOk: async () => {
        setBulkConfirming(true)
        try {
          const response = await apiPost<{ confirmed_count: number; skipped_count: number }>(
            `/exam-points/relabel-jobs/${jobId}/confirm-batch`, { items })
          if (response.skipped_count) messageApi.warning(
            `已确认 ${response.confirmed_count} 道；${response.skipped_count} 道已变化或删除，已跳过。可仅重新识别其中仍在题库的题目。`)
          else messageApi.success(`已批量确认 ${response.confirmed_count} 道题`)
          setBulkReview(null)
          setResultRefresh(value => value + 1)
          await loadRelabel()
          await reload()
        } catch (reason) {
          messageApi.error((reason as Error).message)
          setResultRefresh(value => value + 1)
        } finally {
          setBulkConfirming(false)
        }
      },
    })
  }

  const requestRelabel = (mode: 'new' | 'resume' | 'changed' = 'new') => {
    const job = latestRelabel?.job
    const maxBudget = latestRelabel?.max_budget_cny ?? 1000
    const continuing = mode !== 'new'
    const initialBudget = continuing && job
      ? (job.estimated_cny + 0.1 > job.budget_cny + 1e-9
        ? Math.min(maxBudget, Math.max(job.budget_cny + 1, Math.ceil((job.estimated_cny + 1) * 100) / 100))
        : job.budget_cny)
      : latestRelabel?.default_budget_cny ?? 20
    let selectedBudget: number | null = initialBudget
    let acknowledgedUnpricedCalls = false
    let acknowledgedReplacement = false
    const pendingReviewCount = mode === 'new' ? job?.pending_review_count ?? 0 : 0
    Modal.confirm({
      title: mode === 'changed' ? '只重新识别已变化的题目？'
        : mode === 'resume' ? '继续全题库标签任务？' : '对整个题库重新打标签？',
      content: <Space direction="vertical" style={{ width: '100%' }}>
        <Typography.Text>{mode === 'changed'
          ? '只对本任务中已变化、仍在题库且尚未确认的题目再次调用 AI；已删除或归档的题不会重跑，其他题的建议和教师确认保持不变。新建议仍须教师审核，不会自动改题。'
          : mode === 'resume'
            ? '任务从尚未完成的分组继续。请设置本任务新的累计估算费用预算；中断时的在途分组可能重复产生费用。'
            : '系统会使用此刻的知识点—考点树，为题库中全部未归档题目生成考点建议。AI 不会直接改题；请在结果列表逐题确认考点及派生标签。AI 无法确定考点时保留原标签，老师可以手动选择。题型、难度、是否必做和入池状态保持不变。'}</Typography.Text>
        <label>本任务累计估算费用预算（元）<br />
          <InputNumber aria-label="全题库标签任务估算费用预算" min={0.1} max={maxBudget} precision={2} step={1}
            defaultValue={initialBudget} onChange={value => { selectedBudget = value }} style={{ width: 180 }} />
        </label>
        <Typography.Text type="secondary">按模型返回的 token 用量和配置单价估算，仅供参考；实际费用以模型服务商账单为准。此预算不是实际扣费上限，中断重试等情况可能使实际费用高于预算。</Typography.Text>
        {continuing && job && <Typography.Text type="secondary">当前估算预算 ¥{job.budget_cny.toFixed(2)}，已记录估算费用 ¥{job.estimated_cny.toFixed(3)}。</Typography.Text>}
        {continuing && job && job.unpriced_calls > 0 && <Checkbox onChange={event => { acknowledgedUnpricedCalls = event.target.checked }}>
          我已了解有 {job.unpriced_calls} 次请求费用无法核算，实际费用可能更高，仍要继续
        </Checkbox>}
        {pendingReviewCount > 0 && job && <Alert type="warning" showIcon message={`上一个任务还有 ${pendingReviewCount} 道待审核题`}
          description={`该任务由 ${job.requested_by} 创建。新任务开始后，旧任务及各教师已保存的审核草稿在保留期内只能查看，无法继续确认。建议先在当前任务完成审核。`} />}
        {pendingReviewCount > 0 && <Checkbox onChange={event => { acknowledgedReplacement = event.target.checked }}>
          我已了解旧任务将变为只读，仍要替换并重新运行
        </Checkbox>}
      </Space>,
      okText: mode === 'changed' ? '只重新识别已变化题' : mode === 'resume' ? '继续任务' : '开始重新打标签',
      cancelText: '取消',
      onOk: async () => {
        if (selectedBudget === null || !Number.isFinite(selectedBudget) || selectedBudget < 0.1 || selectedBudget > maxBudget) {
          messageApi.error('请输入有效的估算费用预算')
          throw new Error('估算费用预算无效')
        }
        if (continuing && job && selectedBudget + 1e-9 < job.budget_cny) {
          messageApi.error('继续任务时只能保持或提高估算费用预算')
          throw new Error('估算费用预算不能降低')
        }
        if (continuing && job && selectedBudget + 1e-9 < job.estimated_cny + 0.1) {
          messageApi.error('估算费用预算不足，请提高金额后继续')
          throw new Error('估算费用预算不足')
        }
        if (continuing && job && job.unpriced_calls > 0 && !acknowledgedUnpricedCalls) {
          messageApi.error('请先确认无法核算的历史请求费用')
          throw new Error('尚未确认历史请求费用风险')
        }
        if (pendingReviewCount > 0 && !acknowledgedReplacement) {
          messageApi.error('请先确认是否替换仍有待审核结果的旧任务')
          throw new Error('尚未确认替换旧任务')
        }
        setStartingRelabel(true)
        followStartedJob.current = mode === 'new'
        try {
          if (mode === 'resume' && job) await apiPost(`/exam-points/relabel-jobs/${job.id}/resume`, {
            budget_cny: selectedBudget, acknowledge_unpriced_calls: acknowledgedUnpricedCalls,
          })
          else if (mode === 'changed' && job) {
            const response = await apiPost<{ rerun_count: number; removed_count: number }>(
              `/exam-points/relabel-jobs/${job.id}/rerun-changed`, {
                budget_cny: selectedBudget, acknowledge_unpriced_calls: acknowledgedUnpricedCalls,
              })
            messageApi.success(`已排队重新识别 ${response.rerun_count} 道已变化题目${response.removed_count ? `；${response.removed_count} 道已删除或归档，不会重跑` : ''}`)
          }
          else await apiPost('/exam-points/relabel-jobs', {
            budget_cny: selectedBudget,
            ...(pendingReviewCount > 0 && job ? { supersede_job_id: job.id } : {}),
          })
          setResults(null)
          setBulkReview(null)
          setResultPage(1)
          setSelectedJobId(null)
          setJobHistoryPage(1)
          setJobHistoryRefresh(value => value + 1)
          await loadRelabel()
          followStartedJob.current = false
        } catch (reason) {
          followStartedJob.current = false
          messageApi.error((reason as Error).message)
          throw reason
        } finally {
          setStartingRelabel(false)
        }
      },
    })
  }

  const openAdd = (knowledge: KnowledgePointNode) => {
    setName('')
    setEditor({ kind: 'add', knowledgeKey: knowledge.key, knowledgeName: knowledge.name })
  }
  const openRename = (point: ExamPoint) => {
    setName(point.name)
    setEditor({ kind: 'rename', point })
  }
  const save = async () => {
    if (!editor || !name.trim()) return
    setSaving(true)
    try {
      if (editor.kind === 'add') {
        await apiPost('/exam-points', { knowledge_point_key: editor.knowledgeKey, name: name.trim() })
      } else {
        await apiPut(`/exam-points/${editor.point.id}`, { name: name.trim() })
      }
      setEditor(null)
      messageApi.success('考点已保存')
      await reload()
    } catch (reason) {
      messageApi.error((reason as Error).message)
    } finally {
      setSaving(false)
    }
  }
  const remove = (point: ExamPoint) => {
    Modal.confirm({
      title: `删除考点「${point.name}」？`,
      content: '删除后，该知识点仍须至少保留一个考点。',
      okText: '删除', okType: 'danger', cancelText: '取消',
      onOk: async () => {
        try {
          await apiDelete(`/exam-points/${point.id}`)
          messageApi.success('考点已删除')
          await reload()
        } catch (reason) {
          messageApi.error((reason as Error).message)
        }
      },
    })
  }

  const { nodes, searchExpanded } = useMemo(() => {
    const nodes: DataNode[] = []
    const searchExpanded: React.Key[] = []
    const query = search.trim().toLocaleLowerCase()
    for (const [g, grade] of (tree?.grades || []).entries()) {
      const gradeKey = `g-${g}`
      const chapters: DataNode[] = []
      for (const [c, chapter] of grade.chapters.entries()) {
        const chapterKey = `${gradeKey}-c-${c}`
        const sections: DataNode[] = []
        for (const [s, section] of chapter.sections.entries()) {
          const sectionKey = `${chapterKey}-s-${s}`
          const points: DataNode[] = []
          for (const knowledge of section.knowledge_points) {
            const path = `${grade.name} ${chapter.name} ${section.name} ${knowledge.name}`.toLocaleLowerCase()
            if (query && !path.includes(query) && !knowledge.exam_points.some(p => p.name.toLocaleLowerCase().includes(query))) continue
            const knowledgeKey = `kp-${knowledge.key}`
            points.push({
              key: knowledgeKey,
              title: <Space wrap size="small"><Typography.Text>{knowledge.name}</Typography.Text>
                <Tag>{knowledge.exam_points.length} 个考点</Tag>
                <Button size="small" icon={<PlusOutlined />} onClick={event => { event.stopPropagation(); openAdd(knowledge) }}>新增考点</Button>
              </Space>,
              children: knowledge.exam_points.map(point => ({
                key: `ep-${point.id}`,
                title: <Space wrap size="small"><Typography.Text>{point.name}</Typography.Text>
                  {point.is_default && <Tag color="blue">默认</Tag>}
                  {point.question_count > 0 && <Tag color="orange">{point.question_count} 道题</Tag>}
                  {point.question_count > 0 && <Link to={`/questions?exam_point_id=${point.id}`} onClick={event => event.stopPropagation()}>查看题目</Link>}
                  <Button size="small" icon={<EditOutlined />} onClick={event => { event.stopPropagation(); openRename(point) }}>改名</Button>
                  <Button size="small" danger icon={<DeleteOutlined />} onClick={event => { event.stopPropagation(); remove(point) }}>删除</Button>
                </Space>,
                isLeaf: true,
              })),
            })
            if (query) searchExpanded.push(gradeKey, chapterKey, sectionKey, knowledgeKey)
          }
          if (points.length || !query) sections.push({ key: sectionKey, title: `${section.name}（${points.length} 个知识点）`, children: points })
        }
        if (sections.length) chapters.push({ key: chapterKey, title: chapter.name, children: sections })
      }
      if (chapters.length) nodes.push({ key: gradeKey, title: grade.name, children: chapters })
    }
    return { nodes, searchExpanded }
  }, [tree, search])

  const bulkReadyRows = bulkReview?.items.filter(row =>
    ['suggested', 'needs_manual'].includes(row.status) && row.review_revision !== null &&
    !!bulkReview.choices[row.question_id]?.examPointId &&
    ['ai', 'current', 'manual'].includes(bulkReview.decisions[row.question_id] || '')) || []
  const bulkReadyCount = bulkReadyRows.length
  const viewJob = (job: RelabelJob) => {
    const historical = job.id !== latestRelabel?.job?.id
    selectedJobIdRef.current = historical ? job.id : null
    setSelectedJobId(historical ? job.id : null)
    setSelectedJob(historical ? job : null)
    setResultPage(1)
    setResults(null)
    setReviewing(null)
    setBulkReview(null)
    setJobHistoryOpen(false)
  }

  return <Space direction="vertical" size="large" className="page-stack">
    {contextHolder}
    <div><Space align="center" wrap><Typography.Title level={2} style={{ marginBottom: 0 }}>知识点-考点树</Typography.Title><KnowledgeExamTreeHelp /></Space>
      <Typography.Paragraph type="secondary">按年级、章、节、知识点查看考点。改名会同步更新关联题目的考点名称；删除前需先调整关联题目。</Typography.Paragraph></div>
    <Card title="全题库 AI 重新打标签" extra={<Space>
      <Button type="primary" loading={startingRelabel} disabled={!relabel?.configured || latestRelabel?.job?.status === 'queued' || latestRelabel?.job?.status === 'processing'}
        onClick={() => requestRelabel()}>全部重新打标签</Button>
      {isLatestJob && relabel?.job?.can_resume &&
        <Button disabled={!relabel.configured} onClick={() => requestRelabel('resume')}>继续上次任务</Button>}
    </Space>}>
      <Space wrap style={{ marginBottom: 16 }}>
        <Typography.Text>当前查看：{relabel?.job
          ? `${new Date(relabel.job.created_at).toLocaleString('zh-CN')} · ${relabel.job.requested_by}${isLatestJob ? '（最新任务）' : '（历史任务）'}`
          : '暂无任务'}</Typography.Text>
        <Button onClick={() => { setJobHistoryPage(1); setJobHistoryOpen(true) }}>查看任务记录</Button>
        {!isLatestJob && latestRelabel?.job && <Button onClick={() => viewJob(latestRelabel.job!)}>返回最新任务</Button>}
      </Space>
      {!isLatestJob && <Alert type="info" showIcon style={{ marginBottom: 16 }}
        message="正在查看历史任务（只读）"
        description={`新任务由 ${latestRelabel?.job?.requested_by ?? '其他教师'} 开启，当前任务已变为只读。保留期内可查看旧结果和当前教师的审核草稿，不能再确认、续跑或重新识别。`} />}
      {!relabel?.configured && <Alert type="warning" showIcon message="标签模型尚未配置" description="请先配置批量导入使用的 Flash 模型。" />}
      {relabel?.job ? <Space direction="vertical" className="full-width">
        <Typography.Text>状态：{{ queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', paused: '已暂停' }[relabel.job.status]} · 模型：{relabel.job.model}</Typography.Text>
        <Progress percent={Math.round(relabel.job.processed_count / relabel.job.total_count * 100)}
          status={relabel.job.status === 'failed' ? 'exception' : relabel.job.status === 'completed' ? 'success' : 'active'} />
        <Typography.Text type="secondary">累计处理 {relabel.job.processed_count}/{relabel.job.total_count} 题次。同一道题重新识别会再次计数。</Typography.Text>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 12, width: '100%' }}>
          <Card size="small"><Statistic title="AI 已生成建议" value={relabel.job.updated_count + relabel.job.unchanged_count} suffix="题次" />
            <Typography.Text type="secondary">与原标签不同 {relabel.job.updated_count}；相同 {relabel.job.unchanged_count}。</Typography.Text></Card>
          <Card size="small"><Statistic title="处理时需人工核对" value={relabel.job.uncertain_count} suffix="题次" />
            <Space direction="vertical" size={0}>
              <Typography.Text type="secondary">单题图片数或内容长度超限 {relabel.job.over_limit_count}</Typography.Text>
              <Typography.Text type="secondary">题图无法读取 {relabel.job.unreadable_image_count}</Typography.Text>
              <Typography.Text type="secondary">AI 无法确定考点 {relabel.job.model_uncertain_count}</Typography.Text>
            </Space></Card>
          <Card size="small"><Statistic title="处理时已过期" value={relabel.job.stale_count} suffix="题次" />
            <Typography.Text type="secondary">题目在识别期间被修改或删除，旧结果不能确认。</Typography.Text></Card>
          <Card size="small"><Statistic title="老师已确认" value={relabel.job.confirmed_count} suffix="道题" />
            <Typography.Text type="secondary">确认后才会将选定的考点标签写入题库。</Typography.Text></Card>
        </div>
        <Typography.Text type="secondary">模型调用 {relabel.job.calls} 次；已记录估算费用 ¥{relabel.job.estimated_cny.toFixed(3)}，本任务估算预算 ¥{relabel.job.budget_cny.toFixed(2)}。实际费用以服务商账单为准。</Typography.Text>
        {relabel.job.unpriced_calls > 0 && <Alert type="warning" showIcon message={`${relabel.job.unpriced_calls} 次历史请求费用无法核算`} description="任务中断或模型未返回用量时可能发生；估算金额未包含这些请求，实际费用请以服务商账单为准。" />}
        {relabel.job.error_message && <Alert type="error" showIcon message={relabel.job.error_message} />}
      </Space> : <Typography.Text type="secondary">按当前目录为全部未归档题目生成考点建议。年级、章节、知识点和核心素养由考点派生，老师确认后才写入题库。</Typography.Text>}
    </Card>
    <Modal title="标签任务记录" open={jobHistoryOpen} onCancel={() => setJobHistoryOpen(false)} footer={null} width={780}>
      <Typography.Paragraph type="secondary">任务默认保留 7 天，最多保留最近 30 个；超过任一限制的较早任务会自动清理。最新任务和正在运行的任务暂不清理。清理会移除对应的 AI 结果和审核草稿，已确认写入题库的标签不受影响。</Typography.Paragraph>
      <Table<RelabelJob> rowKey="id" size="small" loading={jobHistoryLoading} dataSource={jobHistory?.items || []}
        scroll={{ x: 660 }} pagination={{ current: jobHistoryPage, pageSize: 20, total: jobHistory?.total || 0,
          showSizeChanger: false, onChange: setJobHistoryPage }}
        columns={[
          { title: '创建时间', dataIndex: 'created_at', render: (value: string) => new Date(value).toLocaleString('zh-CN') },
          { title: '创建教师', dataIndex: 'requested_by' },
          { title: '状态', dataIndex: 'status', render: (value: RelabelJob['status']) => ({
            queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', paused: '已暂停',
          })[value] },
          { title: '已确认', dataIndex: 'confirmed_count', render: (value: number) => `${value} 题` },
          { title: '操作', key: 'action', render: (_, job) => <Button size="small" onClick={() => viewJob(job)}>
            {job.id === latestRelabel?.job?.id ? '查看最新任务' : '查看历史任务'}
          </Button> },
        ]} />
    </Modal>
    {relabel?.job && <Card title="逐题标签结果" extra={<Space wrap>
      <Button type="primary" loading={bulkLoading} disabled={!tree || ['queued', 'processing'].includes(relabel.job.status)}
        onClick={() => void openBulkReview(bulkPage)}>批量审核工作台</Button>
      <Button loading={startingRelabel} disabled={!isLatestJob || !relabel.configured || relabel.job.status !== 'completed'}
        onClick={() => requestRelabel('changed')}>仅重新识别已变化题</Button>
      <Button type="primary" icon={resultsExpanded ? <UpOutlined /> : <DownOutlined />}
        onClick={() => setResultsExpanded(value => !value)}>{resultsExpanded ? '收起' : '展开'}</Button>
      {resultsExpanded && <>
      <Select aria-label="处理情况筛选" value={resultStatus} style={{ width: 170 }}
        onChange={value => { setResultStatus(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部处理情况' },
          { value: 'needs_manual', label: '待人工核对' }]} />
      <Select value={resultReadiness} style={{ width: 150 }} onChange={value => { setResultReadiness(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部题目状态' }, { value: 'machine_ready', label: '自动组卷池' },
          { value: 'raw_answer_only', label: '待入库验证' }]} />
      <Select value={resultComparison} style={{ width: 150 }} onChange={value => { setResultComparison(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部对比结果' }, { value: 'same', label: '相同' },
          { value: 'different', label: '不同' }]} />
      <Button disabled={!relabel.configured || ['queued', 'processing'].includes(relabel.job.status)}
        onClick={() => requestRelabel()}>全部重新打标签</Button>
      </>}
    </Space>}>
      {resultsExpanded && <>
      <Typography.Paragraph type="secondary">对比当前题库标签与本次 AI 建议的考点及派生标签；AI 未给出建议时显示“无法比较”，不进入相同或不同筛选。“待人工核对”包含没有 AI 建议的题，也包含因题图未读全而需要核对的候选建议。AI 不确定时保留原标签，老师可手动选择；题型、难度、是否必做和入池状态保持不变。</Typography.Paragraph>
      <Typography.Paragraph type="secondary">批量审核工作台按当前筛选条件分页载入待审题，每页最多 100 道。按钮只选择拟采用标签；也可在下拉框中手动指定考点。点击“整批确认”后才写入已选定的题；期间被修改或删除的题会自动跳过，其他题照常确认。仍在题库中的已变化题可单独重新识别。</Typography.Paragraph>
      <Table<RelabelResult> rowKey="question_id" loading={resultsLoading} dataSource={results?.items || []}
        pagination={{ current: resultPage, pageSize: 20, total: results?.total || 0,
          showSizeChanger: false, onChange: setResultPage }} scroll={{ x: 900 }}
        columns={[
          { title: '题目', key: 'question', width: 240, render: (_, row) => <Space direction="vertical" size={0}>
            <Link to={`/questions/${row.question_id}`}>{row.original_qid}</Link>
            <Typography.Text type="secondary" ellipsis={{ tooltip: row.question_text }} style={{ width: 210 }}>
              {row.question_text.replace(/\[ASSET:[^\]]+\]/g, '[题图]')}
            </Typography.Text></Space> },
          { title: '当前状态', key: 'readiness', width: 120, render: (_, row) => row.grading_readiness === 'machine_ready'
            ? <Tag color="green">自动组卷池</Tag> : <Tag color="orange">待入库验证</Tag> },
          { title: '当前标签', key: 'current', width: 250, render: (_, row) =>
            <RelabelLabelDetails labels={row.current_labels} emptyText="当前标签不可用" compact /> },
          { title: 'AI 建议', key: 'suggested', width: 300, render: (_, row) =>
            <RelabelLabelDetails labels={row.suggested_labels} emptyText="未生成建议标签" compact /> },
          { title: '标签对比', key: 'comparison', width: 100, render: (_, row) => row.comparison === 'same'
            ? <Tag color="green">相同</Tag> : row.comparison === 'different'
              ? <Tag color="orange">不同</Tag> : <Tag>无法比较</Tag> },
          { title: '处理情况', key: 'status', width: 170, render: (_, row) => row.status === 'confirmed'
            ? <Tag color="green">老师已确认</Tag> : row.status === 'pending'
              ? <Tag>等待 AI</Tag> : row.status === 'stale'
                ? <Tag color="orange">题目已变化或删除</Tag> : row.status === 'needs_manual'
                  ? <Tag color="red">需人工选择考点</Tag> : <Tag color="blue">待老师确认</Tag> },
          { title: '操作', key: 'action', width: 130, render: (_, row) => <Button size="small"
            disabled={!tree || (isLatestJob && ['queued', 'processing'].includes(relabel.job?.status || '')) || !['suggested', 'needs_manual'].includes(row.status)}
            onClick={() => {
              setReviewing(row)
              setChosenSelection(selectionForPoint(tree, row.suggested_exam_point_id))
            }}>
             {isLatestJob ? '查看并确认' : '查看标签'}
          </Button> },
        ]} />
      </>}
    </Card>}
    {error && <Alert type="error" showIcon message="目录加载失败" description={error} action={<Button onClick={() => void reload()}>重试</Button>} />}
    <Card title="教材目录" extra={<Input allowClear prefix={<SearchOutlined />} placeholder="搜索年级、章节、知识点或考点" value={search} onChange={event => setSearch(event.target.value)} style={{ width: 320 }} />}>
      {tree && (nodes.length ? <Tree showLine blockNode treeData={nodes}
        expandedKeys={search ? searchExpanded : expandedKeys}
        onExpand={keys => { if (!search) setExpandedKeys(keys) }} /> : <Typography.Text type="secondary">没有找到匹配的知识点或考点</Typography.Text>)}
    </Card>
    <Modal title="批量审核工作台" open={!!bulkReview} width={1100}
      onCancel={() => { if (!bulkConfirming && !bulkSaving) setBulkReview(null) }}
      footer={<Space wrap>
        <Button disabled={bulkConfirming || bulkSaving} onClick={() => setBulkReview(null)}>关闭</Button>
        <Button type="primary" loading={bulkConfirming} disabled={!isLatestJob || !bulkReadyCount || bulkSaving}
          onClick={submitBulkReview}>整批确认已选定的 {bulkReadyCount} 题</Button>
      </Space>}>
      {bulkReview && <Space direction="vertical" size="middle" style={{ width: '100%', maxHeight: '68vh', overflowY: 'auto' }}>
        {!isLatestJob && <Alert type="info" showIcon message="历史任务只读；可核对旧结果和审核草稿，不能再提交。" />}
        <Alert type="info" showIcon message={`当前筛选下待审 ${bulkReview.total} 题；第 ${bulkPage} 页载入 ${bulkReview.items.length} 题，可批量确认 ${bulkReadyCount} 题`}
          description="AI 建议会预填并计入本页批量确认；请核对后直接整批确认，或逐题改选、暂缓。调整会按教师保存，翻页、关闭或刷新后可继续；暂缓题可用下方筛选找回。" />
        {bulkSaving && <Typography.Text type="secondary">正在保存审核草稿…</Typography.Text>}
        <Select aria-label="审核草稿筛选" value={bulkDraftFilter} style={{ width: 170 }}
          disabled={bulkLoading || bulkSaving || bulkConfirming}
          onChange={value => void openBulkReview(1, value)}
          options={[{ value: 'all', label: '全部待审题' }, { value: 'deferred', label: '暂缓审核' }]} />
        <Space>
          <Button disabled={bulkPage <= 1 || bulkLoading || bulkSaving || bulkConfirming} loading={bulkLoading}
            onClick={() => void openBulkReview(bulkPage - 1)}>上一页</Button>
          <Button disabled={bulkPage * 100 >= bulkReview.total || bulkLoading || bulkSaving || bulkConfirming} loading={bulkLoading}
            onClick={() => void openBulkReview(bulkPage + 1)}>下一页</Button>
        </Space>
        {!bulkReview.items.length && <Typography.Text type="secondary">当前筛选下没有待审题目。</Typography.Text>}
        {bulkReview.items.map((row, index) => <Card key={row.question_id} size="small"
          title={<Space wrap>第 {index + 1} 题 · {row.original_qid}
            {row.grading_readiness === 'machine_ready' ? <Tag color="green">自动组卷池</Tag> : <Tag color="orange">待入库验证</Tag>}
            {row.comparison === 'same' ? <Tag color="green">相同</Tag> : row.comparison === 'different' ? <Tag color="orange">不同</Tag> : <Tag>无法比较</Tag>}
            {row.status === 'stale' ? <Tag color="red">题目已变化或删除</Tag> :
              bulkReview.decisions[row.question_id] === 'deferred' ? <Tag color="orange">暂缓审核</Tag> :
              bulkReview.decisions[row.question_id] && bulkReview.choices[row.question_id]?.examPointId
                ? <Tag color="blue">待确认</Tag> : <Tag>未选定</Tag>}</Space>}
          extra={<Link to={`/questions/${row.question_id}`} target="_blank">查看完整题目和题图</Link>}>
          <RichQuestionText text={row.question_text} assets={row.assets} />
          {row.options !== null && row.options !== undefined && <QuestionOptions options={row.options} assets={row.assets} />}
          <Typography.Text strong>当前标签</Typography.Text>
          <RelabelLabelDetails labels={row.current_labels} emptyText="当前标签不可用" />
          <Typography.Text strong>AI 建议</Typography.Text>
          <RelabelLabelDetails labels={row.suggested_labels} emptyText="未生成建议标签" />
          {row.uncertainty && <Alert type="warning" showIcon message={row.uncertainty} style={{ marginBottom: 12 }} />}
          <Typography.Text strong>拟采用标签</Typography.Text>
          <ExamPointCascadeSelect tree={tree} value={bulkReview.choices[row.question_id] || {}}
            disabled={!isLatestJob || row.status === 'stale' || bulkSaving || bulkConfirming} label={row.original_qid}
            onChange={selection => void setBulkChoice(row, selection, 'manual')} />
          <Space wrap style={{ marginTop: 8 }}>
            {row.suggested_exam_point_id && <Button size="small" disabled={!isLatestJob || row.status === 'stale' || bulkSaving || bulkConfirming}
              onClick={() => void setBulkChoice(row, selectionForPoint(tree, row.suggested_exam_point_id), 'ai')}>采用 AI 建议</Button>}
            {row.current_exam_point_id && <Button size="small" disabled={!isLatestJob || row.status === 'stale' || bulkSaving || bulkConfirming}
              onClick={() => void setBulkChoice(row, selectionForPoint(tree, row.current_exam_point_id), 'current')}>保留题库当前标签</Button>}
            <Button size="small" disabled={!isLatestJob || row.status === 'stale' || bulkSaving || bulkConfirming}
              onClick={() => void setBulkChoice(row, {}, 'deferred')}>暂缓审核</Button>
          </Space>
        </Card>)}
      </Space>}
    </Modal>
    <Modal title={editor?.kind === 'add' ? `在「${editor.knowledgeName}」下新增考点` : '修改考点名称'}
      open={!!editor} onCancel={() => setEditor(null)} onOk={() => void save()}
      okText="保存" confirmLoading={saving} okButtonProps={{ disabled: !name.trim() }}>
      <Typography.Paragraph type="secondary">新增或修改后的名称不能与全库其他考点重名。改名不会改变题目归属。</Typography.Paragraph>
      <Input maxLength={255} value={name} onChange={event => setName(event.target.value)} onPressEnter={() => void save()} placeholder="考点名称" />
    </Modal>
    <Modal title={`确认题目标签：${reviewing?.original_qid || ''}`} open={!!reviewing} width={850}
      onCancel={() => setReviewing(null)} onOk={() => void confirmResult()}
      okText="确认并应用标签" confirmLoading={confirming} okButtonProps={{ disabled: !isLatestJob || !chosenSelection.examPointId }}>
      {reviewing && <Space direction="vertical" className="full-width">
        {!isLatestJob && <Alert type="info" showIcon message="历史任务只读，不能再应用旧标签。" />}
        <Typography.Text strong>当前标签</Typography.Text>
        <RelabelLabelDetails labels={reviewing.current_labels} emptyText="当前标签不可用" />
        <Typography.Text strong>AI 建议</Typography.Text>
        <RelabelLabelDetails labels={reviewing.suggested_labels} emptyText="未生成建议标签" />
        {reviewing.uncertainty && <Alert type="warning" showIcon message={reviewing.uncertainty} />}
        <Typography.Paragraph>请先<Link to={`/questions/${reviewing.question_id}`} target="_blank">查看完整题目和题图</Link>。下方按钮只选择拟采用标签；要用自己指定的标签，请在下拉框中手动选择。点击“确认并应用标签”后才会保存。</Typography.Paragraph>
        <Typography.Text strong>拟采用标签</Typography.Text>
        <ExamPointCascadeSelect tree={tree} value={chosenSelection} onChange={setChosenSelection}
          disabled={!isLatestJob || confirming} label={reviewing.original_qid} />
        <Space wrap>
          {reviewing.suggested_exam_point_id && <Button size="small" disabled={!isLatestJob || confirming}
            onClick={() => setChosenSelection(selectionForPoint(tree, reviewing.suggested_exam_point_id))}>选择 AI 建议</Button>}
          {reviewing.current_exam_point_id && <Button size="small" disabled={!isLatestJob || confirming}
            onClick={() => setChosenSelection(selectionForPoint(tree, reviewing.current_exam_point_id))}>保留题库当前标签</Button>}
        </Space>
        <Typography.Text type="secondary">确认后只更新考点及其派生的年级、章节、知识点、核心素养；题型、难度、是否必做、答案和入池状态保持不变。</Typography.Text>
      </Space>}
    </Modal>
  </Space>
}
