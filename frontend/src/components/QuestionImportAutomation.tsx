import { Button, Space, Tag, Typography, message } from 'antd'
import { useState } from 'react'
import { apiPost } from '../api/client'
import { privateStorageKey } from '../utils/privateStorage'

export type ImportAutomationState = {
  status: string; step?: string; step_name?: string; estimated_cny?: number; budget_cny?: number
  error_code?: string; error_message?: string; steps?: Record<string, string>; total_steps?: number
}

export function QuestionImportAutomation({ batch, budget, operatorToken, ready, onChange, onAdvanced, onFinalReview }: {
  batch: { id: string; source_mode: string; status: string; error_code?: string | null; files_purged_at: string | null
    checkpoint: { automation?: ImportAutomationState } }
  budget: number | null; operatorToken: string; ready: boolean
  onChange: () => void; onAdvanced: () => void; onFinalReview: () => void
}) {
  const [busy, setBusy] = useState(false)
  const state = batch.checkpoint.automation
  const terminal = ['completed', 'completed_with_unassigned', 'ended_partial', 'cancelled'].includes(batch.status)
  let pendingConfirmation = false
  try { pendingConfirmation = !!localStorage.getItem(privateStorageKey(`import-final:${batch.id}`)) }
  catch { /* Browser storage is optional. */ }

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

  if (!['questions_only', 'combined', 'separate'].includes(batch.source_mode)) return null
  return <Space direction="vertical" size={4}>
    {!state && !terminal && <Button type="primary" loading={busy} disabled={!ready || !!batch.files_purged_at}
      onClick={() => void start()}>自动全流程</Button>}
    {['queued', 'running'].includes(state?.status || '') && !terminal && <>
      <Tag color="processing">自动处理：{state?.step_name || '等待开始'}</Tag>
      <Typography.Text type="secondary">已完成 {Object.keys(state?.steps || {}).length}/{state?.total_steps || (batch.source_mode === 'separate' ? 10 : batch.source_mode === 'combined' ? 9 : 7)} 步 · 估算 ¥{state?.estimated_cny || 0}</Typography.Text>
      <Button size="small" loading={busy} onClick={() => void pause()}>暂停自动流程</Button>
    </>}
    {state?.status === 'paused' && !terminal && <>
      <Typography.Text type="warning">{state.error_code === 'S2_REVIEW_REQUIRED' || batch.error_code === 'S2_REVIEW_REQUIRED'
        ? '题目识别已缩至单页，可点击“继续自动流程”重试；若仍失败，请拆分原文件后重新上传。'
        : state.error_message || '自动流程已暂停'}</Typography.Text>
      <Button loading={busy} disabled={!ready || !!batch.files_purged_at} onClick={() => void start(true)}>继续自动流程</Button>
      <Button size="small" onClick={onAdvanced}>查看已处理内容</Button>
    </>}
    {((state?.status === 'ready_for_confirmation' && !terminal) || pendingConfirmation) &&
      <Button type="primary" onClick={onFinalReview}>统一确认入库</Button>}
  </Space>
}
