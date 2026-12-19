import { Alert, Button, Card, Checkbox, Collapse, Drawer, Empty, Input, InputNumber, List, Select, Space, Tag, Typography, message } from 'antd'
import { useState } from 'react'
import { ApiError, apiGet, apiPost, apiUrl } from '../api/client'
import type { QuestionAnswerItemInput } from '../types'
import { answerItemFromReference, choiceLabelsInStem, QuestionAnswerItemsEditor } from './QuestionAnswerItemsEditor'
import { RichQuestionText } from './RichQuestionText'
import { privateStorageKey } from '../utils/privateStorage'

export type ImportAutomationState = {
  status: string; step?: string; step_name?: string; estimated_cny?: number; budget_cny?: number
  error_message?: string; steps?: Record<string, string>
  total_steps?: number
}
type Match = { id: string; question_id: string; kind: string; decision: string; original_qid: string
  question_text: string; options?: Array<{ key: string; text: string }>; reference_answer_raw?: string
  evidence: { differences?: string[]; image_relation?: string } }
type Candidate = { id: string; ordinal: number; revision: number; payload: {
  content: { question_text: string; options: Array<{ key: string; text: string }>; asset_ids?: string[] }
  tags?: { question_type?: string; difficulty?: number; exam_point_id?: string; main_kp_code?: string }
  selected_answer_id?: string; answers?: Array<{ answer_id: string; text: string; answer_source: string
    evidence?: Array<{ page?: number; quote?: string }> }>
  teacher_decision?: string; warnings?: string[]
}; answer_structure: { effective: Array<{ subquestion_no: number | null; blank_no: number | null }> } }
type Issue = { key: string; kind: string; summary: string; candidate_item_ids: string[]; fragment_text?: string
  answer_text?: string; model_reason?: string; evidence_quote?: string
  current_item_id?: string; model_suggestion?: string
  source_answer?: { text: string; page_start?: number; original_number?: string; subquestion_number?: string } }
type FinalView = { snapshot: string; items: Candidate[]; issues: Issue[]
  catalog: { items: Array<{ item_id: string; matches: Match[] }> } }
type CatalogPoint = { exam_point_id: string; exam_point_name: string; code: string; name: string
  grade: string; chapter_name: string; section: string; is_default: boolean }
type Draft = { route: 'library_only' | 'direct_pool' | 'skip'; questionText: string; answerText: string
  answerId?: string; sourceIssueKey?: string
  examPointId?: string; questionType?: string; difficulty?: number; matches: Record<string, string>
  issues: string[]; units: QuestionAnswerItemInput[] }
type FinalRequest = { operation_id: string; snapshot: string; items: Array<Record<string, unknown>> }
const typeOptions = [ ['choice', '选择题'], ['fill_blank', '填空题'], ['true_false', '判断题'],
  ['calculation', '计算题'], ['solution', '解答题'] ].map(([value, label]) => ({ value, label }))
const running = (status?: string) => status === 'queued' || status === 'running'
const finalSelectionLimit = 200
const answerSourceNames: Record<string, string> = { source_extracted: '资料提取', model_generated: '模型生成', teacher_entered: '教师录入' }

function sourceAnswerText(issue: Issue) {
  const source = issue.source_answer
  return source?.subquestion_number ? `${source.subquestion_number}：${source.text}` : source?.text || issue.answer_text || ''
}

function referenceUnits(draft: Draft, text: string) {
  return draft.units.map(unit => ({ ...answerItemFromReference(draft.questionType || '', draft.units.length === 1 ? text : ''),
    item_id: unit.item_id, subquestion_no: unit.subquestion_no, blank_no: unit.blank_no }))
}

function readPending(key: string): FinalRequest | null {
  try {
    const raw = localStorage.getItem(key)
    const saved = raw ? JSON.parse(raw) as FinalRequest : null
    if (saved && typeof saved.operation_id === 'string' && typeof saved.snapshot === 'string' && Array.isArray(saved.items)) return saved
  } catch { /* Browser storage is optional; server operation IDs remain authoritative. */ }
  return null
}

