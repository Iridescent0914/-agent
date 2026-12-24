import { expect, test, type Page } from '@playwright/test'

async function setup(page: Page, initial: 'uploaded' | 'ready' | 'awaiting_answers' | 'answers_queued' | 'auto_waiting_answers' | 'single_page_failed' | 'call_limit_paused' = 'uploaded', failOnce = false,
                     mode = 'questions_only', pendingMatch = false, failureCode = 'S2_REVIEW_REQUIRED', callLimitUsed = 30, serverMaxCalls = 100) {
  const state = { phase: initial as string, starts: 0, matchDecision: pendingMatch ? 'pending' : 'not_duplicate',
    confirmations: [] as Array<Record<string, unknown>>, mutations: [] as string[] }
  const batchId = '00000000-0000-0000-0000-000000000001'
  const itemId = '00000000-0000-0000-0000-000000000002'
  const matchId = '00000000-0000-0000-0000-000000000003'
  const pointId = '00000000-0000-0000-0000-000000000004'
  const candidate = () => ({ id: itemId, ordinal: 1, revision: 3, is_fake: false,
    payload: { source: { original_number: '1', page_start: 1, page_end: 1 },
      content: { question_text: '计算 1 + 1 = ____。', options: [], asset_ids: [] },
      tags: { question_type: 'fill_blank', difficulty: 2, exam_point_id: pointId, main_kp_code: 'kp',
        grade: '六年级上册', chapter_code: 'chapter', section: '加法', core_literacies: ['运算能力'] },
      answers: [{ answer_id: 'answer-1', text: '2', answer_source: mode === 'questions_only' ? 'model_generated' : 'source_extracted',
        teacher_confirmed: false }], selected_answer_id: 'answer-1', teacher_decision: 'pending' } })
  const match = () => ({ id: matchId, question_id: 'formal-question', original_qid: 'formal-1', kind: 'nearby',
    similarity: 0.86, decision: state.matchDecision, reason: null, catalog_stale: false,
    catalog_unverifiable: false, question_text: '计算 1 + 2 = ____。', options: [], reference_answer_raw: '3',
    evidence: { differences: ['数字不同'], image_relation: '无题图' } })
  const review = () => ({ batch_id: batchId, items: [{ item_id: itemId, check_id: 'check-1', check_no: 1,
    candidate_revision: 3, current_revision: 3, candidate_stale: false, catalog_stale: false,
    checked_at: new Date().toISOString(), matches: [match()] }] })
  const batch = () => ({ id: batchId, source_mode: mode,
    status: state.phase === 'single_page_failed' ? 'failed' : state.phase === 'call_limit_paused' ? 'paused' : state.phase === 'uploaded' ? 'uploaded' : state.phase === 'completed' ? 'completed' : 'review_pending',
    stage: state.phase === 'single_page_failed' ? 's2_failed' : state.phase === 'call_limit_paused' ? 's2_budget_paused' : state.phase === 'uploaded' ? 'awaiting_s2' : state.phase === 'completed' ? 's6_completed' : 's2_completed',
    created_at: new Date().toISOString(), expires_at: '2099-01-01T00:00:00Z', files_purged_at: null,
    error_code: state.phase === 'single_page_failed' ? failureCode : state.phase === 'call_limit_paused' ? 'CALL_LIMIT_REACHED' : null,
    error_message: state.phase === 'single_page_failed'
      ? failureCode === 'S2_REVIEW_REQUIRED' ? '第 1 页无法继续缩小识别页段；请联系管理员' : '第 1 页题目提取不完整'
      : state.phase === 'call_limit_paused' ? '题目识别的单批调用次数达到上限' : null,
    attempt_count: 0,
    files: [{ file_id: 'file', original_name: '题目.pdf', size_bytes: 100, page_count: 1, role: 'questions' },
      ...(mode === 'separate' ? [{ file_id: 'answers-file', original_name: '答案.pdf', size_bytes: 100,
        page_count: 1, role: 'answers' }] : [])],
    checkpoint: state.phase === 'uploaded' ? {} : state.phase === 'call_limit_paused'
      ? { s2: { calls: callLimitUsed, units: [] } }
      : state.phase === 'single_page_failed'
      ? { s2: { calls: 1, failed_unit: { index: 0, code: failureCode === 'S2_REVIEW_REQUIRED' ? 'INCOMPLETE_MODEL_OUTPUT' : failureCode },
        units: [{ index: 0, first_page: 1, last_page: 1, core_first_page: 1,
          core_last_page: 1, status: 'pending' }] } }
      : ['awaiting_answers', 'answers_queued', 'auto_waiting_answers'].includes(state.phase)
      ? { s2: { calls: 1, units: [] }, s3: { global_dedupe: { status: 'completed' },
        ...(state.phase === 'answers_queued' ? { separate_answers: { status: 'queued', units: [] } } : {}) },
        ...(state.phase === 'auto_waiting_answers' ? { automation: { status: 'running', step_name: '提取答案文件', steps: {}, total_steps: 10 } } : {}) }
      : { s2: { calls: 1, units: [] },
      s3: { global_dedupe: { status: 'completed' }, labels: { status: 'completed' },
        ...(mode === 'separate' ? { separate_answers: { status: 'completed', units: [] } } : {}),
        source_answer_reconciliation: { unassigned_answers: [] } },
      automation: { status: state.phase === 'completed' ? 'completed' : state.phase === 'ready' ? 'ready_for_confirmation' : 'running',
        step_name: '生成缺失答案', total_steps: mode === 'separate' ? 10 : mode === 'combined' ? 9 : 7,
        steps: { files: 'completed' }, estimated_cny: 0.1, budget_cny: 2 } },
  })
  await page.context().route('**/api/v1/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname.replace('/api/v1', '')
    const reply = (json: unknown, status = 200) => route.fulfill({ status, json,
      headers: { 'X-CSRF-Token': 'test-csrf' } })
    if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method())) state.mutations.push(path)
    if (path === '/auth/me') return reply({ id: 'teacher-automation', username: 'teacher', is_admin: false,
      auth_enabled: true })
    if (path === '/question-imports/s2-config') return reply({ ready: true, model: 'offline', max_budget_cny: 20, max_calls: serverMaxCalls })
    if (path === '/question-imports/label-catalog') return reply([{ exam_point_id: pointId, code: 'kp',
      name: '有理数加法', exam_point_name: '有理数加法', grade: '六年级上册', chapter_code: 'chapter',
      chapter_name: '有理数', section: '加法', is_default: true, core_literacies: ['运算能力'] }])
    if (path === '/question-imports/page') return reply({ items: [batch()], total: 1, page: 1,
      imported_counts: {}, remaining_counts: {} })
    if (path === `/question-imports/${batchId}/items`) return reply([candidate()])
    if (path.endsWith('/s3/review-issues')) return reply([])
    if (path.endsWith('/s3/images')) return reply({ version: 'v1', page_count: 1,
      embedded_scanned: true, files_available: true, assets: [] })
    if (path.endsWith('/s4/review')) return reply(review())
    if (path.endsWith('/s5/summary')) return reply({ counts: { active_real: 1, active_fake: 0,
      pending: 1, approved: 0, rejected: 0, skipped_duplicate: 0, invalid_review_records: 0,
      ready_for_library_confirmation: 1, ready_for_pool_confirmation: 1, needs_answer_review_for_pool: 0,
      missing_catalog_check: 0, stale_catalog_check: 0, exact_match_items: 0, near_match_items: 1,
      unassigned_answer_issues: 0, unassigned_images: 0, review_issues: 0, resolved_review_issues: 0 } })
    if (path.endsWith('/s5/reviews')) return reply({ batch_id: batchId, items: [] })
    if (path.endsWith('/s5/preflight')) {
      const items = (req.postDataJSON() as { items: Array<{ item_id: string }> }).items
      const blocked = state.matchDecision === 'pending'
      return reply({ items: items.map(item => ({ item_id: item.item_id, current_revision: 3,
        route: 'library_only', batch_eligible: !blocked,
        blockers: blocked ? [{ code: 'NEAR_MATCH_PENDING', message: '请先判断相似题' }] : [],
        warnings: [], confirmation_pending: false })),
        summary: { selected: items.length, eligible: blocked ? 0 : items.length, blocked: blocked ? items.length : 0 } })
    }
    if (path.endsWith(`/matches/${matchId}/decision`)) {
      state.matchDecision = (req.postDataJSON() as { decision: string }).decision
      return reply(review())
    }
    if (path.endsWith('/automation/start')) {
      expect(req.headers()['x-import-s2-token']).toBe('operator-test')
      state.starts++; state.phase = 'running'; return reply({ id: batchId })
    }
    if (path === `/question-imports/${batchId}/retry`) {
      expect(req.headers()['x-import-s2-token']).toBe('operator-test')
      state.phase = 'uploaded'; return reply(batch())
    }
    if (path.endsWith('/s3/start-separate-answers')) {
      state.phase = 'answers_queued'; return reply({ id: batchId })
    }
    if (path.endsWith('/automation/final-review')) return reply({ snapshot: 'a'.repeat(64),
      items: [candidate()], issues: [], catalog: review() })
    if (path.endsWith('/automation/confirm')) {
      state.confirmations.push(req.postDataJSON())
      state.phase = 'completed'
      if (failOnce && state.confirmations.length === 1) return reply({ message: 'temporary response failure' }, 503)
      return reply({ count: 1, skipped: 0, replayed: state.confirmations.length > 1, batch_status: 'completed' })
    }
    return reply([])
  })
  await page.goto('/question-imports')
  return state
}

