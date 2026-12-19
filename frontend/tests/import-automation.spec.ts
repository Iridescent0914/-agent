import { expect, test, type Page } from '@playwright/test'

async function setup(page: Page, initial: 'uploaded' | 'ready' = 'uploaded', failOnce = false, mode = 'questions_only') {
  const state = { phase: initial as string, starts: 0, confirmations: [] as Array<Record<string, unknown>>, mutations: [] as string[] }
  const batchId = '00000000-0000-0000-0000-000000000001'
  const itemId = '00000000-0000-0000-0000-000000000002'
  const matchId = '00000000-0000-0000-0000-000000000003'
  const pointId = '00000000-0000-0000-0000-000000000004'
  const batch = () => ({ id: batchId, source_mode: mode, status: state.phase === 'uploaded' ? 'uploaded' : state.phase === 'completed' ? 'completed' : 'review_pending',
    stage: state.phase === 'uploaded' ? 'awaiting_s2' : state.phase === 'completed' ? 's6_completed' : 's2_completed', created_at: new Date().toISOString(),
    expires_at: '2099-01-01T00:00:00Z', files_purged_at: null, error_code: null, error_message: null, attempt_count: 0,
    files: [{ file_id: 'file', original_name: '题目.pdf', size_bytes: 100, page_count: 1, role: 'questions' },
      ...(mode === 'separate' ? [{ file_id: 'answers-file', original_name: '答案.pdf', size_bytes: 100, page_count: 1, role: 'answers' }] : [])],
    checkpoint: state.phase === 'uploaded' ? {} : { s2: { calls: 1 },
      automation: { status: state.phase === 'completed' ? 'completed' : state.phase === 'ready' ? 'ready_for_confirmation' : 'running',
        step_name: '生成缺失答案', total_steps: mode === 'separate' ? 10 : mode === 'combined' ? 9 : 7, steps: { files: 'completed' }, estimated_cny: 0.1, budget_cny: 2 } },
  })
  await page.context().route('**/api/v1/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname.replace('/api/v1', '')
    const reply = (json: unknown, status = 200) => route.fulfill({ status, json, headers: { 'X-CSRF-Token': 'test-csrf' } })
    if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method())) state.mutations.push(path)
    if (path === '/auth/me') return reply({ id: 'teacher-automation', username: 'teacher', is_admin: false, auth_enabled: true })
    if (path === '/question-imports/s2-config') return reply({ ready: true, model: 'offline', max_budget_cny: 20 })
    if (path === '/question-imports/label-catalog') return reply([{ exam_point_id: pointId, code: 'kp', name: '有理数加法',
      exam_point_name: '有理数加法', grade: '六年级上册', chapter_name: '有理数', section: '加法', is_default: true }])
    if (path === '/question-imports/page') return reply({ items: [batch()], total: 1, page: 1, imported_counts: {}, remaining_counts: {} })
    if (path.endsWith('/automation/start')) {
      expect(req.headers()['x-import-s2-token']).toBe('operator-test')
      state.starts++; state.phase = 'running'; return reply({ id: batchId })
    }
    if (path.endsWith('/automation/final-review')) return reply({ snapshot: 'a'.repeat(64), items: [{ id: itemId,
      ordinal: 1, revision: 3, answer_structure: { effective: [{ subquestion_no: 1, blank_no: 1 }] },
      payload: { content: { question_text: '计算 1 + 1 = ____。', options: [], asset_ids: [] },
        tags: { question_type: 'fill_blank', difficulty: 2, exam_point_id: pointId },
        answers: [{ answer_id: 'generated', text: '2', answer_source: mode === 'questions_only' ? 'model_generated' : 'source_extracted' }], selected_answer_id: 'generated' } }],
      issues: mode !== 'questions_only' ? [{ key: 'source-unassigned', kind: 'answer', summary: '第 1 页待认领答案', candidate_item_ids: [itemId],
        source_answer: { text: '7', page_start: 1 }, answer_text: '7', model_reason: '未确定对应题目' }] : [],
      catalog: { items: [{ item_id: itemId, matches: [{ id: matchId, question_id: 'formal-question', kind: 'nearby',
        original_qid: 'formal-1', question_text: '计算 1 + 2 = ____。', decision: 'pending',
        evidence: { differences: ['数字不同'] } }] }] } })
    if (path.endsWith('/automation/confirm')) {
      state.confirmations.push(req.postDataJSON())
      state.phase = 'completed'
      if (failOnce && state.confirmations.length === 1) return reply({ message: 'temporary response failure' }, 503)
      return reply({ count: 1, skipped: 0, replayed: state.confirmations.length > 1 })
    }
    return reply([])
  })
  await page.goto('/question-imports')
  return state
}