function initialDraft(item: Candidate, points: CatalogPoint[], matches: Match[]): Draft {
  const payload = item.payload
  const answer = payload.answers?.find(row => row.answer_id === payload.selected_answer_id)
    || payload.answers?.find(row => row.text?.trim())
  const questionType = payload.tags?.question_type
  const coordinates = item.answer_structure.effective
  const units = coordinates.length <= 1
    ? [{ ...answerItemFromReference(questionType || '', answer?.text || ''), subquestion_no: undefined, blank_no: undefined }]
    : coordinates.map((coordinate, index) => ({ ...answerItemFromReference(questionType || '', ''),
      item_id: `answer-${index + 1}`, subquestion_no: coordinate.subquestion_no ?? undefined,
      blank_no: coordinate.blank_no ?? undefined }))
  return { route: payload.teacher_decision === 'skipped_duplicate' ? 'skip' : 'library_only',
    questionText: payload.content.question_text, answerText: answer?.text || '', answerId: answer?.answer_id, questionType,
    difficulty: payload.tags?.difficulty,
    examPointId: payload.tags?.exam_point_id || points.find(point => point.code === payload.tags?.main_kp_code && point.is_default)?.exam_point_id,
    matches: Object.fromEntries(matches.filter(match => match.decision !== 'pending')
      .map(match => [match.id, match.decision === 'skip_existing' ? 'skip_existing' : 'not_duplicate'])),
    issues: [], units }
}

