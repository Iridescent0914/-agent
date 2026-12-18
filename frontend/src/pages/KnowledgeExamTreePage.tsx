import { DeleteOutlined, EditOutlined, PlusOutlined, SearchOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Input, Modal, Progress, Select, Space, Table, Tag, Tree, Typography, message } from 'antd'
import type { DataNode } from 'antd/es/tree'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, apiPut } from '../api/client'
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
  calls: number
  budget_cny: number
  estimated_cny: number
  error_message: string | null
}
interface RelabelState { configured: boolean; job: RelabelJob | null }
interface RelabelResult {
  question_id: string
  original_qid: string
  question_text: string
  options: unknown
  assets: AssetInfo[]
  grading_readiness: string | null
  current_core_literacy: string | null
  current_exam_point_id: string | null
  current_exam_point_name: string | null
  current_knowledge_point_name: string | null
  current_path: string | null
  suggested_exam_point_id: string | null
  suggested_core_literacy: string | null
  suggested_exam_point_name: string | null
  suggested_path: string | null
  comparison: 'same' | 'different' | 'unavailable'
  status: 'pending' | 'suggested' | 'needs_manual' | 'stale' | 'confirmed'
  uncertainty: string | null
  review_revision: number | null
}
interface RelabelResultPage { items: RelabelResult[]; total: number; page: number; page_size: number }
interface BulkReviewDraft { items: RelabelResult[]; total: number; choices: Record<string, string | undefined> }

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
  const [resultSuggestion, setResultSuggestion] = useState('all')
  const [resultReadiness, setResultReadiness] = useState('all')
  const [resultComparison, setResultComparison] = useState('all')
  const [resultPage, setResultPage] = useState(1)
  const [results, setResults] = useState<RelabelResultPage | null>(null)
  const [resultsLoading, setResultsLoading] = useState(false)
  const [reviewing, setReviewing] = useState<RelabelResult | null>(null)
  const [chosenPointId, setChosenPointId] = useState<string | undefined>()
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
    const controller = new AbortController()
    setResultsLoading(true)
    const query = new URLSearchParams({
      suggestion: resultSuggestion, readiness: resultReadiness, comparison: resultComparison,
      page: String(resultPage), page_size: '20',
    })
    apiGet<RelabelResultPage>(`/exam-points/relabel-jobs/${jobId}/results?${query}`, controller.signal)
      .then(setResults)
      .catch((reason: Error) => { if (reason.name !== 'AbortError') messageApi.error(reason.message) })
      .finally(() => setResultsLoading(false))
    return () => controller.abort()
  }, [jobId, jobProgress, resultSuggestion, resultReadiness, resultComparison, resultPage, resultRefresh])

  const pointOptions = useMemo(() => (tree?.grades || []).flatMap(grade =>
    grade.chapters.flatMap(chapter => chapter.sections.flatMap(section =>
      section.knowledge_points.flatMap(knowledge => knowledge.exam_points.map(point => ({
        value: point.id,
        label: `${grade.name} / ${chapter.name} / ${section.name} / ${knowledge.name} / ${point.name}`,
      })))))), [tree])

  const confirmResult = async () => {
    if (!relabel?.job || !reviewing || !chosenPointId || reviewing.review_revision === null) return
    setConfirming(true)
    try {
      await apiPost(`/exam-points/relabel-jobs/${relabel.job.id}/results/${reviewing.question_id}/confirm`, {
        exam_point_id: chosenPointId, expected_review_revision: reviewing.review_revision,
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
        suggestion: resultSuggestion, readiness: resultReadiness, comparison: resultComparison,
        reviewable: 'true', page: String(pageNumber), page_size: '100',
      })
      const page = await apiGet<RelabelResultPage>(`/exam-points/relabel-jobs/${jobId}/results?${query}`)
      setBulkReview({
        items: page.items, total: page.total,
        choices: Object.fromEntries(page.items.map(row => [row.question_id,
          row.status === 'suggested' ? row.suggested_exam_point_id || undefined : undefined])),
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
      !!bulkReview.choices[row.question_id]).map(row => ({
        question_id: row.question_id,
        exam_point_id: bulkReview.choices[row.question_id],
        expected_review_revision: row.review_revision,
      }))
    if (!items.length) return
    Modal.confirm({
      title: `确认应用 ${items.length} 道题的考点标签？`,
      content: '系统会按工作台中逐题确定的考点整批写入。未确定考点的题保留原标签；任一题版本或目录变化时整批回滚。题型、难度、必做标记和入池状态不变。',
      okText: '整批确认并应用', cancelText: '返回核对',
      onOk: async () => {
        setBulkConfirming(true)
        try {
          const response = await apiPost<{ confirmed_count: number }>(
            `/exam-points/relabel-jobs/${jobId}/confirm-batch`, { items })
          messageApi.success(`已批量确认 ${response.confirmed_count} 道题`)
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

  const requestRelabel = (resume = false) => {
    const job = relabel?.job
    Modal.confirm({
      title: resume ? '继续全题库标签任务？' : '对整个题库重新打标签？',
      content: resume
        ? '任务会从尚未完成的分组继续。中断时的当前分组可能重复产生一次模型费用。'
        : '系统会使用此刻的知识点—考点树，为题库中全部未归档题目生成考点建议。AI 不会直接改题；请在结果列表逐题确认考点及派生标签。AI 无法确定考点时保留原标签，老师可以手动选择。题型、难度、是否必做和入池状态保持不变。',
      okText: resume ? '继续任务' : '开始重新打标签',
      cancelText: '取消',
      onOk: async () => {
        setStartingRelabel(true)
        try {
          if (resume && job) await apiPost(`/exam-points/relabel-jobs/${job.id}/resume`, {})
          else await apiPost('/exam-points/relabel-jobs', {})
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
    !!bulkReview.choices[row.question_id]).length || 0

  return <Space direction="vertical" size="large" className="page-stack">
    {contextHolder}
    <div><Typography.Title level={2}>知识点-考点树</Typography.Title>
      <Typography.Paragraph type="secondary">按年级、章、节、知识点查看考点。改名会同步更新关联题目的考点名称；删除前需先调整关联题目。</Typography.Paragraph></div>
    <Card title="全题库 AI 重新打标签" extra={<Space>
      <Button type="primary" loading={startingRelabel} disabled={!relabel?.configured || relabel?.job?.status === 'queued' || relabel?.job?.status === 'processing'}
        onClick={() => requestRelabel()}>全部重新打标签</Button>
      {relabel?.job?.can_resume &&
        <Button disabled={!relabel.configured} onClick={() => requestRelabel(true)}>继续上次任务</Button>}
    </Space>}>
      {!relabel?.configured && <Alert type="warning" showIcon message="标签模型尚未配置" description="请先配置批量导入使用的 Flash 模型。" />}
      {relabel?.job ? <Space direction="vertical" className="full-width">
        <Typography.Text>状态：{{ queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', paused: '已暂停' }[relabel.job.status]} · 模型：{relabel.job.model}</Typography.Text>
        <Progress percent={Math.round(relabel.job.processed_count / relabel.job.total_count * 100)}
          status={relabel.job.status === 'failed' ? 'exception' : relabel.job.status === 'completed' ? 'success' : 'active'} />
        <Typography.Text type="secondary">已处理 {relabel.job.processed_count}/{relabel.job.total_count} 道；建议变更 {relabel.job.updated_count}，建议不变 {relabel.job.unchanged_count}，AI 未确定考点 {relabel.job.uncertain_count}，过期或超限 {relabel.job.skipped_count}，教师已确认 {relabel.job.confirmed_count}。模型调用 {relabel.job.calls} 次，估算费用 ¥{relabel.job.estimated_cny.toFixed(3)} / ¥{relabel.job.budget_cny.toFixed(2)}。</Typography.Text>
        {relabel.job.error_message && <Alert type="error" showIcon message={relabel.job.error_message} />}
      </Space> : <Typography.Text type="secondary">按当前目录为全部未归档题目生成考点建议。年级、章节、知识点和核心素养由考点派生，老师确认后才写入题库。</Typography.Text>}
    </Card>
    {relabel?.job && <Card title="逐题标签结果" extra={<Space wrap>
      <Select value={resultSuggestion} style={{ width: 180 }} onChange={value => { setResultSuggestion(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部 AI 结果' }, { value: 'with_suggestion', label: 'AI 生成了建议标签' },
          { value: 'without_suggestion', label: 'AI 未生成建议标签' }]} />
      <Select value={resultReadiness} style={{ width: 150 }} onChange={value => { setResultReadiness(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部题目状态' }, { value: 'machine_ready', label: '自动组卷池' },
          { value: 'raw_answer_only', label: '待入库验证' }]} />
      <Select value={resultComparison} style={{ width: 150 }} onChange={value => { setResultComparison(value); setResultPage(1) }}
        options={[{ value: 'all', label: '全部对比结果' }, { value: 'same', label: '相同' },
          { value: 'different', label: '不同' }]} />
      <Button type="primary" loading={bulkLoading} disabled={['queued', 'processing'].includes(relabel.job.status)}
        onClick={() => void openBulkReview()}>批量审核工作台</Button>
      <Button disabled={!relabel.configured || ['queued', 'processing'].includes(relabel.job.status)}
        onClick={() => requestRelabel()}>全部重新打标签</Button>
    </Space>}>
      <Typography.Paragraph type="secondary">对比当前题库标签与本次 AI 建议的考点及派生标签；AI 未给出建议时显示“无法比较”，不进入相同或不同筛选。人工确认会更新当前标签，但不会改变 AI 建议的筛选归类。AI 不确定时保留原标签，老师可手动选择；题型、难度、是否必做和入池状态保持不变。</Typography.Paragraph>
      <Typography.Paragraph type="secondary">批量审核工作台按当前筛选条件分页载入待审题，每页最多 100 道。逐题核对 AI 建议或手动指定考点后，统一提交本页已确定的标签；未确定的题保留原标签。</Typography.Paragraph>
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
          { title: '当前标签', key: 'current', width: 250, render: (_, row) => <Space direction="vertical" size={0}>
            <span>{row.current_path || '无考点'}</span>
            <span>核心素养：{row.current_core_literacy || '无'}</span></Space> },
          { title: 'AI 建议', key: 'suggested', width: 300, render: (_, row) => <Space direction="vertical" size={0}>
            <Typography.Text title={row.suggested_path || undefined}>{row.suggested_path || '无知识点 / 考点'}</Typography.Text>
            <span>核心素养：{row.suggested_core_literacy || '无'}</span></Space> },
          { title: '标签对比', key: 'comparison', width: 100, render: (_, row) => row.comparison === 'same'
            ? <Tag color="green">相同</Tag> : row.comparison === 'different'
              ? <Tag color="orange">不同</Tag> : <Tag>无法比较</Tag> },
          { title: '处理情况', key: 'status', width: 170, render: (_, row) => row.status === 'confirmed'
            ? <Tag color="green">老师已确认</Tag> : row.status === 'pending'
              ? <Tag>等待 AI</Tag> : row.status === 'stale'
                ? <Tag color="orange">题目已变化</Tag> : row.status === 'needs_manual'
                  ? <Tag color="red">AI 未确定，可人工选择</Tag> : <Tag color="blue">待老师确认</Tag> },
          { title: '操作', key: 'action', width: 130, render: (_, row) => <Button size="small"
            disabled={['queued', 'processing'].includes(relabel.job?.status || '') || !['suggested', 'needs_manual'].includes(row.status)}
            onClick={() => {
              setReviewing(row)
              setChosenPointId(row.suggested_exam_point_id || undefined)
            }}>
            查看并确认
          </Button> },
        ]} />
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
          description="AI 建议已预填为拟采用考点，请逐题核对。AI 没有建议的题须手动选择考点；清空考点可暂不处理。切换页面会清除当前页尚未提交的选择。" />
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
            {row.status === 'stale' && <Tag color="red">题目已变化</Tag>}</Space>}
          extra={<Link to={`/questions/${row.question_id}`} target="_blank">查看完整题目和题图</Link>}>
          <RichQuestionText text={row.question_text} assets={row.assets} />
          {row.options !== null && row.options !== undefined && <QuestionOptions options={row.options} assets={row.assets} />}
          <Typography.Paragraph><Typography.Text strong>当前标签：</Typography.Text>{row.current_path || '无考点'}；核心素养：{row.current_core_literacy || '无'}</Typography.Paragraph>
          <Typography.Paragraph><Typography.Text strong>AI 建议：</Typography.Text>{row.suggested_path || '未生成建议标签'}；核心素养：{row.suggested_core_literacy || '无'}</Typography.Paragraph>
          {row.uncertainty && <Alert type="warning" showIcon message={row.uncertainty} style={{ marginBottom: 12 }} />}
          <Space wrap style={{ width: '100%' }}>
            <Typography.Text strong>拟采用考点</Typography.Text>
            <Select showSearch allowClear aria-label={`${row.original_qid} 拟采用考点`}
              value={bulkReview.choices[row.question_id]} disabled={row.status === 'stale' || bulkConfirming}
              onChange={value => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: value } } : current)}
              placeholder="手动选择完整考点，留空则暂不处理" options={pointOptions}
              optionFilterProp="label" style={{ width: 540, maxWidth: '100%' }} />
            {row.suggested_exam_point_id && <Button size="small" disabled={row.status === 'stale' || bulkConfirming}
              onClick={() => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: row.suggested_exam_point_id || undefined } } : current)}>采用 AI 建议</Button>}
            {row.current_exam_point_id && <Button size="small" disabled={row.status === 'stale' || bulkConfirming}
              onClick={() => setBulkReview(current => current ? { ...current,
                choices: { ...current.choices, [row.question_id]: row.current_exam_point_id || undefined } } : current)}>保留当前标签并确认</Button>}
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
    <Modal title={`确认题目标签：${reviewing?.original_qid || ''}`} open={!!reviewing}
      onCancel={() => setReviewing(null)} onOk={() => void confirmResult()}
      okText="确认并应用标签" confirmLoading={confirming} okButtonProps={{ disabled: !chosenPointId }}>
      {reviewing && <Space direction="vertical" className="full-width">
        <Typography.Paragraph>当前：{reviewing.current_path || '无考点'}；核心素养：{reviewing.current_core_literacy || '无'}。<br />
          AI 建议：{reviewing.suggested_path || '无知识点 / 考点'}；核心素养：{reviewing.suggested_core_literacy || '无'}。</Typography.Paragraph>
        {reviewing.uncertainty && <Alert type="warning" showIcon message={reviewing.uncertainty} />}
        <Typography.Paragraph>请先<Link to={`/questions/${reviewing.question_id}`} target="_blank">查看完整题目和题图</Link>，再确认考点。</Typography.Paragraph>
        <Select showSearch allowClear value={chosenPointId} onChange={setChosenPointId}
          placeholder="选择完整的知识点—考点标签" options={pointOptions}
          optionFilterProp="label" style={{ width: '100%' }} />
        <Typography.Text type="secondary">确认后只更新考点及其派生的年级、章节、知识点、核心素养；题型、难度、是否必做、答案和入池状态保持不变。</Typography.Text>
      </Space>}
    </Modal>
  </Space>
}
