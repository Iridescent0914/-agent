import { Alert, Button, Card, Select, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { apiGet, queryString } from '../api/client'
import type { ClassSummary } from '../types'
import type { GradingAssignmentItem, GradingAssignmentQueue } from '../types/submission'

const statusOptions = [
  { value: 'unsubmitted', label: '含未批改' },
  { value: 'needs_review', label: '含需人工处理' },
  { value: 'completed', label: '全部完成' },
]

export function GradingQueuePage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [classes, setClasses] = useState<ClassSummary[]>([])
  const [classesLoading, setClassesLoading] = useState(true)
  const [classesError, setClassesError] = useState<string | null>(null)
  const [data, setData] = useState<GradingAssignmentQueue>({ items: [], total: 0 })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [reload, setReload] = useState(0)
  const requestedStatus = searchParams.get('status')
  const status = statusOptions.some(item => item.value === requestedStatus) ? requestedStatus! : undefined
  const selectedClass = classes.find(item => item.id === searchParams.get('class_id'))
    ?? classes.find(item => item.student_count > 0) ?? classes[0]
  const classId = selectedClass?.id

  useEffect(() => {
    const controller = new AbortController()
    setClassesLoading(true); setClassesError(null)
    apiGet<ClassSummary[]>('/classes', controller.signal)
      .then(items => { if (!controller.signal.aborted) setClasses(items) })
      .catch(reason => { if (!controller.signal.aborted) setClassesError((reason as Error).message) })
      .finally(() => { if (!controller.signal.aborted) setClassesLoading(false) })
    return () => controller.abort()
  }, [reload])

  useEffect(() => {
    if (!classId || searchParams.get('class_id') === classId) return
    const next = new URLSearchParams(searchParams)
    next.set('class_id', classId)
    setSearchParams(next, { replace: true })
  }, [classId, searchParams, setSearchParams])

  useEffect(() => {
    if (!classId || classesLoading || classesError) { setData({ items: [], total: 0 }); setLoading(false); return }
    const controller = new AbortController()
    setLoading(true); setError(null); setData({ items: [], total: 0 })
    apiGet<GradingAssignmentQueue>(`/grading/assignments${queryString({
      class_id: classId, status, offset: (page - 1) * pageSize, limit: pageSize,
    })}`, controller.signal)
      .then(value => { if (!controller.signal.aborted) setData(value) })
      .catch(reason => { if (!controller.signal.aborted) setError((reason as Error).message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [classId, classesLoading, classesError, status, page, pageSize, reload])

  const columns: ColumnsType<GradingAssignmentItem> = [
    { title: '本批作业', render: (_, row) => <Link to={`/grading/assignments/${row.assignment_id}${queryString({ class_id: classId })}`}>{row.assignment_title}</Link> },
    { title: '班级', dataIndex: 'class_name', width: 150, render: value => value || '未设置' },
    { title: '学生人数', dataIndex: 'student_count', width: 90 },
    { title: '试卷份数', width: 130, render: (_, row) => <Space direction="vertical" size={0}>
      <span>{row.paper_count} 份</span>{row.history_count > 0 && <Typography.Text type="secondary">含历史版本 {row.history_count} 份</Typography.Text>}
    </Space> },
    { title: '批改情况', width: 260, render: (_, row) => <Space wrap size="small">
      <Tag color="green">已完成 {row.completed_count}</Tag>
      {row.unsubmitted_count > 0 && <Tag color="blue">未批改 {row.unsubmitted_count}</Tag>}
      {row.needs_review_count > 0 && <Tag color="orange">需人工处理 {row.needs_review_count}</Tag>}
    </Space> },
    { title: '操作', width: 220, render: (_, row) => <Space wrap>
      <Link to={`/grading/assignments/${row.assignment_id}${queryString({ class_id: classId })}`}>查看批改</Link>
      <Link to={`/assignments/${row.assignment_id}/answer-uploads`}>批量录入答案</Link>
    </Space> },
  ]
  return <Space direction="vertical" size="large" className="page-stack grading-workspace">
    {(classesError || error) && <Alert type="error" showIcon message="加载失败" description={classesError || error} action={<Button onClick={() => setReload(value => value + 1)}>重试</Button>} />}
    <div className="student-heading">
      <div><Typography.Title level={2}>作业批改</Typography.Title><Typography.Text type="secondary">每批作业一个入口，进入后查看本批学生的批改情况；批量录入答案可上传全班答题卡并自动批改。</Typography.Text></div>
      <Space wrap>
        <Select aria-label="班级" loading={classesLoading} placeholder="请选择班级" value={classId}
          onChange={value => { setPage(1); setSearchParams({ class_id: value, ...(status ? { status } : {}) }, { replace: true }) }}
          options={classes.map(item => ({ value: item.id, label: `${item.name}（${item.student_count}人）` }))} style={{ width: 220 }} />
        <Select aria-label="批次状态" allowClear placeholder="全部状态" value={status}
          onChange={value => { setPage(1); setSearchParams({ ...(classId ? { class_id: classId } : {}), ...(value ? { status: value } : {}) }, { replace: true }) }}
          options={statusOptions} style={{ width: 170 }} />
      </Space>
    </div>
    <Card className="table-card"><Table rowKey="assignment_id" loading={loading || classesLoading} columns={columns} dataSource={data.items}
      locale={{ emptyText: '当前班级暂无符合条件的已发布作业' }} pagination={{
        current: page, pageSize, total: data.total, showSizeChanger: true,
        pageSizeOptions: [20, 50, 100, 200], showTotal: total => `共 ${total} 批作业`,
      }} onChange={pagination => { setPage(pagination.current ?? 1); setPageSize(pagination.pageSize ?? 20) }} scroll={{ x: 1050 }} /></Card>
  </Space>
}
