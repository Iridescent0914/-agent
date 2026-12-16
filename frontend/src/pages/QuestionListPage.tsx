import { DeleteOutlined, SearchOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Col, Empty, Form, Input, Modal, Row, Select, Space, Statistic, Table, Tag, Typography, message } from 'antd'
import type { ColumnsType, TablePaginationConfig } from 'antd/es/table'
import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { apiDelete, apiGet } from '../api/client'
import type { Page, QuestionCatalogStats, QuestionSummary } from '../types'
import { useTeachingAccess } from '../components/TeachingAccess'

const typeLabel: Record<string, string> = {
  choice: '选择题',
  fill_blank: '填空题',
  calculation: '计算题',
  solution: '解答题',
  true_false: '判断题',
  unknown: '待确认题型',
}

function cleanPreview(value: string) {
  return value.replace(/\[ASSET:[^\]]+\]/g, '[公式]').replace(/\s+/g, ' ').slice(0, 100)
}

interface ExamPointOption { id: string; name: string }
interface KnowledgeOption { key: string; name: string; exam_points: ExamPointOption[] }
interface SectionOption { name: string; knowledge_points: KnowledgeOption[] }
interface ChapterOption { code: string; name: string; sections: SectionOption[] }
interface GradeOption { name: string; chapters: ChapterOption[] }
interface ExamPointTree { grades: GradeOption[] }

function pathForExamPoint(tree: ExamPointTree, id: string) {
  for (const grade of tree.grades) {
    for (const chapter of grade.chapters) {
      for (const section of chapter.sections) {
        for (const knowledge of section.knowledge_points) {
          if (knowledge.exam_points.some((point) => point.id === id)) {
            return { grade: grade.name, chapter_code: chapter.code, section: section.name, knowledge_point_code: knowledge.key }
          }
        }
      }
    }
  }
  return null
}

