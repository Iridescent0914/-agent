import { ArrowLeftOutlined, CheckOutlined, CloseOutlined, HistoryOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Descriptions, Drawer, Image, Modal, Space, Statistic, Tag, Typography, message } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { apiGet, apiPatch, apiPost, apiUrl } from '../api/client'
import { AnswerView } from '../components/AnswerView'
import { RichQuestionText } from '../components/RichQuestionText'
import { AdoptedEquivalenceReview } from '../components/AdoptedEquivalenceReview'
import { PaperAccuracyComparison } from '../components/PaperAccuracyComparison'
import type { AttemptResult, AttemptRevision, SubmissionDetail } from '../types/submission'
import { answerMatchTypeLabel } from '../utils/gradingLabels'
import { notifyGradingProgress } from '../utils/gradingProgress'

function automaticGrading(attempt: AttemptResult) {
  return !attempt.grading_details.recognition_issues && (attempt.grading_details.recognition_accepted_automatically === true || !!attempt.grading_details.automatic_grading_pending)
}

function gradeTag(attempt: AttemptResult, processing: boolean) {
  if (attempt.grade_status === 'needs_review') return <Tag color="orange">{processing ? '模型处理中，可人工判分' : '需人工判分'}</Tag>
  return attempt.is_correct ? <Tag color="green">正确</Tag> : <Tag color="red">错误</Tag>
}

function gradeSource(attempt: AttemptResult, processing: boolean) {
  if (attempt.grade_status === 'teacher_confirmed') return '教师已判分'
  if (attempt.grading_details.recognition_issues) return '提取未完成，请人工判定对错'
  if (attempt.grade_status === 'needs_review') return processing ? '模型处理中，可直接人工判分' : '需人工判分'
  const review = attempt.grading_details.equivalence_review as { adoption_mode?: string } | undefined
  return review?.adoption_mode === 'automatic' ? '模型自动批改' : '规则自动确认'
}

function recognitionIssueText(attempt: AttemptResult) {
  const units = attempt.grading_details.recognition_issues as Array<{ page_no?: number; subquestion_no?: number; blank_no?: number; recognition_status?: string; issue_code?: string }>
  const reasons: Record<string, string> = { ambiguous: '涂改答案无法辨认', illegible: '字迹无法辨认', missing: '答题页或作答区域缺失' }
  return units.map(unit => {
    const reason = unit.issue_code === 'PAGE_IDENTITY_MISMATCH' ? '本页编号识别未通过，暂未采用该页答案'
      : unit.issue_code ? '本页提取未完成，暂未取得本空的识别结果'
        : reasons[unit.recognition_status ?? ''] ?? '未能提取'
    return `第 ${unit.page_no ?? '?'} 页 · 第 ${unit.subquestion_no ?? '?'} 小题第 ${unit.blank_no ?? '?'} 空：${reason}`
  }).join('；')
}

