import { DeleteOutlined, EditOutlined, PlusOutlined, SearchOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Input, Modal, Progress, Space, Tag, Tree, Typography, message } from 'antd'
import type { DataNode } from 'antd/es/tree'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, apiPut } from '../api/client'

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

  const requestRelabel = (resume = false) => {
    const job = relabel?.job
    Modal.confirm({
      title: resume ? '继续全题库标签任务？' : '对整个题库重新打标签？',
      content: resume
        ? '任务会从尚未完成的分组继续。中断时的当前分组可能重复产生一次模型费用。'
        : '系统会使用此刻的知识点—考点树调用模型，调整全部未归档题目的主属知识点和考点。题型、难度、答案及已发布试卷快照保持不变；无法确定或期间被人工修改的题目会跳过。',
      okText: resume ? '继续任务' : '开始重新打标签',
      cancelText: '取消',
      onOk: async () => {
        setStartingRelabel(true)
        try {
          if (resume && job) await apiPost(`/exam-points/relabel-jobs/${job.id}/resume`, {})
          else await apiPost('/exam-points/relabel-jobs', {})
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

  return <Space direction="vertical" size="large" className="page-stack">
    {contextHolder}
    <div><Typography.Title level={2}>知识点-考点树</Typography.Title>
      <Typography.Paragraph type="secondary">按年级、章、节、知识点查看考点。改名会同步更新关联题目的考点名称；删除前需先调整关联题目。</Typography.Paragraph></div>
    <Card title="全题库 AI 重新打标签" extra={<Space>
      <Button type="primary" loading={startingRelabel} disabled={!relabel?.configured || relabel?.job?.status === 'queued' || relabel?.job?.status === 'processing'}
        onClick={() => requestRelabel()}>重新打标签</Button>
      {relabel?.job?.can_resume &&
        <Button disabled={!relabel.configured} onClick={() => requestRelabel(true)}>继续上次任务</Button>}
    </Space>}>
      {!relabel?.configured && <Alert type="warning" showIcon message="标签模型尚未配置" description="请先配置批量导入使用的 Flash 模型。" />}
      {relabel?.job ? <Space direction="vertical" className="full-width">
        <Typography.Text>状态：{{ queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', paused: '已暂停' }[relabel.job.status]} · 模型：{relabel.job.model}</Typography.Text>
        <Progress percent={Math.round(relabel.job.processed_count / relabel.job.total_count * 100)}
          status={relabel.job.status === 'failed' ? 'exception' : relabel.job.status === 'completed' ? 'success' : 'active'} />
        <Typography.Text type="secondary">已处理 {relabel.job.processed_count}/{relabel.job.total_count} 道；更新 {relabel.job.updated_count}，原标签不变 {relabel.job.unchanged_count}，无法确定 {relabel.job.uncertain_count}，跳过 {relabel.job.skipped_count}。模型调用 {relabel.job.calls} 次，估算费用 ¥{relabel.job.estimated_cny.toFixed(3)} / ¥{relabel.job.budget_cny.toFixed(2)}。</Typography.Text>
        {relabel.job.error_message && <Alert type="error" showIcon message={relabel.job.error_message} />}
      </Space> : <Typography.Text type="secondary">按当前目录给全部未归档题目重新归属知识点和考点。模型建议会直接写入题库，请在运行前确认目录。</Typography.Text>}
    </Card>
    {error && <Alert type="error" showIcon message="目录加载失败" description={error} action={<Button onClick={() => void reload()}>重试</Button>} />}
    <Card title="教材目录" extra={<Input allowClear prefix={<SearchOutlined />} placeholder="搜索年级、章节、知识点或考点" value={search} onChange={event => setSearch(event.target.value)} style={{ width: 320 }} />}>
      {tree && (nodes.length ? <Tree showLine blockNode treeData={nodes}
        expandedKeys={search ? searchExpanded : expandedKeys}
        onExpand={keys => { if (!search) setExpandedKeys(keys) }} /> : <Typography.Text type="secondary">没有找到匹配的知识点或考点</Typography.Text>)}
    </Card>
    <Modal title={editor?.kind === 'add' ? `在「${editor.knowledgeName}」下新增考点` : '修改考点名称'}
      open={!!editor} onCancel={() => setEditor(null)} onOk={() => void save()}
      okText="保存" confirmLoading={saving} okButtonProps={{ disabled: !name.trim() }}>
      <Typography.Paragraph type="secondary">新增或修改后的名称不能与全库其他考点重名。改名不会改变题目归属。</Typography.Paragraph>
      <Input maxLength={255} value={name} onChange={event => setName(event.target.value)} onPressEnter={() => void save()} placeholder="考点名称" />
    </Modal>
  </Space>
}
