import { Alert, Button, Card, Select, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { apiGet, queryString } from '../api/client'
import type { AssignmentGradingQueue, GradingQueueItem, GradingStatus } from '../types/submission'

const statusLabels: Record<GradingStatus, string> = {
  unsubmitted: '未批改', needs_review: '需人工处理', completed: '已完成',
}

export function AssignmentGradingPage() {
  const { assignmentId } = useParams()
  const [searchParams, setSearchParams] = useSearchParams()
  const [data, setData] = useState<AssignmentGradingQueue | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(50)
  const [reload, setReload] = useState(0)
  const requestedStatus = searchParams.get('status')
  const status = requestedStatus && Object.hasOwn(statusLabels, requestedStatus) ? requestedStatus as GradingStatus : undefined
  const classId = data?.class_id ?? searchParams.get('class_id') ?? undefined

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true); setError(null); setData(null)
    apiGet<AssignmentGradingQueue>(`/grading/assignments/${assignmentId}${queryString({ status, offset: (page - 1) * pageSize, limit: pageSize })}`, controller.signal)
      .then(value => { if (!controller.signal.aborted) setData(value) })
      .catch(reason => { if (!controller.signal.aborted) setError((reason as Error).message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [assignmentId, status, page, pageSize, reload])

  const columns: ColumnsType<GradingQueueItem> = [
    { title: '学生', render: (_, row) => `${row.student_code} · ${row.student_name}` },
    { title: '版本', width: 80, render: (_, row) => `v${row.version_no}` },
    { title: '实例码', dataIndex: 'instance_code', width: 150 },
    { title: '题量', dataIndex: 'item_count', width: 70 },
    { title: '批改状态', width: 130, render: (_, row) => <Tag color={row.grading_status === 'completed' ? 'green' : row.grading_status === 'needs_review' ? 'orange' : 'blue'}>{statusLabels[row.grading_status]}{row.needs_review_count ? ` ${row.needs_review_count}` : ''}</Tag> },
    { title: '试卷状态', width: 100, render: (_, row) => <Tag color={row.is_active ? 'green' : 'default'}>{row.is_active ? '有效' : '历史版本'}</Tag> },
    { title: '操作', width: 220, render: (_, row) => <Space wrap>
      {row.is_active && row.grading_status === 'unsubmitted' && <Link to={`/assignments/${row.assignment_id}/answer-uploads?paper_instance_id=${row.paper_instance_id}`}>上传并批改</Link>}
      <Link to={`/paper-instances/${row.paper_instance_id}/grading`}>{row.grading_status === 'unsubmitted' ? '查看作业' : '查看与人工批改'}</Link>
    </Space> },
  ]
  return <Space direction="vertical" size="large" className="page-stack grading-workspace">
    <Link to={`/grading${queryString({ class_id: classId })}`}>返回作业批次列表</Link>
    {error && <Alert type="error" showIcon message="加载失败" description={error} action={<Button onClick={() => setReload(value => value + 1)}>重试</Button>} />}
    <div className="student-heading">
      <div><Typography.Title level={2}>{data ? `${data.assignment_title} · 学生批改` : '本批学生批改'}</Typography.Title>
        <Typography.Text type="secondary">{data?.class_name ? `${data.class_name} · ` : ''}查看本批全部学生作业，已有结果可直接人工判定对错。</Typography.Text></div>
      <Space wrap>
        <Link to={`/assignments/${assignmentId}/answer-uploads`}><Button type="primary">批量录入答案</Button></Link>
        <Select aria-label="学生批改状态" allowClear placeholder="全部状态" value={status} onChange={value => {
          setPage(1); setSearchParams({ ...(classId ? { class_id: classId } : {}), ...(value ? { status: value } : {}) }, { replace: true })
        }} options={Object.entries(statusLabels).map(([value, label]) => ({ value, label }))} style={{ width: 150 }} />
      </Space>
    </div>
    <Card className="table-card"><Table rowKey="paper_instance_id" loading={loading} columns={columns} dataSource={data?.items ?? []}
      locale={{ emptyText: '本批暂无符合条件的学生试卷' }} pagination={{
        current: page, pageSize, total: data?.total ?? 0, showSizeChanger: true,
        pageSizeOptions: [20, 50, 100, 200], showTotal: total => `共 ${total} 份试卷`,
      }} onChange={pagination => { setPage(pagination.current ?? 1); setPageSize(pagination.pageSize ?? 50) }} scroll={{ x: 900 }} /></Card>
  </Space>
}