async function openFinal(page: Page) {
  await page.getByRole('button', { name: '统一确认入库', exact: true }).click()
  const modal = page.getByRole('dialog', { name: '批量预检与统一确认入库' })
  await expect(modal).toBeVisible()
  await expect(page.getByRole('dialog', { name: '候选题、来源答案与页段记录' })).toBeVisible()
  await expect(page.getByRole('dialog', { name: '自动全流程 · 最终统一确认' })).toHaveCount(0)
  return modal
}

async function confirm(page: Page) {
  const modal = await openFinal(page)
  await modal.getByRole('button', { name: '预检所选题目' }).click()
  await expect(modal.getByText('预检 1 题：通过 1，阻断 0')).toBeVisible()
  await modal.getByRole('checkbox', { name: '已核对题面、答案、标签及相似题决定' }).check()
  await modal.getByRole('button', { name: '统一确认并入库所选 1 题' }).click()
}

test('separate file batch can start answer extraction after dedupe without contacting an administrator', async ({ page }) => {
  const state = await setup(page, 'awaiting_answers', false, 'separate')
  await expect(page.getByText('整批去重完成，待开始识别答案文件', { exact: true })).toBeVisible()
  await page.getByLabel('模型任务操作口令').fill('operator-test')
  await page.getByRole('button', { name: '开始识别答案', exact: true }).click()
  await page.getByRole('dialog', { name: '确认发送答案文件到百炼？' })
    .getByRole('button', { name: '开始识别答案' }).click()
  await expect(page.getByText('答案文件等待识别', { exact: true })).toBeVisible()
  expect(state.mutations).toContain('/question-imports/00000000-0000-0000-0000-000000000001/s3/start-separate-answers')
})

