import { ArrowLeftOutlined, DeleteOutlined, RedoOutlined, ReloadOutlined, StopOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Modal, Space, Table, Tag, Typography, message } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { apiDelete, apiGet, apiPost, downloadAssignment } from '../api/client'
import { printFilename } from '../utils/printFilename'
import type { Page } from '../types'
import type { AssignmentDetail, PaperSummary } from '../types/assignment'

export function AssignmentDetailPage() {
  const { assignmentId } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState<AssignmentDetail | null>(null)
  const [paperData, setPaperData] = useState<Page<PaperSummary> | null>(null)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(50)
  const [selected, setSelected] = useState<string[]>([])
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [preparingPublish, setPreparingPublish] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState<string | null>(null)
  const exportReady = !!data && data.student_count > 0 && data.draft_count === 0 && data.published_count === data.student_count
  async function exportAll() {
    if (!assignmentId || !data || exporting) return
    setExporting(true); setExportError(null)
    try {
      await downloadAssignment(assignmentId, `${printFilename(data.title, '全部学生')}.zip`)
      message.success('全部学生作业已导出')
    } catch (reason) { setExportError((reason as Error).message) }
    finally { setExporting(false) }
  }
  const load = () => {
    if (!assignmentId) return
    setLoading(true); setError(null)
    Promise.all([
      apiGet<AssignmentDetail>(`/assignments/${assignmentId}?include_papers=false`),
      apiGet<Page<PaperSummary>>(`/assignments/${assignmentId}/papers?page=${page}&page_size=${pageSize}`),
    ])
      .then(([value, papers]) => { setData(value); setPaperData(papers); setSelected([]) })
      .catch((reason) => setError((reason as Error).message)).finally(() => setLoading(false))
  }
  useEffect(load, [assignmentId, page, pageSize])
  const publishPapers = (targets: PaperSummary[], wholeAssignment = false) => {
    if (!assignmentId || !data || !targets.length) return
    const hasShortfall = targets.some((paper) => paper.item_count < (paper.requested_count ?? paper.item_count))
    Modal.confirm({
      title: wholeAssignment ? '一键发布作业？' : `发布 ${targets.length} 份试卷？`,
      content: `${wholeAssignment ? `将发布本次作业全部 ${targets.length} 份学生草稿。` : ''}${hasShortfall ? '包含题量不足或教师删题的试卷，本次将记录教师确认。' : '发布后题目与判分快照不可修改。'}`,
      okText: '确认发布', cancelText: '取消',
      onOk: async () => {
        setLoading(true)
        try {
          await apiPost<AssignmentDetail>(`/assignments/${assignmentId}/publish`, {
            papers: targets.map((paper) => ({
              paper_instance_id: paper.id, expected_edit_revision: paper.edit_revision,
              acknowledge_shortfall: paper.item_count < (paper.requested_count ?? paper.item_count),
              acknowledgement_reason: paper.item_count < (paper.requested_count ?? paper.item_count) ? '教师在批量发布时确认当前题量' : null,
            })),
          })
          setSelected([]); message.success(wholeAssignment ? '作业已发布' : '发布成功'); load()
        } catch (reason) { setError((reason as Error).message) }
        finally { setLoading(false) }
      },
    })
  }
  const publishSelected = () => {
    publishPapers((paperData?.items ?? []).filter((paper) => selected.includes(paper.id)))
  }
  const publishAll = async () => {
    if (!assignmentId || !data || loading || preparingPublish) return
    setPreparingPublish(true); setError(null)
    try {
      // This existing endpoint returns every summary, including off-screen
      // drafts and their edit revisions. Never build this list from table rows.
      const latest = await apiGet<AssignmentDetail>(`/assignments/${assignmentId}?include_papers=true`)
      const drafts = latest.papers.filter(paper => paper.status === 'draft')
      if (!drafts.length) { message.info('本次作业没有待发布的草稿'); load(); return }
      if (drafts.length !== latest.draft_count) throw new Error('草稿列表已变化，请刷新后重新发布')
      if (drafts.length > 2000) throw new Error('待发布草稿超过一次发布上限，请分批发布')
      const empty = drafts.filter(paper => paper.item_count === 0)
      if (empty.length) {
        throw new Error(`存在空白草稿（${empty.slice(0, 5).map(paper => paper.student_code).join('、')}${empty.length > 5 ? '等' : ''}），请先补全或删除后再一键发布`)
      }
      publishPapers(drafts, true)
    } catch (reason) { setError((reason as Error).message) }
    finally { setPreparingPublish(false) }
  }
  const deleteAssignment = () => {
    if (!assignmentId || !data) return
    Modal.confirm({
      title: `删除作业“${data.title}”？`,
      content: '该作业没有任何试卷，删除后无法恢复。',
      okText: '确认删除', cancelText: '取消', okButtonProps: { danger: true },
      onOk: async () => {
        setLoading(true); setError(null)
        try {
          await apiDelete(`/assignments/${assignmentId}`)
          message.success('作业已删除')
          navigate('/assignments')
        } catch (reason) {
          setError((reason as Error).message); setLoading(false)
        }
      },
    })
  }
  const deleteDraft = (paper: PaperSummary) => {
    Modal.confirm({
      title: `删除 ${paper.student_name} 的 v${paper.version_no} 草稿？`,
      content: '草稿及其中题目将被永久删除，已发布版本不受影响。',
      okText: '删除草稿', cancelText: '取消', okButtonProps: { danger: true },
      onOk: async () => {
        setLoading(true); setError(null)
        try {
          await apiDelete<{ deleted_id: string }>(`/paper-instances/${paper.id}`, {
            expected_edit_revision: paper.edit_revision,
          })
          message.success('草稿已删除')
          load()
        } catch (reason) {
          setError((reason as Error).message); setLoading(false)
        }
      },
    })
  }
  const withdrawPaper = (paper: PaperSummary) => {
    Modal.confirm({
      title: `撤回 ${paper.student_name} 的 v${paper.version_no} 试卷？`,
      content: '撤回后实例码仍可查询历史，但该版本不再作为有效发布版本。',
      okText: '确认撤回', cancelText: '取消', okButtonProps: { danger: true },
      onOk: async () => {
        setLoading(true); setError(null)
        try {
          await apiPost(`/paper-instances/${paper.id}/withdraw`, {
            expected_edit_revision: paper.edit_revision,
            reason: '教师从作业详情页主动撤回已发布试卷',
          })
          message.success('已发布试卷已撤回')
          load()
        } catch (reason) {
          setError((reason as Error).message); setLoading(false)
        }
      },
    })
  }
  const republishPaper = (paper: PaperSummary) => {
    Modal.confirm({
      title: `重新发布 ${paper.student_name} 的 v${paper.version_no} 试卷？`,
      content: '试卷内容和原实例码保持不变，重新发布后恢复为当前有效版本。',
      okText: '确认重新发布', cancelText: '取消',
      onOk: async () => {
        setLoading(true); setError(null)
        try {
          await apiPost(`/paper-instances/${paper.id}/republish`, {
            expected_edit_revision: paper.edit_revision,
          })
          message.success('试卷已重新发布')
          load()
        } catch (reason) {
          setError((reason as Error).message); setLoading(false)
        }
      },
    })
  }
  const columns: ColumnsType<PaperSummary> = [
    { title: '学生', render: (_, row) => `${row.student_code} · ${row.student_name}` },
    { title: '版本', dataIndex: 'version_no', width: 80, render: (value) => `v${value}` },
    { title: '状态', width: 120, render: (_, row) => <Tag color={row.status === 'draft' ? 'gold' : row.is_active ? 'green' : 'red'}>{row.status === 'draft' ? '草稿' : row.is_active ? '有效发布' : row.invalidation_type === 'superseded' ? '已被更新' : row.invalidation_type === 'withdrawn' ? '已撤回' : '已失效'}</Tag> },
    { title: '题量', width: 110, render: (_, row) => `${row.item_count} / ${row.requested_count ?? row.item_count}` },
    { title: '实例码', dataIndex: 'instance_code', width: 160, render: (value) => value || '—' },
    {
      title: '操作', width: 330, fixed: 'right',
      render: (_, row) => <Space>
        <Link to={`/paper-instances/${row.id}`}>{row.status === 'draft' ? '编辑' : '查看'}</Link>
        {row.status === 'draft' && <Button type='link' size='small' onClick={() => publishPapers([row])}>发布</Button>}
        {row.status === 'published' && <Link to={`/paper-instances/${row.id}/grading`}>批改</Link>}
        {row.status === 'draft' && <Button type='link' danger size='small' icon={<DeleteOutlined />} onClick={() => deleteDraft(row)}>删除草稿</Button>}
        {row.status === 'published' && row.is_active && (row.can_withdraw !== false
          ? <Button type='link' danger size='small' icon={<StopOutlined />} onClick={() => withdrawPaper(row)}>撤回</Button>
          : <Button type='link' danger size='small' icon={<StopOutlined />} disabled title={row.withdraw_block_reason ?? undefined}>已批改，不能撤回</Button>)}
        {row.status === 'published' && row.invalidation_type === 'withdrawn' && <Button type='link' size='small' icon={<RedoOutlined />} onClick={() => republishPaper(row)}>重新发布</Button>}
      </Space>,
    },
  ]
  return <Space direction="vertical" size="large" className="page-stack assignment-workspace">
    <div><Button type="link" icon={<ArrowLeftOutlined />}><Link to="/assignments">返回作业列表</Link></Button></div>
    {error && <Alert type="error" showIcon message="操作失败" description={error} />}
    {exportError && <Alert type="error" showIcon message="作业导出失败" description={exportError} />}
    {exporting && <Alert type="info" showIcon message="正在生成全部学生的 PDF 并打包，请保持页面打开。学生较多时可能需要几分钟。" />}
    <div className="student-heading">
      <div><Typography.Title level={2}>{data?.title ?? '作业详情'}</Typography.Title><Typography.Text type="secondary">{data?.class_name ? `${data.class_name} · ` : ''}草稿可直接发布或编辑；发布后保留审计快照</Typography.Text></div>
      <Space wrap>
        <Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>
        {!!data?.published_count && <Button onClick={() => navigate(`/assignments/${assignmentId}/answer-uploads`)}>批量上传答题卡</Button>}
        <Button loading={exporting} disabled={!exportReady || loading} onClick={exportAll}
          title={exportReady ? '下载全部学生的题目及答题卡，每位学生一份 PDF' : '请先确认并发布所有学生的试卷'}>一键导出作业</Button>
        {paperData?.total === 0 && <Button danger icon={<DeleteOutlined />} onClick={deleteAssignment}>删除空作业</Button>}
        <Button type="primary" loading={preparingPublish} disabled={loading || !data?.draft_count} onClick={publishAll}>一键发布作业</Button>
        <Button disabled={loading || preparingPublish || !selected.length} onClick={publishSelected}>发布所选草稿</Button>
      </Space>
    </div>
    {data?.assignment_type === 'weekly_summary' && paperData?.total === 0 && <Alert
      type="info"
      showIcon
      message="本次没有需要生成周总结的学生"
      description="所选来源作业中，没有学生出现历史回顾再次答错的情况，因此暂无标“否”的知识点，也不会生成空白学生试卷。"
    />}
    <Card className="table-card">
      <Table rowKey="id" loading={loading} columns={columns} dataSource={paperData?.items ?? []} pagination={{
        current: page, pageSize, total: paperData?.total ?? 0, showSizeChanger: true,
        pageSizeOptions: [20, 50, 100, 200], showTotal: (total) => `共 ${total} 份试卷`,
      }} onChange={(pagination) => {
        setPage(pagination.current ?? 1); setPageSize(pagination.pageSize ?? 50)
      }} scroll={{ x: 820 }}
        rowSelection={{ preserveSelectedRowKeys: true, selectedRowKeys: selected, onChange: (keys) => setSelected(keys.map(String)), getCheckboxProps: (row) => ({ disabled: row.status !== 'draft' }) }} />
    </Card>
  </Space>
}