export function PaperGradingPage() {
  const { paperInstanceId } = useParams()
  const [data, setData] = useState<SubmissionDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [revisions, setRevisions] = useState<AttemptRevision[] | null>(null)
  const [savingId, setSavingId] = useState<string | null>(null)
  const [regrading, setRegrading] = useState(false)
  const reviewBusy = useRef(false)
  const manualOperations = useRef(new Map<string, { operation_id: string; is_correct: boolean }>())
  const modelPending = ['queued', 'extracting', 'equivalence'].includes(data?.grading_workflow?.status ?? '')
  const processingItems = new Set(data?.grading_workflow?.processing_item_ids ?? [])
  const automaticSubmission = !!data?.items.some(item => item.attempt && automaticGrading(item.attempt))
  const load = () => {
    if (!paperInstanceId) return
    apiGet<SubmissionDetail>(`/paper-instances/${paperInstanceId}/submission`)
      .then(value => { setData(value); setError(null) }).catch(reason => setError((reason as Error).message))
  }
  useEffect(() => {
    const controller = new AbortController()
    apiGet<SubmissionDetail>(`/paper-instances/${paperInstanceId}/submission`, controller.signal)
      .then(value => { if (!controller.signal.aborted) setData(value) })
      .catch(reason => { if (!controller.signal.aborted) setError((reason as Error).message) })
    return () => controller.abort()
  }, [paperInstanceId])
  useEffect(() => {
    if (!modelPending || !paperInstanceId) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let failures = 0
    const poll = async () => {
      try {
        const value = await apiGet<SubmissionDetail>(`/paper-instances/${paperInstanceId}/submission`, controller.signal)
        if (controller.signal.aborted) return
        if (!reviewBusy.current) setData(value)
        failures = 0
        if (!['queued', 'extracting', 'equivalence'].includes(value.grading_workflow?.status ?? '')) return
      } catch { if (controller.signal.aborted || ++failures >= 3) return }
      timer = setTimeout(poll, 3000)
    }
    timer = setTimeout(poll, 3000)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [modelPending, paperInstanceId])
  const review = async (attempt: AttemptResult, isCorrect: boolean) => {
    if (reviewBusy.current) return
    reviewBusy.current = true; setSavingId(attempt.id); setError(null)
    try {
      const value = await apiPatch<SubmissionDetail>(`/attempts/${attempt.id}/review`, {
        action: 'confirm', expected_revision_no: attempt.revision_no, is_correct: isCorrect,
        reason: `教师人工判为${isCorrect ? '正确' : '错误'}`, actor: 'demo_teacher',
      })
      setData(value); notifyGradingProgress(value.assignment_id)
      message.success(value.unchanged ? '当前判定未变化' : '人工判定已保存，画像已重算')
    } catch (reason) { setError((reason as Error).message) }
    finally { reviewBusy.current = false; setSavingId(null) }
  }
  const manualVerdict = async (itemId: string, isCorrect: boolean) => {
    if (reviewBusy.current || !paperInstanceId) return
    reviewBusy.current = true; setSavingId(itemId); setError(null)
    const previous = manualOperations.current.get(itemId)
    const request = previous?.is_correct === isCorrect ? previous : { operation_id: crypto.randomUUID(), is_correct: isCorrect }
    manualOperations.current.set(itemId, request)
    try {
      const value = await apiPost<SubmissionDetail>(`/paper-instances/${paperInstanceId}/items/${itemId}/verdict`, request)
      setData(value); manualOperations.current.delete(itemId); notifyGradingProgress(value.assignment_id)
      message.success('人工判定已保存，画像已更新')
    } catch (reason) { setError((reason as Error).message) }
    finally { reviewBusy.current = false; setSavingId(null) }
  }
  const regrade = () => {
    if (!data?.submission_id) return
    Modal.confirm({
      title: '使用题库最新标准答案重新评分？',
      content: '重新评分会按最新标准答案重新判分，追加修订记录并重新计算学生画像。',
      okText: '重新评分', cancelText: '取消',
      onOk: async () => {
        setRegrading(true)
        try {
          const value = await apiPost<SubmissionDetail>(`/submissions/${data.submission_id}/regrade`, {
            reason: '题库标准答案重新发布后重新评分', actor: 'demo_teacher',
          })
          setData(value); notifyGradingProgress(value.assignment_id)
        } catch (reason) { setError((reason as Error).message); throw reason }
        finally { setRegrading(false) }
      },
    })
  }
  const showHistory = async (attempt: AttemptResult) => {
    try { setRevisions(await apiGet<AttemptRevision[]>(`/attempts/${attempt.id}/revisions`)) }
    catch (reason) { setError((reason as Error).message) }
  }
  return <Space direction="vertical" size="large" className="page-stack grading-workspace">
    <Button type="link" icon={<ArrowLeftOutlined />}><Link to={data ? `/grading/assignments/${data.assignment_id}` : '/grading'}>{data ? '返回本批学生列表' : '返回批改工作台'}</Link></Button>
    {error && <Alert type="error" showIcon message="操作失败" description={error} action={<Button onClick={load}>刷新</Button>} />}
    {data && <>
      <div className="student-heading"><div>
        <Typography.Title level={2}>{data.student_code} · {data.student_name}</Typography.Title>
        <Typography.Text type="secondary">{data.assignment_title} · v{data.version_no} · {data.instance_code}</Typography.Text>
      </div><Space wrap>
        {data.is_active && !data.submission_id && <Link to={`/assignments/${data.assignment_id}/answer-uploads?paper_instance_id=${paperInstanceId}`}><Button type="primary">上传并批改</Button></Link>}
        {data.submission_id && data.answer_key_update_count > 0 && <Button loading={regrading} onClick={regrade}>重新评分（{data.answer_key_update_count} 题）</Button>}
      </Space></div>
      {!data.submission_id && <Alert type="info" showIcon message={modelPending ? '正在识别并批改' : '尚无自动批改结果'}
        description={modelPending ? '后台处理完成后会自动更新。' : '可上传答题卡自动批改，也可对照答题卡原图或纸卷，在下方直接判定每道题正确或错误；未判定题目保持未知。'} />}
      {data.grading_workflow?.error_message && !modelPending && data.summary.needs_review_count > 0 && <Alert type="warning" showIcon
        message={data.grading_workflow.error_message} description="自动处理已停止，可直接人工判分；已有成绩保留。" />}
      {!data.is_active && <Alert type="warning" showIcon message="历史失效版本" description="保留历史成绩；该版本不参与当前画像，不能重新上传创建作答。" />}
      {data.answer_key_update_count > 0 && <Alert type="warning" showIcon message="题库标准答案已重新发布" description="当前结果仍按原评分标准保留；重新评分后追加修订并更新画像。" />}
      {data.source === 'image' && data.recognition_image_url && <Card title="答题区原图"><Image src={apiUrl(data.recognition_image_url)} /></Card>}
      {!data.answer_transcription && !!data.grading_workflow?.photos?.length && <Card title="人工判分参考答题页">
        <Image.PreviewGroup><Space wrap>{data.grading_workflow.photos.map(photo => <div key={photo.page_no}>
          <Typography.Paragraph>答题页 {photo.page_no}</Typography.Paragraph>
          <Image width={200} src={apiUrl(photo.image_url)} alt={`答题页 ${photo.page_no} 原图`} />
        </div>)}</Space></Image.PreviewGroup>
      </Card>}
      {data.answer_transcription && <Card title="答题页原图与来源"><Space direction="vertical" className="full-width">
        <Typography.Text>{automaticSubmission ? '由系统自动识别并批改。' : '多页答题卡识别记录。'}识别答案只读，发现误判可直接人工判定对错。</Typography.Text>
        <Image.PreviewGroup><Space wrap>{data.answer_transcription.pages.map((p, index) => <div key={`${p.page_no}:${p.image_id ?? index}`}>
          <Typography.Paragraph>答题页 {p.page_no}{p.historical ? ' · 原提交照片' : ''}</Typography.Paragraph>
          {p.image_url ? <Image width={200} src={apiUrl(p.image_url)} alt={`答题页 ${p.page_no} 提交原图`} /> : <Tag>原图已按保留策略清理</Tag>}
        </div>)}</Space></Image.PreviewGroup>
      </Space></Card>}
      {data.source === 'image' && !data.recognition_image_url && !data.answer_transcription && <Alert type="info" showIcon message="答题原图已清理" description="识别结果、评分和修订记录仍保留。" />}
      {data.submission_id && <Card><Space size="large" wrap>
        <Statistic title="题目" value={data.summary.total_count} /><Statistic title="正确" value={data.summary.correct_count} />
        <Statistic title="错误" value={data.summary.incorrect_count} /><Statistic title="未确定" value={data.summary.needs_review_count} />
        <Link to={`/students/${data.student_id}`}>查看最新画像</Link>
      </Space></Card>}
      <PaperAccuracyComparison data={data} />
      {data.items.map(item => <Card key={item.id} title={`第 ${item.order_no} 题 · ${item.question_snapshot.original_qid ?? ''}`} extra={item.attempt && gradeTag(item.attempt, processingItems.has(item.id))}>
        <Space wrap><Tag>{item.knowledge_point_snapshot.name}</Tag><Tag>规则：{answerMatchTypeLabel(item.grading_answer_rule_snapshot.answer_match_type)}</Tag></Space>
        <RichQuestionText text={item.question_snapshot.question_text ?? ''} assets={item.assets} />
        {item.attempt && <Space direction="vertical" className="attempt-result" size="middle">
          {!!item.attempt.grading_details.recognition_issues && <Alert type={item.attempt.grade_status === 'teacher_confirmed' ? 'info' : 'warning'} showIcon
            message={item.attempt.grade_status === 'teacher_confirmed' ? '本题已人工判分，原提取异常保留备查' : '本题提取未完成，请直接人工判定对错'}
            description={recognitionIssueText(item.attempt)} />}
          <AdoptedEquivalenceReview item={item} />
          <Descriptions bordered size="small" column={{ xs: 1, md: 2 }}>
            <Descriptions.Item label="学生原始答案"><AnswerView answer={item.attempt.student_answer} referenceAnswer={item.grading_answer_snapshot} assets={item.assets} /></Descriptions.Item>
            <Descriptions.Item label="当前评分标准答案"><AnswerView answer={item.grading_answer_snapshot} assets={item.assets} /></Descriptions.Item>
            <Descriptions.Item label="当前状态">{gradeSource(item.attempt, processingItems.has(item.id))}</Descriptions.Item>
            <Descriptions.Item label="当前修订">v{item.attempt.revision_no}</Descriptions.Item>
            <Descriptions.Item label="画像证据">{item.attempt.used_in_profile ? '已计入' : item.attempt.exclusion_reason === 'unsupported_profile_question_type' ? '该题型不参与当前画像评分' : data.is_active ? '尚未确定，不计入' : '历史失效版本，不计入'}</Descriptions.Item>
          </Descriptions>
          <Space wrap>
            <Button aria-label="判为正确" type={item.attempt.is_correct === true && item.attempt.grade_status === 'teacher_confirmed' ? 'primary' : 'default'} icon={<CheckOutlined />}
              loading={savingId === item.attempt.id} disabled={savingId !== null || regrading} onClick={() => review(item.attempt!, true)}>判为正确</Button>
            <Button aria-label="判为错误" danger icon={<CloseOutlined />} loading={savingId === item.attempt.id} disabled={savingId !== null || regrading}
              onClick={() => review(item.attempt!, false)}>判为错误</Button>
            <Button icon={<HistoryOutlined />} onClick={() => showHistory(item.attempt!)}>修订历史</Button>
          </Space>
        </Space>}
        {!item.attempt && (data.can_manual_grade ?? data.is_active) && !modelPending && <Space wrap>
          <Button aria-label="判为正确" icon={<CheckOutlined />} disabled={savingId !== null}
            loading={savingId === item.id} onClick={() => manualVerdict(item.id, true)}>判为正确</Button>
          <Button aria-label="判为错误" danger icon={<CloseOutlined />} disabled={savingId !== null}
            loading={savingId === item.id} onClick={() => manualVerdict(item.id, false)}>判为错误</Button>
        </Space>}
      </Card>)}
    </>}
    <Drawer title="判分修订历史" width={720} open={revisions !== null} onClose={() => setRevisions(null)}>
      <Space direction="vertical" className="revision-list">{revisions?.map(revision => <Card key={revision.revision_no} size="small" title={`修订 ${revision.revision_no} · ${revision.operator_type} · ${revision.operator_id ?? '历史记录'}`}>
        <Typography.Paragraph>{revision.reason}</Typography.Paragraph><Typography.Text type="secondary">{new Date(revision.created_at).toLocaleString()}</Typography.Text>
        <details><summary>查看修订后状态</summary><pre className="json-block">{JSON.stringify(revision.after_state, null, 2)}</pre></details>
      </Card>)}</Space>
    </Drawer>
  </Space>
}