export function QuestionImportAutomation({ batch, budget, operatorToken, ready, onChange, onAdvanced }: {
  batch: { id: string; source_mode: string; status: string; files_purged_at: string | null
    checkpoint: { automation?: ImportAutomationState } }
  budget: number | null; operatorToken: string; ready: boolean; onChange: () => void; onAdvanced: () => void
}) {
  const storageKey = privateStorageKey(`import-final:${batch.id}`)
  const [busy, setBusy] = useState(false)
  const [open, setOpen] = useState(false)
  const [view, setView] = useState<FinalView | null>(null)
  const [points, setPoints] = useState<CatalogPoint[]>([])
  const [drafts, setDrafts] = useState<Record<string, Draft>>({})
  const [selected, setSelected] = useState<string[]>([])
  const [checked, setChecked] = useState(false)
  const [pending, setPending] = useState<FinalRequest | null>(() => readPending(storageKey))
  const [error, setError] = useState<string | null>(null)
  const state = batch.checkpoint.automation
  const canFinishEmpty = !!view && view.items.every(item => ['skipped_duplicate', 'rejected'].includes(item.payload.teacher_decision || ''))
  const selectable = view?.items.filter(item => !['skipped_duplicate', 'rejected'].includes(item.payload.teacher_decision || '')) || []
  const unassignedAnswers = view?.issues.filter(issue => issue.kind === 'answer' && issue.source_answer) || []

  async function start(resume = false) {
    if (!budget || !operatorToken) { message.warning('请先填写预算阈值和模型任务操作口令'); return }
    setBusy(true)
    try {
      await apiPost(`/question-imports/${batch.id}/automation/${resume ? 'resume' : 'start'}`,
        { budget_cny: budget }, undefined, { 'X-Import-S2-Token': operatorToken })
      message.success('已启动自动全流程，处理完成后统一确认入库')
      onChange()
    } catch (cause) { message.error(cause instanceof Error ? cause.message : '自动流程启动失败') }
    finally { setBusy(false) }
  }

  async function pause() {
    setBusy(true)
    try { await apiPost(`/question-imports/${batch.id}/automation/pause`, {}); onChange() }
    catch (cause) { message.error(cause instanceof Error ? cause.message : '暂停失败') }
    finally { setBusy(false) }
  }

  async function load() {
    setBusy(true); setError(null); setChecked(false)
    try {
      const [result, catalog] = await Promise.all([
        apiPost<FinalView>(`/question-imports/${batch.id}/automation/final-review`, {}),
        apiGet<CatalogPoint[]>('/question-imports/label-catalog'),
      ])
      setView(result); setPoints(catalog)
      setDrafts(Object.fromEntries(result.items.map(item => [item.id, initialDraft(item, catalog,
        result.catalog.items.find(row => row.item_id === item.id)?.matches || [])])))
      setSelected(result.items.filter(item => !['skipped_duplicate', 'rejected'].includes(item.payload.teacher_decision || ''))
        .slice(0, finalSelectionLimit).map(item => item.id))
    } catch (cause) { setError(cause instanceof Error ? cause.message : '统一确认内容加载失败') }
    finally { setBusy(false) }
  }

  function openReview() {
    setOpen(true); setView(null); setPending(null); setChecked(false)
    const saved = readPending(storageKey)
    if (saved) { setPending(saved); return }
    void load()
  }

  function update(id: string, patch: Partial<Draft>) {
    setChecked(false)
    setDrafts(current => ({ ...current, [id]: { ...current[id], ...patch } }))
  }

  async function submit(request: FinalRequest) {
    setBusy(true); setError(null); setPending(request)
    try { localStorage.setItem(storageKey, JSON.stringify(request)) } catch { /* Retain in component state. */ }
    try {
      const result = await apiPost<{ count: number; skipped: number; replayed: boolean }>(
        `/question-imports/${batch.id}/automation/confirm`, request)
      try { localStorage.removeItem(storageKey) } catch { /* Already durable on server. */ }
      setPending(null); setOpen(false)
      message.success(`${result.replayed ? '已找回提交结果' : '已完成统一确认'}：入库 ${result.count} 题，跳过 ${result.skipped || 0} 题`)
      onChange()
    } catch (cause) {
      if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500) {
        try { localStorage.removeItem(storageKey) } catch { /* Nothing committed on a rejected operation. */ }
        setPending(null)
        setError(`${cause.message}。如题目或查重依据已变化，请刷新本工作台重新核对。`)
      } else setError('提交结果尚未确认，请用原操作编号重试，系统会避免重复入库。')
    } finally { setBusy(false) }
  }

  function confirm() {
    if (pending) { void submit(pending); return }
    if (!view || !checked || (!selected.length && !canFinishEmpty)) return
    const items = selected.map(id => {
      const item = view.items.find(row => row.id === id)!
      const draft = drafts[id]
      return { item_id: id, expected_revision: item.revision, route: draft.route,
        question_text: draft.questionText, answer_text: draft.answerText,
        selected_answer_id: draft.sourceIssueKey ? undefined : draft.answerId,
        source_answer_issue_key: draft.route === 'skip' ? undefined : draft.sourceIssueKey,
        exam_point_id: draft.examPointId, question_type: draft.questionType === 'unknown' ? undefined : draft.questionType,
        difficulty: draft.difficulty,
        matches: Object.entries(draft.matches).map(([match_id, decision]) => ({ match_id, decision })),
        acknowledged_issue_keys: draft.issues,
        ...(draft.route === 'direct_pool' ? { answer_review_items: draft.units.map(unit => ({ ...unit,
          subquestion_no: draft.units.length === 1 ? null : unit.subquestion_no,
          blank_no: draft.units.length === 1 ? null : unit.blank_no })) } : {}),
      }
    })
    void submit({ operation_id: crypto.randomUUID(), snapshot: view.snapshot, items })
  }

  if (!['questions_only', 'combined', 'separate'].includes(batch.source_mode)) return null
  const sourceFileLabel = batch.source_mode === 'separate' ? '答案文件' : '原文件'
  const terminal = ['completed', 'completed_with_unassigned', 'ended_partial', 'cancelled'].includes(batch.status)
  return <>
    <Space direction="vertical" size={4}>
      {!state && !terminal && <Button type="primary" loading={busy} disabled={!ready || !!batch.files_purged_at}
        onClick={() => void start()}>自动全流程</Button>}
      {running(state?.status) && !terminal && <>
        <Tag color="processing">自动处理：{state?.step_name || '等待开始'}</Tag>
        <Typography.Text type="secondary">已完成 {Object.keys(state?.steps || {}).length}/{state?.total_steps || (batch.source_mode === 'separate' ? 10 : batch.source_mode === 'combined' ? 9 : 7)} 步 · 估算 ¥{state?.estimated_cny || 0}</Typography.Text>
        <Button size="small" loading={busy} onClick={() => void pause()}>暂停自动流程</Button>
      </>}
      {state?.status === 'paused' && !terminal && <>
        <Typography.Text type="warning">{state.error_message || '自动流程已暂停'}</Typography.Text>
        <Button loading={busy} disabled={!ready || !!batch.files_purged_at} onClick={() => void start(true)}>继续自动流程</Button>
        <Button size="small" onClick={onAdvanced}>查看已处理内容</Button>
      </>}
      {(state?.status === 'ready_for_confirmation' || pending) &&
        <Button type="primary" onClick={openReview}>统一确认入库</Button>}
    </Space>
    <Drawer title="自动全流程 · 最终统一确认" open={open} width="min(1100px, 100vw)"
      onClose={() => setOpen(false)} destroyOnClose extra={<Space>
        {!pending && <Button loading={busy} onClick={() => void load()}>刷新工作台</Button>}
        {!pending && <Button onClick={() => { setOpen(false); onAdvanced() }}>题图与详细校对</Button>}
      </Space>} footer={<Space wrap>
        {!pending && <Checkbox checked={checked} onChange={event => setChecked(event.target.checked)}>
          已核对所选题目的题面、答案、标签及相似题决定
        </Checkbox>}
        <Button type="primary" loading={busy} disabled={!pending && (!checked || (!selected.length && !canFinishEmpty))}
          onClick={confirm}>{pending ? '用原操作编号重试' : canFinishEmpty ? '确认完成批次' : `确认处理所选 ${selected.length} 题`}</Button>
        <Button onClick={() => setOpen(false)}>稍后确认</Button>
      </Space>}>
      <Space direction="vertical" style={{ width: '100%' }}>
        <Alert type="info" showIcon message="自动处理已结束，请统一核对后提交。仅题目入库会保留参考答案；直接入池还需完整的判分答案项。" />
        {pending && <Alert type="warning" showIcon message="上次提交结果尚未确认，请使用原操作编号重试" />}
        {error && <Alert type="error" showIcon message={error} />}
        {view && !pending && <>
          {unassignedAnswers.length > 0 && <Collapse items={[{ key: 'unassigned',
            label: `待关联资料答案 ${unassignedAnswers.length} 条`, children: <Space direction="vertical" style={{ width: '100%' }}>
              <Typography.Paragraph>可在对应题目的“采用答案版本”中认领。未采用的答案保留为待处理证据；自动生成答案与资料答案分别保存。</Typography.Paragraph>
              {unassignedAnswers.map(issue => <Card key={issue.key} size="small" title={issue.summary}>
                <Typography.Text type="secondary">{sourceFileLabel}第 {issue.source_answer?.page_start || '?'} 页</Typography.Text>
                <RichQuestionText text={sourceAnswerText(issue)} assets={[]} />
                {issue.model_reason && <Typography.Paragraph type="secondary">{issue.model_reason}</Typography.Paragraph>}
              </Card>)}
            </Space> }]} />}
          {selectable.length > finalSelectionLimit && <Alert type="info" showIcon
            message="每次最多确认 200 题，已默认选择前 200 题；完成后可继续确认其余题目，无需重跑自动流程。" />}
          <Checkbox checked={selected.length === Math.min(selectable.length, finalSelectionLimit) && selected.length > 0}
            onChange={event => { setChecked(false); setSelected(event.target.checked
              ? selectable.slice(0, finalSelectionLimit).map(item => item.id) : []) }}>
            {selectable.length > finalSelectionLimit ? '选择前 200 题' : '选择全部可处理题目'}
          </Checkbox>
          {view.issues.filter(issue => !issue.candidate_item_ids.length && issue.kind !== 'answer').map(issue =>
            <Alert key={issue.key} type="warning" message={issue.summary} />)}
          <List dataSource={view.items} pagination={{ pageSize: 10, showSizeChanger: false }}
            locale={{ emptyText: <Empty description="没有待入库候选题，可在批次页面完成批次" /> }} renderItem={item => {
              const draft = drafts[item.id]
              const skipped = ['skipped_duplicate', 'rejected'].includes(item.payload.teacher_decision || '')
              const matches = view.catalog.items.find(row => row.item_id === item.id)?.matches || []
              const issues = view.issues.filter(issue => issue.candidate_item_ids.includes(item.id))
              const labels = item.payload.content.options.map(option => option.key)
              return <List.Item key={item.id} style={{ display: 'block' }}>
                <Card size="small" title={<Checkbox checked={selected.includes(item.id)} disabled={skipped}
                  onChange={event => {
                    if (event.target.checked && selected.length >= finalSelectionLimit) {
                      message.warning('每次最多确认 200 题，请先取消部分选择或分次提交'); return
                    }
                    setChecked(false); setSelected(current => event.target.checked
                    ? [...current, item.id] : current.filter(id => id !== item.id)) }}>第 {item.ordinal} 题</Checkbox>}
                  extra={skipped ? <Tag>题库已有，自动跳过</Tag> : <Tag>待统一确认</Tag>}>
                  <RichQuestionText text={draft.questionText} assets={[]} />
                  {item.payload.content.options.map(option => <RichQuestionText key={option.key} text={`${option.key}. ${option.text}`} assets={[]} />)}
                  {item.payload.content.asset_ids?.map(id => <img key={id} alt={`第 ${item.ordinal} 题题图`}
                    style={{ maxWidth: '100%', maxHeight: 240 }} src={apiUrl(`/question-imports/${batch.id}/s3/images/${id}/content`)} />)}
                  {!skipped && <Space direction="vertical" style={{ width: '100%' }}>
                    <Collapse size="small" items={[{ key: 'text', label: '修改题干', children:
                      <Input.TextArea aria-label={`第 ${item.ordinal} 题题干`} value={draft.questionText} rows={3}
                        onChange={event => update(item.id, { questionText: event.target.value })} /> }]} />
                    <Typography.Text strong>参考答案</Typography.Text>
                    {!!(item.payload.answers?.length || unassignedAnswers.length) && <Select
                      aria-label={`第 ${item.ordinal} 题采用答案版本`} style={{ width: '100%' }}
                      showSearch optionFilterProp="label"
                      placeholder="选择采用的答案版本" value={draft.sourceIssueKey ? `source:${draft.sourceIssueKey}` : draft.answerId ? `existing:${draft.answerId}` : undefined}
                      options={[
                        ...(item.payload.answers || []).map(answer => ({ value: `existing:${answer.answer_id}`,
                          label: `${answerSourceNames[answer.answer_source] || answer.answer_source}：${answer.text.slice(0, 60)}` })),
                        ...unassignedAnswers.map(issue => ({ value: `source:${issue.key}`,
                          label: `待关联资料答案 · ${sourceFileLabel}第 ${issue.source_answer?.page_start || '?'} 页：${sourceAnswerText(issue).slice(0, 60)}` })),
                      ]}
                      onChange={value => {
                        if (value.startsWith('source:')) {
                          const key = value.slice(7)
                          if (Object.entries(drafts).some(([id, other]) => id !== item.id && other.sourceIssueKey === key)) {
                            message.warning('同一资料答案只能认领给一道题，请先更改原题的答案选择'); return
                          }
                          const text = sourceAnswerText(unassignedAnswers.find(issue => issue.key === key)!)
                          update(item.id, { sourceIssueKey: key, answerId: undefined, answerText: text, units: referenceUnits(draft, text) })
                        } else {
                          const answer = item.payload.answers!.find(answer => answer.answer_id === value.slice(9))!
                          update(item.id, { sourceIssueKey: undefined, answerId: answer.answer_id,
                            answerText: answer.text, units: referenceUnits(draft, answer.text) })
                        }
                      }} />}
                    {draft.answerId && <Typography.Text type="secondary">来源：{answerSourceNames[item.payload.answers?.find(answer => answer.answer_id === draft.answerId)?.answer_source || ''] || '已有答案'}
                      {item.payload.answers?.find(answer => answer.answer_id === draft.answerId)?.evidence?.map(evidence => evidence.page).filter(Boolean).map(page => ` · ${sourceFileLabel}第 ${page} 页`).join('')}</Typography.Text>}
                    <RichQuestionText text={draft.answerText || '暂无答案，可在此补填或仅题目入库'} assets={[]} />
                    <Input.TextArea aria-label={`第 ${item.ordinal} 题参考答案`} value={draft.answerText} rows={2}
                      onChange={event => update(item.id, { answerText: event.target.value })} />
                    <Space wrap>
                      <Select aria-label={`第 ${item.ordinal} 题题型`} style={{ width: 130 }} value={draft.questionType}
                        placeholder="选择题型" options={typeOptions} onChange={value => update(item.id, {
                          questionType: value, units: [{ ...answerItemFromReference(value, draft.answerText), subquestion_no: undefined, blank_no: undefined }] })} />
                      <InputNumber aria-label={`第 ${item.ordinal} 题难度`} min={1} max={5} placeholder="难度"
                        value={draft.difficulty} onChange={value => update(item.id, { difficulty: value ?? undefined })} />
                    </Space>
                    <Select aria-label={`第 ${item.ordinal} 题考点`} style={{ width: '100%' }} showSearch optionFilterProp="label"
                      placeholder="选择主属考点" value={draft.examPointId} onChange={value => update(item.id, { examPointId: value })}
                      options={points.map(point => ({ value: point.exam_point_id,
                        label: `${point.grade} / ${point.chapter_name} / ${point.section} / ${point.name} / ${point.exam_point_name}` }))} />
                    {matches.map(match => <Card key={match.id} size="small" title={`题库相似题 ${match.original_qid}`}>
                      <RichQuestionText text={match.question_text || ''} assets={[]} />
                      <Button type="link" href={`/questions/${match.question_id}`} target="_blank" rel="noopener noreferrer">查看正式题目与题图</Button>
                      <Typography.Paragraph type="secondary">{match.evidence.differences?.join('；')}</Typography.Paragraph>
                      <Select aria-label={`第 ${item.ordinal} 题与 ${match.original_qid} 的查重决定`} style={{ width: '100%' }}
                        placeholder="请判断是否重复" value={draft.matches[match.id]}
                        options={[{ value: 'not_duplicate', label: '不是重复题，继续入库' }, { value: 'skip_existing', label: '题库已有，跳过本题' }]}
                        onChange={value => update(item.id, { matches: { ...draft.matches, [match.id]: value },
                          ...(value === 'skip_existing' ? { route: 'skip' } : {}) })} />
                    </Card>)}
                    {issues.map(issue => issue.kind === 'fragment'
                      ? <Typography.Paragraph key={issue.key} type="secondary">{issue.summary}：{issue.fragment_text}</Typography.Paragraph>
                      : <div key={issue.key}>{issue.answer_text && <RichQuestionText text={issue.answer_text} assets={[]} />}
                        {issue.model_reason && <Typography.Paragraph type="secondary">{issue.model_reason}</Typography.Paragraph>}
                        {issue.current_item_id && <Typography.Paragraph type="secondary">
                          当前关联第 {view.items.find(row => row.id === issue.current_item_id)?.ordinal || '?'} 题
                          {issue.model_suggestion && `；模型建议第 ${view.items.find(row => row.id === issue.model_suggestion)?.ordinal || '?'} 题`}
                        </Typography.Paragraph>}
                        {issue.evidence_quote && <Typography.Paragraph type="secondary">关联依据：{issue.evidence_quote}</Typography.Paragraph>}
                        <Checkbox checked={draft.issues.includes(issue.key)}
                        onChange={event => update(item.id, { issues: event.target.checked
                          ? [...draft.issues, issue.key] : draft.issues.filter(key => key !== issue.key) })}>已核对：{issue.summary}</Checkbox></div>)}
                    {item.payload.warnings?.map((warning, index) => <Typography.Text key={index} type="secondary">{warning}</Typography.Text>)}
                    <Select aria-label={`第 ${item.ordinal} 题入库路径`} style={{ width: '100%' }} value={draft.route}
                      options={[{ value: 'library_only', label: '仅题目入库（保留参考答案，判分项后续审核）' },
                        ...(['choice', 'fill_blank', 'true_false'].includes(draft.questionType || '')
                          ? [{ value: 'direct_pool', label: '题目与答案直接进入自动组卷池' }] : []),
                        { value: 'skip', label: '跳过本题' }]}
                      onChange={value => update(item.id, { route: value })} />
                    {draft.route === 'direct_pool' && <QuestionAnswerItemsEditor questionType={draft.questionType || ''}
                      items={draft.units} onChange={units => update(item.id, { units })}
                      optionLabels={labels.length ? labels : choiceLabelsInStem(draft.questionText)} />}
                  </Space>}
                </Card>
              </List.Item>
            }} />
        </>}
      </Space>
    </Drawer>
  </>
}
