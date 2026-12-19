import { DeleteOutlined, DownOutlined, EditOutlined, PlusOutlined, SearchOutlined, UpOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Checkbox, Input, InputNumber, Modal, Progress, Select, Space, Statistic, Table, Tag, Tree, Typography, message } from 'antd'
import type { DataNode } from 'antd/es/tree'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, apiPut } from '../api/client'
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
}
interface RelabelState { configured: boolean; default_budget_cny: number; max_budget_cny: number; job: RelabelJob | null }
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
}
interface RelabelResultPage { items: RelabelResult[]; total: number; page: number; page_size: number }
interface PointSelection {
  gradeIndex?: number
  chapterIndex?: number
  sectionIndex?: number
  knowledgeKey?: string
  examPointId?: string
}
interface BulkReviewDraft { items: RelabelResult[]; total: number; choices: Record<string, PointSelection> }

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
  const [relabel, setRelabel] = useState<RelabelState | null>(null)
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
  const [bulkLoading, setBulkLoading] = useState(false)
  const [bulkConfirming, setBulkConfirming] = useState(false)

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
      setRelabel(await apiGet<RelabelState>('/exam-points/relabel-jobs/latest'))
    } catch (reason) {
      message.error((reason as Error).message)
    }
  }, [])
  useEffect(() => { void loadRelabel() }, [loadRelabel])
  useEffect(() => {
    if (!relabel?.job || !['queued', 'processing'].includes(relabel.job.status)) return
    const timer = window.setInterval(() => { void loadRelabel() }, 3000)
    return () => window.clearInterval(timer)
  }, [relabel?.job?.id, relabel?.job?.status, loadRelabel])
  useEffect(() => {
    if (relabel?.job?.status === 'completed') void reload()
  }, [relabel?.job?.id, relabel?.job?.status, reload])

  const jobId = relabel?.job?.id
  const jobProgress = relabel?.job?.processed_count
  useEffect(() => { setBulkReview(null) }, [jobId])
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
    if (!relabel?.job || !reviewing || !chosenSelection.examPointId || reviewing.review_revision === null) return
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

  const openBulkReview = async (pageNumber = 1) => {
    if (!jobId) return
    setBulkLoading(true)
    try {
      const query = new URLSearchParams({
        readiness: resultReadiness, comparison: resultComparison,
        status: resultStatus,
        reviewable: 'true', page: String(pageNumber), page_size: '100',
      })
      const page = await apiGet<RelabelResultPage>(`/exam-points/relabel-jobs/${jobId}/results?${query}`)
      setBulkReview({
        items: page.items, total: page.total,
        choices: Object.fromEntries(page.items.map(row => [row.question_id,
          row.status === 'suggested' ? selectionForPoint(tree, row.suggested_exam_point_id) : {}])),
      })
      setBulkPage(pageNumber)
    } catch (reason) {
      messageApi.error((reason as Error).message)
    } finally {
      setBulkLoading(false)
    }
  }

  const submitBulkReview = () => {
    if (!jobId || !bulkReview) return
    const items = bulkReview.items.filter(row =>
      ['suggested', 'needs_manual'].includes(row.status) && row.review_revision !== null &&
      !!bulkReview.choices[row.question_id]?.examPointId).map(row => ({
        question_id: row.question_id,
        exam_point_id: bulkReview.choices[row.question_id].examPointId,
        expected_review_revision: row.review_revision,
      }))
    if (!items.length) return
    Modal.confirm({
      title: `确认应用 ${items.length} 道题的考点标签？`,
      content: '只会写入已选定考点且题目仍有效的题，包括选择保留当前标签的题。提交期间已变化或删除的题会跳过，其他题照常确认；考点目录变化等其他校验错误仍会整批回滚。题型、难度、必做标记和入池状态不变。',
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
    const job = relabel?.job
    const maxBudget = relabel?.max_budget_cny ?? 1000
    const continuing = mode !== 'new'
    const initialBudget = continuing && job
      ? (job.estimated_cny + 0.1 > job.budget_cny + 1e-9
        ? Math.min(maxBudget, Math.max(job.budget_cny + 1, Math.ceil((job.estimated_cny + 1) * 100) / 100))
        : job.budget_cny)
      : relabel?.default_budget_cny ?? 20
    let selectedBudget: number | null = initialBudget
    let acknowledgedUnpricedCalls = false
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
        setStartingRelabel(true)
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
          else await apiPost('/exam-points/relabel-jobs', { budget_cny: selectedBudget })
          setResults(null)
          setBulkReview(null)
          setResultPage(1)
          await loadRelabel()
        } catch (reason) {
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

  const bulkReadyCount = bulkReview?.items.filter(row =>
    ['suggested', 'needs_manual'].includes(row.status) && row.review_revision !== null &&
    !!bulkReview.choices[row.question_id]?.examPointId).length || 0

  return <Space direction="vertical" size="large" className="page-stack">
    {contextHolder}
    <div><Space align="center" wrap><Typography.Title level={2} style={{ marginBottom: 0 }}>知识点-考点树</Typography.Title><KnowledgeExamTreeHelp /></Space>
      <Typography.Paragraph type="secondary">按年级、章、节、知识点查看考点。改名会同步更新关联题目的考点名称；删除前需先调整关联题目。</Typography.Paragraph></div>
    <Card title="全题库 AI 重新打标签" extra={<Space>
      <Button type="primary" loading={startingRelabel} disabled={!relabel?.configured || relabel?.job?.status === 'queued' || relabel?.job?.status === 'processing'}
        onClick={() => requestRelabel()}>全部重新打标签</Button>
      {relabel?.job?.can_resume &&
        <Button disabled={!relabel.configured} onClick={() => requestRelabel('resume')}>继续上次任务</Button>}
    </Space>}>
      {!relabel?.configured && <Alert type="warning" showIcon message="标签模型尚未配置" description="请先配置批量导入使用的 Flash 模型。" />}
      {relabel?.job ? <Space direction="vertical" className="full-width">
        <Typography.Text>状态：{{ queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', paused: '已暂停' }[relabel.job.status]} · 模型：{relabel.job.model}</Typography.Text>
        <Progress percent={Math.round(relabel.job.processed_count / relabel.job.total_count * 100)}
          status={relabel.job.status === 'failed' ? 'exception' : relabel.job.status === 'completed' ? 'success' : 'active'} />
        <Typography.Text type="secondary">累计处理 {relabel.job.processed_count}/{relabel.job.total_count} 题次。同一道题重新识别会再次计数。</Typography.Text>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 12, width: '100%' }}>
          <Card size="small"><Statistic title="AI 已生成建议" value={relabel.job.updated_count + relabel.job.unchanged_count} suffix="题次" />
            <Typography.Text type="secondary">与原标签不同 {relabel.job.updated_count}；相同 {relabel.job.unchanged_count}。建议不会自动改题。</Typography.Text></Card>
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
    {relabel?.job && <Card title="逐题标签结果" extra={<Space wrap>
      <Button type="primary" loading={bulkLoading} disabled={!tree || ['queued', 'processing'].includes(relabel.job.status)}
        onClick={() => void openBulkReview()}>批量审核工作台</Button>
      <Button loading={startingRelabel} disabled={!relabel.configured || relabel.job.status !== 'completed'}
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
            disabled={!tree || ['queued', 'processing'].includes(relabel.job?.status || '') || !['suggested', 'needs_manual'].includes(row.status)}
            onClick={() => {
              setReviewing(row)
              setChosenSelection(selectionForPoint(tree, row.suggested_exam_point_id))
            }}>
            查看并确认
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
      onCancel={() => { if (!bulkConfirming) setBulkReview(null) }}
      footer={<Space wrap>
        <Button disabled={bulkConfirming} onClick={() => setBulkReview(null)}>关闭</Button>
        <Button type="primary" loading={bulkConfirming} disabled={!bulkReadyCount}
          onClick={submitBulkReview}>整批确认已确定的 {bulkReadyCount} 题</Button>
      </Space>}>
      {bulkReview && <Space direction="vertical" size="middle" style={{ width: '100%', maxHeight: '68vh', overflowY: 'auto' }}>
        <Alert type="info" showIcon message={`当前筛选下待审 ${bulkReview.total} 题；第 ${bulkPage} 页载入 ${bulkReview.items.length} 题，已确定 ${bulkReadyCount} 题`}
          description="AI 建议已预填，请逐题核对。要用自己指定的标签，请在下方依次选择年级、章、节、知识点和考点；选择“保留题库当前标签”也需要整批确认。选择“本次跳过”则不提交该题，原标签不变。切换页面会清除未提交的选择。" />
        <Space>
          <Button disabled={bulkPage <= 1 || bulkLoading || bulkConfirming} loading={bulkLoading}
            onClick={() => void openBulkReview(bulkPage - 1)}>上一页</Button>
          <Button disabled={bulkPage * 100 >= bulkReview.total || bulkLoading || bulkConfirming} loading={bulkLoading}
            onClick={() => void openBulkReview(bulkPage + 1)}>下一页</Button>
        </Space>
        {!bulkReview.items.length && <Typography.Text type="secondary">当前筛选下没有待审题目。</Typography.Text>}
        {bulkReview.items.map((row, index) => <Card key={row.question_id} size="small"
          title={<Space wrap>第 {index + 1} 题 · {row.original_qid}
            {row.grading_readiness === 'machine_ready' ? <Tag color="green">自动组卷池</Tag> : <Tag color="orange">待入库验证</Tag>}
            {row.comparison === 'same' ? <Tag color="green">相同</Tag> : row.comparison === 'different' ? <Tag color="orange">不同</Tag> : <Tag>无法比较</Tag>}
            {row.status === 'stale' && <Tag color="red">题目已变化或删除</Tag>}</Space>}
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
            disabled={row.status === 'stale' || bulkConfirming} label={row.original_qid}
            onChange={selection => setBulkReview(current => current ? { ...current,
              choices: { ...current.choices, [row.question_id]: selection } } : current)} />
          <Space wrap style={{ marginTop: 8 }}>
            {row.suggested_exam_point_id && <Button size="small" disabled={row.status === 'stale' || bulkConfirming}
              onClick={() => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: selectionForPoint(tree, row.suggested_exam_point_id) } } : current)}>选择 AI 建议</Button>}
            {row.current_exam_point_id && <Button size="small" disabled={row.status === 'stale' || bulkConfirming}
              onClick={() => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: selectionForPoint(tree, row.current_exam_point_id) } } : current)}>保留题库当前标签</Button>}
            <Button size="small" disabled={row.status === 'stale' || bulkConfirming}
              onClick={() => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: {} } } : current)}>本次跳过（不提交）</Button>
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
      okText="确认并应用标签" confirmLoading={confirming} okButtonProps={{ disabled: !chosenSelection.examPointId }}>
      {reviewing && <Space direction="vertical" className="full-width">
        <Typography.Text strong>当前标签</Typography.Text>
        <RelabelLabelDetails labels={reviewing.current_labels} emptyText="当前标签不可用" />
        <Typography.Text strong>AI 建议</Typography.Text>
        <RelabelLabelDetails labels={reviewing.suggested_labels} emptyText="未生成建议标签" />
        {reviewing.uncertainty && <Alert type="warning" showIcon message={reviewing.uncertainty} />}
        <Typography.Paragraph>请先<Link to={`/questions/${reviewing.question_id}`} target="_blank">查看完整题目和题图</Link>。下方按钮只选择拟采用标签；要用自己指定的标签，请在下拉框中手动选择。点击“确认并应用标签”后才会保存。</Typography.Paragraph>
        <Typography.Text strong>拟采用标签</Typography.Text>
        <ExamPointCascadeSelect tree={tree} value={chosenSelection} onChange={setChosenSelection}
          disabled={confirming} label={reviewing.original_qid} />
        <Space wrap>
          {reviewing.suggested_exam_point_id && <Button size="small" disabled={confirming}
            onClick={() => setChosenSelection(selectionForPoint(tree, reviewing.suggested_exam_point_id))}>选择 AI 建议</Button>}
          {reviewing.current_exam_point_id && <Button size="small" disabled={confirming}
            onClick={() => setChosenSelection(selectionForPoint(tree, reviewing.current_exam_point_id))}>保留题库当前标签</Button>}
        </Space>
        <Typography.Text type="secondary">确认后只更新考点及其派生的年级、章节、知识点、核心素养；题型、难度、是否必做、答案和入池状态保持不变。</Typography.Text>
      </Space>}
    </Modal>
  </Space>
}