test('separate file batch waits for its running automatic flow to start answer extraction', async ({ page }) => {
  await setup(page, 'auto_waiting_answers', false, 'separate')
  await expect(page.getByText('整批去重完成，等待自动识别答案文件', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '开始识别答案', exact: true })).toHaveCount(0)
  await expect(page.getByText('答案识别未排队，请联系管理员')).toHaveCount(0)
})

for (const failureCode of ['S2_REVIEW_REQUIRED', 'INCOMPLETE_MODEL_OUTPUT', 'MODEL_OUTPUT_TRUNCATED', 'MODEL_INPUT_TOO_LARGE']) {
  test(`${failureCode} lets teacher retry a single failed page`, async ({ page }) => {
    const state = await setup(page, 'single_page_failed', false, 'questions_only', false, failureCode)
    await expect(page.getByText('请联系管理员')).toHaveCount(0)
    await expect(page.getByText('拆分原文件后重新上传', { exact: false })).toBeVisible()
    await page.getByLabel('模型任务操作口令').fill('operator-test')
    await page.getByRole('button', { name: '重试识别本页' }).click()
    const dialog = page.getByRole('dialog', { name: '重新识别失败的单页？' })
    await expect(dialog.getByText('若重试仍失败，请拆分原文件后重新上传。', { exact: false })).toBeVisible()
    await dialog.getByRole('button', { name: '确认重试' }).click()
    await expect.poll(() => state.mutations.filter(path => path.endsWith('/retry')).length).toBe(1)
  })
}