async function review(page: Page, claimSource = false, mode = 'combined') {
  await page.getByRole('button', { name: '统一确认入库', exact: true }).click()
  const workbench = page.getByRole('dialog', { name: '自动全流程 · 最终统一确认' })
  await expect(workbench.getByText('计算 1 + 1 = ____。', { exact: true }).first()).toBeVisible()
  if (claimSource) {
    const answerVersion = workbench.getByRole('combobox', { name: '第 1 题采用答案版本' })
    await answerVersion.focus()
    await answerVersion.press('ArrowDown')
    await page.getByText(`待关联资料答案 · ${mode === 'separate' ? '答案文件' : '原文件'}第 1 页：7`, { exact: true }).click()
  }
  await workbench.getByRole('combobox', { name: '第 1 题与 formal-1 的查重决定' }).click()
  await page.getByText('不是重复题，继续入库', { exact: true }).click()
  await workbench.getByRole('checkbox', { name: '已核对所选题目的题面、答案、标签及相似题决定' }).check()
  await workbench.getByRole('button', { name: '确认处理所选 1 题', exact: true }).click()
}

for (const mode of ['questions_only', 'combined', 'separate']) {
test(`${mode} starts once, survives reload and keeps decisions in final review`, async ({ page }) => {
  const state = await setup(page, 'uploaded', false, mode)
  await page.getByLabel('模型任务操作口令').fill('operator-test')
  await page.getByRole('button', { name: '自动全流程', exact: true }).click()
  await expect(page.getByText('自动处理：生成缺失答案', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByText('自动处理：生成缺失答案', { exact: true })).toBeVisible()
  expect(state.starts).toBe(1)
  expect(state.confirmations).toHaveLength(0)
  state.phase = 'ready'
  await page.getByRole('button', { name: /^刷\s*新$/ }).click()
  await review(page, mode !== 'questions_only', mode)
  await expect(page.getByText('已完成统一确认：入库 1 题，跳过 0 题')).toBeVisible()
  expect(state.confirmations).toHaveLength(1)
  expect(state.confirmations[0].items).toEqual([expect.objectContaining({ route: 'library_only', answer_text: mode !== 'questions_only' ? '7' : '2',
    matches: [expect.objectContaining({ decision: 'not_duplicate' })] })])
  if (mode !== 'questions_only') expect((state.confirmations[0].items as Array<Record<string, unknown>>)[0].source_answer_issue_key).toBe('source-unassigned')
  expect(state.mutations.every(path => path.includes('/automation/'))).toBeTruthy()
})

test(`${mode} uncertain final submission keeps the same operation across reload`, async ({ page }) => {
  const state = await setup(page, 'ready', true, mode)
  await review(page)
  await expect(page.getByText('提交结果尚未确认，请用原操作编号重试，系统会避免重复入库。')).toBeVisible()
  await page.reload()
  await page.getByRole('button', { name: '统一确认入库', exact: true }).click()
  await page.getByRole('button', { name: '用原操作编号重试', exact: true }).click()
  await expect(page.getByText('已找回提交结果：入库 1 题，跳过 0 题')).toBeVisible()
  expect(state.confirmations).toHaveLength(2)
  expect(state.confirmations[0]).toEqual(state.confirmations[1])
})
}
