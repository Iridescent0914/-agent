import { DeleteOutlined, EditOutlined, PlusOutlined, SearchOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Input, Modal, Space, Tag, Tree, Typography, message } from 'antd'
import type { DataNode } from 'antd/es/tree'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, apiPut } from '../api/client'
import { useTeachingAccess } from '../components/TeachingAccess'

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

type Editor = { kind: 'add'; knowledgeKey: string; knowledgeName: string } |
  { kind: 'rename'; point: ExamPoint }

export function KnowledgeExamTreePage() {
  const { teacher } = useTeachingAccess()
  const isAdmin = teacher?.is_admin === true
  const [tree, setTree] = useState<ExamTree | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [expandedKeys, setExpandedKeys] = useState<React.Key[]>([])
  const [editor, setEditor] = useState<Editor | null>(null)
  const [name, setName] = useState('')
  const [saving, setSaving] = useState(false)
  const [messageApi, contextHolder] = message.useMessage()

  const reload = useCallback(async () => {
    try {
      setTree(await apiGet<ExamTree>('/exam-points/tree'))
      setError(null)
    } catch (reason) {
      setError((reason as Error).message)
    }
  }, [])
  useEffect(() => { void reload() }, [reload])

  const openAdd = (knowledge: KnowledgePointNode) => {
    setName('')
    setEditor({ kind: 'add', knowledgeKey: knowledge.key, knowledgeName: knowledge.name })
  }
  const openRename = (point: ExamPoint) => {
    setName(point.name)
    setEditor({ kind: 'rename', point })
  }
  const save = async () => {
    if (!editor || !name.trim() || (editor.kind === 'rename' && !isAdmin)) return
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
    if (!isAdmin) return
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
                  {isAdmin && <><Button size="small" icon={<EditOutlined />} onClick={event => { event.stopPropagation(); openRename(point) }}>改名</Button>
                  <Button size="small" danger icon={<DeleteOutlined />} onClick={event => { event.stopPropagation(); remove(point) }}>删除</Button></>}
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
  }, [tree, search, isAdmin])

  return <Space direction="vertical" size="large" className="page-stack">
    {contextHolder}
    <div><Typography.Title level={2}>知识点-考点树</Typography.Title>
      <Typography.Paragraph type="secondary">按年级、章、节、知识点查看考点。改名会同步更新关联题目的考点名称；删除前需先调整关联题目。</Typography.Paragraph></div>
    {!isAdmin && <Alert type="info" showIcon message="可以新增考点；改名和删除由管理员操作" />}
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