test('a batch paused at the old call cap can resume after the server cap rises', async ({ page }) => {
  await setup(page, 'call_limit_paused')
  await expect(page.getByRole('button', { name: '继续题目识别' })).toBeVisible()
  await expect(page.getByText('服务端上限已提高', { exact: false })).toBeVisible()
  await expect(page.getByText('请将批次号发给管理员', { exact: false })).toHaveCount(0)
})

test('a batch at the current call cap asks the teacher to split the file', async ({ page }) => {
  await setup(page, 'call_limit_paused', false, 'questions_only', false, 'S2_REVIEW_REQUIRED', 100)
  await expect(page.getByRole('button', { name: '继续题目识别' })).toHaveCount(0)
  await expect(page.getByText('请拆分原文件后新建批次', { exact: false })).toBeVisible()
})

for (const mode of ['questions_only', 'combined', 'separate']) {
  test(`${mode} reuses bulk review for atomic final import`, async ({ page }) => {
    const state = await setup(page, 'uploaded', false, mode)
    await page.getByLabel('模型任务操作口令').fill('operator-test')
    await page.getByRole('button', { name: '自动全流程', exact: true }).click()
    await expect(page.getByText('自动处理：生成缺失答案', { exact: true })).toBeVisible()
    await page.reload()
    expect(state.starts).toBe(1)
    state.phase = 'ready'
    await page.getByRole('button', { name: /^刷\s*新$/ }).click()
    await confirm(page)
    await expect(page.getByText('已完成统一确认：入库 1 题，跳过 0 题')).toBeVisible()
    expect(state.confirmations).toHaveLength(1)
    expect(state.confirmations[0].items).toEqual([expect.objectContaining({ route: 'library_only',
      selected_answer_id: 'answer-1', matches: [expect.objectContaining({ decision: 'not_duplicate' })] })])
    expect(state.mutations.some(path => path.endsWith('/s5/items/bulk-decision') || path.endsWith('/s6/commit'))).toBeFalsy()
  })

  test(`${mode} retries uncertain final import with the original operation`, async ({ page }) => {
    const state = await setup(page, 'ready', true, mode)
    await confirm(page)
    await expect(page.getByText('提交结果尚未确认，请用原操作编号重试，系统会避免重复入库。')).toBeVisible()
    await page.reload()
    const modal = await openFinal(page)
    await modal.getByRole('button', { name: '用原操作编号重试' }).click()
    await expect(page.getByText('已找回提交结果：入库 1 题，跳过 0 题')).toBeVisible()
    expect(state.confirmations).toHaveLength(2)
    expect(state.confirmations[0]).toEqual(state.confirmations[1])
  })
}

test('pending similar question is decided in candidate review before final import', async ({ page }) => {
  const state = await setup(page, 'ready', false, 'questions_only', true)
  const modal = await openFinal(page)
  await modal.getByRole('button', { name: '预检所选题目' }).click()
  await expect(modal.getByText('预检 1 题：通过 0，阻断 1')).toBeVisible()
  await modal.getByRole('button', { name: /关\s*闭/ }).click()
  const candidates = page.getByRole('dialog', { name: '候选题、来源答案与页段记录' })
  await candidates.getByText('查看相同或相似的题并处理').click()
  await candidates.getByRole('button', { name: '不是重复题，继续审核' }).click()
  await page.getByRole('button', { name: '保存决定' }).click()
  await candidates.getByRole('button', { name: '批量预检与统一确认' }).click()
  const reopened = page.getByRole('dialog', { name: '批量预检与统一确认入库' })
  await reopened.getByRole('button', { name: '预检所选题目' }).click()
  await expect(reopened.getByText('预检 1 题：通过 1，阻断 0')).toBeVisible()
  await reopened.getByRole('checkbox', { name: '已核对题面、答案、标签及相似题决定' }).check()
  await reopened.getByRole('button', { name: '统一确认并入库所选 1 题' }).click()
  expect(state.confirmations).toHaveLength(1)
})