export function QuestionListPage() {
  const { teacher } = useTeachingAccess()
  const isAdmin = teacher?.is_admin === true
  const [filterForm] = Form.useForm()
  const [searchParams, setSearchParams] = useSearchParams()
  const [data, setData] = useState<Page<QuestionSummary> | null>(null)
  const [stats, setStats] = useState<QuestionCatalogStats | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [tree, setTree] = useState<ExamPointTree | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const page = Number(searchParams.get('page') || 1)
  const pageSize = Number(searchParams.get('page_size') || 20)
  const filterGrade = Form.useWatch('grade', filterForm)
  const filterChapterCode = Form.useWatch('chapter_code', filterForm)
  const filterSection = Form.useWatch('section', filterForm)
  const filterKnowledgeCode = Form.useWatch('knowledge_point_code', filterForm)
  const filterGradeNode = tree?.grades.find((grade) => grade.name === filterGrade)
  const filterChapter = filterGradeNode?.chapters.find((chapter) => chapter.code === filterChapterCode)
  const filterSections = filterChapter?.sections || []
  const filterKnowledgePoints = filterSections
    .filter((section) => !filterSection || section.name === filterSection)
    .flatMap((section) => section.knowledge_points)
  const filterKnowledge = filterKnowledgePoints.find((point) => point.key === filterKnowledgeCode)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError(null)
    apiGet<Page<QuestionSummary>>(`/questions?${searchParams.toString()}`, controller.signal)
      .then(setData)
      .catch((reason: Error) => {
        if (reason.name !== 'AbortError') setError(reason.message)
      })
      .finally(() => setLoading(false))
    return () => controller.abort()
  }, [searchParams, refreshKey])

  useEffect(() => {
    const controller = new AbortController()
    apiGet<QuestionCatalogStats>('/questions/stats', controller.signal)
      .then(setStats)
      .catch(() => undefined)
    return () => controller.abort()
  }, [refreshKey])

  useEffect(() => {
    apiGet<ExamPointTree>('/exam-points/tree')
      .then(setTree)
      .catch((reason: Error) => setError(reason.message))
  }, [])

  useEffect(() => {
    const examPointId = searchParams.get('exam_point_id')
    const path = examPointId && tree ? pathForExamPoint(tree, examPointId) : null
    filterForm.setFieldsValue({
      keyword: searchParams.get('keyword') || '',
      grade: path?.grade || searchParams.get('grade') || undefined,
      chapter_code: path?.chapter_code || searchParams.get('chapter_code') || undefined,
      section: path?.section || searchParams.get('section') || undefined,
      knowledge_point_code: path?.knowledge_point_code || searchParams.get('knowledge_point_code') || undefined,
      exam_point_id: examPointId || undefined,
      question_type: searchParams.get('question_type') || undefined,
      grading_readiness: searchParams.get('grading_readiness') || undefined,
      difficulty: searchParams.get('difficulty') ? Number(searchParams.get('difficulty')) : undefined,
    })
  }, [filterForm, searchParams, tree])

  function deleteQuestion(record: QuestionSummary) {
    if (!isAdmin) return
    Modal.confirm({
      title: `删除题目 ${record.original_qid}？`,
      content: '题目将退出题库和后续组卷；既有试卷快照与历史作答会保留。',
      okText: '确认删除', cancelText: '取消', okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await apiDelete(`/questions/${record.id}`, { operator_name: '任课教师' })
          message.success('题目已删除')
          setRefreshKey((value) => value + 1)
        } catch (reason) {
          setError((reason as Error).message)
        }
      },
    })
  }

  const columns: ColumnsType<QuestionSummary> = [
    {
      title: '题目',
      dataIndex: 'original_qid',
      width: 360,
      render: (_, record) => (
        <Space direction="vertical" size={2}>
          <Link to={`/questions/${record.id}`}><Typography.Text strong>{record.original_qid}</Typography.Text></Link>
          <Typography.Text type="secondary">{cleanPreview(record.question_text)}</Typography.Text>
        </Space>
      ),
    },
    { title: '题型', dataIndex: 'question_type', width: 90, render: (value) => typeLabel[value] || value },
    {
      title: '题库状态',
      dataIndex: 'grading_readiness',
      width: 145,
      render: (value, record) => value === 'machine_ready'
        ? <Tag color="green">自动组卷池</Tag>
        : <Space direction="vertical" size={2}>
            <Tag color="orange">待入库验证</Tag>
            {record.import_issue_count > 0 && <Typography.Text type="secondary">{record.import_issue_count} 项待处理</Typography.Text>}
          </Space>,
    },
    { title: '难度', dataIndex: 'difficulty', width: 100, render: (value: number) => '★'.repeat(value) },
    { title: '年级', dataIndex: 'grade', width: 110 },
    { title: '主属节', dataIndex: 'section', width: 180 },
    { title: '节内主属 KP', dataIndex: ['main_knowledge_point', 'name'], width: 210 },
    { title: '主属考点', dataIndex: 'exam_point_name', width: 210 },
    { title: '核心素养', dataIndex: 'core_literacy', width: 150 },
    { title: '必做', dataIndex: 'is_required', width: 70, render: (value: boolean) => value ? <Tag color="red">是</Tag> : '否' },
    {
      title: '操作',
      key: 'action',
      width: 210,
      fixed: 'right',
      render: (_, record) => {
        const canEdit = isAdmin && (record.question_type === 'choice' || record.question_type === 'fill_blank' || record.question_type === 'true_false')
        const isPending = record.grading_readiness === 'raw_answer_only'
        const label = canEdit ? (isPending ? '去审核' : '撤回/编辑') : '查看'
        return <Space>
          <Link to={`/questions/${record.id}`}>
            <Button
              type={canEdit && isPending ? 'primary' : canEdit ? 'default' : 'link'}
              danger={canEdit && !isPending}
            >
              {label}
            </Button>
          </Link>
          {isAdmin && <Button danger type='text' icon={<DeleteOutlined />} onClick={() => deleteQuestion(record)}>删除</Button>}
        </Space>
      },
    },
  ]

  function update(values: Record<string, string | number | undefined>) {
    const next = new URLSearchParams(searchParams)
    Object.entries(values).forEach(([key, value]) => {
      if (value === undefined || value === '') next.delete(key)
      else next.set(key, String(value))
    })
    setSearchParams(next)
  }

  const pagination: TablePaginationConfig = {
    current: page,
    pageSize,
    total: data?.total || 0,
    showSizeChanger: true,
    showTotal: (total) => `共 ${total} 组题`,
    onChange: (nextPage, nextSize) => update({ page: nextPage, page_size: nextSize }),
  }

  return (
    <Space direction="vertical" size="large" className="page-stack">
      <div className='student-heading'>
        <div>
          <Typography.Title level={2}>题库</Typography.Title>
          <Typography.Text type='secondary'>可按六至九年级完整教材目录逐级选择年级、章、主属节、知识点和主属考点；只有结构化答案可靠的题目才进入自动组卷池。</Typography.Text>
        </div>
      </div>
      {!isAdmin && <Alert type="info" showIcon message="正式题库为共享只读资料" description="全局题目修改由管理员维护；你可以在自己的导入批次中审核并入库题目。" />}
      <Row gutter={16}>
        <Col xs={24} md={8}><Card><Statistic title="原始题库" value={stats?.total ?? 0} suffix="组" /></Card></Col>
        <Col xs={12} md={8}><Card><Statistic title="自动组卷池" value={stats?.ready_count ?? 0} suffix="组" valueStyle={{ color: '#237804' }} /></Card></Col>
        <Col xs={12} md={8}><Card><Statistic title="待入库验证" value={stats?.pending_count ?? 0} suffix="组" valueStyle={{ color: '#d46b08' }} /></Card></Col>
      </Row>
      <Alert
        type="info"
        showIcon
        message="自动组卷池与待入库题已隔离"
        description="待入库题可查看题干、原始参考答案和技术问题，但不会被推荐算法选入学生作业。"
      />
      <Card>
        <Form
          form={filterForm}
          layout="vertical"
          initialValues={{
            keyword: searchParams.get('keyword') || '',
            grade: searchParams.get('grade') || undefined,
            chapter_code: searchParams.get('chapter_code') || undefined,
            section: searchParams.get('section') || undefined,
            knowledge_point_code: searchParams.get('knowledge_point_code') || undefined,
            exam_point_id: searchParams.get('exam_point_id') || undefined,
            question_type: searchParams.get('question_type') || undefined,
            grading_readiness: searchParams.get('grading_readiness') || undefined,
            difficulty: searchParams.get('difficulty') ? Number(searchParams.get('difficulty')) : undefined,
          }}
          onFinish={(values) => update({ ...values, page: 1 })}
        >
          <Row gutter={16} align="bottom">
            <Col xs={24} md={5}><Form.Item name="keyword" label="关键词或 qid"><Input allowClear prefix={<SearchOutlined />} /></Form.Item></Col>
            <Col xs={12} md={3}><Form.Item name="grade" label="年级"><Select allowClear showSearch optionFilterProp="label" options={(tree?.grades || []).map((grade) => ({ value: grade.name, label: grade.name }))} onChange={() => filterForm.setFieldsValue({ chapter_code: undefined, section: undefined, knowledge_point_code: undefined, exam_point_id: undefined })} /></Form.Item></Col>
            <Col xs={12} md={4}><Form.Item name="chapter_code" label="章"><Select allowClear showSearch optionFilterProp="label" disabled={!filterGrade} options={(filterGradeNode?.chapters || []).map((chapter) => ({ value: chapter.code, label: chapter.name }))} onChange={() => filterForm.setFieldsValue({ section: undefined, knowledge_point_code: undefined, exam_point_id: undefined })} /></Form.Item></Col>
            <Col xs={12} md={5}><Form.Item name="section" label="主属节"><Select allowClear showSearch optionFilterProp="label" disabled={!filterChapterCode} options={filterSections.map((section) => ({ value: section.name, label: section.name }))} onChange={(value) => {
              const selectedCode = filterForm.getFieldValue('knowledge_point_code') as string | undefined
              if (selectedCode && !filterSections.some((section) => (!value || section.name === value) && section.knowledge_points.some((point) => point.key === selectedCode))) {
                filterForm.setFieldsValue({ knowledge_point_code: undefined, exam_point_id: undefined })
              }
            }} /></Form.Item></Col>
            <Col xs={24} md={7}><Form.Item name="knowledge_point_code" label="节内主属 KP"><Select allowClear showSearch optionFilterProp="label" disabled={!filterChapterCode} placeholder={filterSection ? '仅显示本节知识点' : '可不选节，直接选择本章知识点'} options={filterKnowledgePoints.map((point) => ({ value: point.key, label: point.name }))} onChange={() => filterForm.setFieldValue('exam_point_id', undefined)} /></Form.Item></Col>
          </Row>
          <Row gutter={16} align="bottom">
            <Col xs={24} md={6}><Form.Item name="exam_point_id" label="主属考点"><Select allowClear showSearch optionFilterProp="label" disabled={!filterKnowledgeCode} placeholder="先选择知识点" options={(filterKnowledge?.exam_points || []).map((point) => ({ value: point.id, label: point.name }))} /></Form.Item></Col>
            <Col xs={12} md={5}><Form.Item name="grading_readiness" label="题库状态"><Select allowClear options={[{ value: 'machine_ready', label: '自动组卷池' }, { value: 'raw_answer_only', label: '待入库验证' }]} /></Form.Item></Col>
            <Col xs={12} md={5}><Form.Item name="question_type" label="题型"><Select allowClear options={Object.entries(typeLabel).map(([value, label]) => ({ value, label }))} /></Form.Item></Col>
            <Col xs={12} md={4}><Form.Item name="difficulty" label="难度"><Select allowClear options={[1, 2, 3, 4, 5].map((value) => ({ value, label: `${value} 星` }))} /></Form.Item></Col>
            <Col xs={12} md={4}><Form.Item><Button type="primary" htmlType="submit" block>筛选</Button></Form.Item></Col>
          </Row>
        </Form>
      </Card>
      {error && <Alert type="error" showIcon message="题库加载失败" description={error} />}
      <Card className="table-card">
        <Table
          rowKey="id"
          columns={columns}
          dataSource={data?.items || []}
          loading={loading}
          pagination={pagination}
          locale={{ emptyText: <Empty description="没有符合条件的题目" /> }}
          scroll={{ x: 1850 }}
        />
      </Card>
    </Space>
  )
}
