import { BarChartOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Empty, Form, Input, Modal, Progress, Select, Space, Table, Tag, Typography, message } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, queryString } from '../api/client'
import type { ClassSummary, Page, StudentCreateRequest, StudentDetail, StudentSummary } from '../types'

export function StudentListPage() {
  const [form] = Form.useForm<StudentCreateRequest>()
  const [data, setData] = useState<Page<StudentSummary> | null>(null)
  const [classes, setClasses] = useState<ClassSummary[]>([])
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [creating, setCreating] = useState(false)
  const [createOpen, setCreateOpen] = useState(false)
  const [selectedClassId, setSelectedClassId] = useState<string>('all')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [keyword, setKeyword] = useState('')

  const load = () => {
    setLoading(true); setError(null)
    apiGet<Page<StudentSummary>>(`/students${queryString({
      page,
      page_size: pageSize,
      class_id: selectedClassId === 'all' ? undefined : selectedClassId,
      keyword,
    })}`)
      .then(setData)
      .catch((reason: Error) => setError(reason.message))
      .finally(() => setLoading(false))
  }
  useEffect(() => {
    apiGet<ClassSummary[]>('/classes').then(setClasses)
      .catch((reason: Error) => setError(reason.message))
  }, [])
  useEffect(load, [selectedClassId, page, pageSize, keyword])

  async function createStudent() {
    const values = await form.validateFields()
    setCreating(true); setError(null)
    try {
      await apiPost<StudentDetail>('/students', values)
      message.success('学生已添加')
      setCreateOpen(false)
      form.resetFields()
      load()
    } catch (reason) {
      setError((reason as Error).message)
    } finally {
      setCreating(false)
    }
  }

  function deleteStudent(student: StudentSummary) {
    Modal.confirm({
      title: `删除学生 ${student.display_name}（${student.student_code}）？`,
      content: '学生将退出学生列表和后续组卷；历史试卷、作答和画像证据会保留。',
      okText: '确认删除', cancelText: '取消', okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await apiDelete(`/students/${student.id}`, { operator_name: '任课教师' })
          message.success('学生已删除')
          load()
        } catch (reason) {
          setError((reason as Error).message)
        }
      },
    })
  }

  const columns: ColumnsType<StudentSummary> = [
    { title: '编号', dataIndex: 'student_code', width: 100, render: (_, row) => <Link to={`/students/${row.id}`}>{row.student_code}</Link> },
    { title: '学生姓名', dataIndex: 'display_name', width: 130 },
    { title: '班级', dataIndex: 'class_name' },
    { title: '有效确认作答', dataIndex: 'attempt_count', width: 100, render: (value) => `${value} 次` },
    {
      title: '有效确认正确率',
      width: 240,
      render: (_, row) => {
        const percent = row.attempt_count ? Math.round((row.correct_count / row.attempt_count) * 100) : 0
        return row.attempt_count ? <Progress percent={percent} size="small" /> : <Typography.Text type="secondary">未评估</Typography.Text>
      },
    },
    { title: '待复核', dataIndex: 'pending_review_count', width: 90 },
    { title: '历史记录', dataIndex: 'total_attempt_count', width: 100 },
    { title: '数据类型', width: 110, render: (_, row) => row.is_demo ? <Tag color='purple'>演示数据</Tag> : <Tag color='blue'>教师添加</Tag> },
    {
      title: '操作',
      key: 'action',
      width: 340,
      fixed: 'right',
      render: (_, row) => <Space>
        <Link to={`/students/${row.id}`}>
          <Button type='primary' icon={<BarChartOutlined />}>查看学生画像</Button>
        </Link>
        <Button danger type='text' icon={<DeleteOutlined />} onClick={() => deleteStudent(row)}>删除</Button>
      </Space>,
    },
  ]

  return (
    <Space direction="vertical" size="large" className="page-stack student-list-workspace">
      <div className='student-heading'>
        <div>
          <Typography.Title level={2}>学生管理</Typography.Title>
          <Typography.Text type='secondary'>新增或删除学生；删除不会破坏历史试卷和作答证据。</Typography.Text>
        </div>
        <Space wrap>
          <Input.Search
            aria-label="搜索学生"
            allowClear
            placeholder="搜索编号或姓名"
            onSearch={(value) => { setPage(1); setKeyword(value.trim()) }}
            style={{ width: 210 }}
          />
          <Select
            aria-label="按班级筛选学生"
            value={selectedClassId}
            onChange={(value) => { setPage(1); setSelectedClassId(value) }}
            style={{ width: 220 }}
            options={[
              { value: 'all', label: '全部班级' },
              ...classes.map((item) => ({ value: item.id, label: `${item.name}（${item.student_count}人）` })),
            ]}
          />
          <Link to="/classes"><Button>管理班级</Button></Link>
          <Button type='primary' icon={<PlusOutlined />} disabled={!classes.length} onClick={() => setCreateOpen(true)}>添加学生</Button>
        </Space>
      </div>
      {error && <Alert type="error" showIcon message="学生数据加载失败" description={error} />}
      <Card className="table-card">
        <Table
          rowKey="id"
          columns={columns}
          scroll={{ x: 1100 }}
          dataSource={data?.items || []}
          loading={loading}
          pagination={{
            current: page,
            pageSize,
            total: data?.total || 0,
            showSizeChanger: true,
            showTotal: (total) => `共 ${total} 名学生`,
          }}
          onChange={(pagination) => {
            setPage(pagination.current || 1)
            setPageSize(pagination.pageSize || 20)
          }}
          locale={{ emptyText: <Empty description="暂无学生" /> }}
        />
      </Card>
      <Modal
        title='添加学生'
        open={createOpen}
        okText='确认添加'
        cancelText='取消'
        confirmLoading={creating}
        onOk={() => void createStudent()}
        onCancel={() => { setCreateOpen(false); form.resetFields() }}
        destroyOnClose
      >
        <Form form={form} layout='vertical'>
          <Form.Item
            name='student_code'
            label='学生编号'
            rules={[
              { required: true, whitespace: true },
              { pattern: /^[A-Za-z0-9._-]+$/, message: '仅支持字母、数字、点、下划线和短横线' },
            ]}
          >
            <Input maxLength={32} placeholder='例如：S006' />
          </Form.Item>
          <Form.Item name='display_name' label='学生姓名' rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={80} />
          </Form.Item>
          <Form.Item name='class_id' label='班级' rules={[{ required: true, message: '请选择班级' }]}>
            <Select
              showSearch
              optionFilterProp="label"
              placeholder="请选择已创建的班级"
              options={classes.map((item) => ({
                value: item.id,
                label: `${item.name}（${item.school_year}）`,
              }))}
            />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  )
}
