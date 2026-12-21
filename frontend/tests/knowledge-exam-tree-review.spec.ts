import { expect, test, type Page } from '@playwright/test'

const jobId = '00000000-0000-4000-8000-000000000101'
const oldJobId = '00000000-0000-4000-8000-000000000100'
const replacementJobId = '00000000-0000-4000-8000-000000000106'
const firstQuestionId = '00000000-0000-4000-8000-000000000102'
const secondQuestionId = '00000000-0000-4000-8000-000000000103'
const currentPointId = '00000000-0000-4000-8000-000000000104'
const suggestedPointId = '00000000-0000-4000-8000-000000000105'

async function openReview(page: Page) {
  const submitted: Array<{ items: Array<{ question_id: string; exam_point_id: string }> }> = []
  const started: Array<Record<string, unknown>> = []
  const drafts = new Map<string, { selection: Record<string, unknown>; decision: string | null; review_revision: number }>()
  const labels = (examPoint: string) => ({
    grade: '六年级上册', chapter: '测试章', section: '测试节',
    knowledge_point: '有理数', exam_point: examPoint, core_literacy: '运算能力',
  })
  const rows = [firstQuestionId, secondQuestionId].map((questionId, index) => ({
    question_id: questionId, original_qid: `TEST-${index + 1}`,
    question_text: `测试题 ${index + 1}`, options: null, assets: [],
    grading_readiness: 'machine_ready',
    current_labels: labels('原考点'), current_exam_point_id: currentPointId,
    suggested_exam_point_id: suggestedPointId, suggested_labels: labels('建议考点'),
    comparison: 'different', status: 'suggested', uncertainty: null, review_revision: 2,
  }))
  const job = { id: jobId, status: 'completed', can_resume: false, model: 'test-model',
    total_count: 2, processed_count: 2, confirmed_count: submitted.length,
    updated_count: 2, unchanged_count: 0, uncertain_count: 0, skipped_count: 0,
    stale_count: 0, over_limit_count: 0, unreadable_image_count: 0,
    model_uncertain_count: 0, calls: 1, unpriced_calls: 0,
    budget_cny: 20, estimated_cny: 0.01, error_message: null,
    requested_by: '教师 A', pending_review_count: 2,
    created_at: '2026-12-20T12:00:00Z' }
  let latestJob = job
  let historyRows = [job, { ...job, id: oldJobId, created_at: '2026-12-19T12:00:00Z' }]
  let oldJobRemoved = false

  await page.route('**/api/v1/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace('/api/v1', '')
    if (path === '/auth/me') return route.fulfill({ json: {
      id: 'review-teacher', username: '测试教师', is_admin: false, auth_enabled: true,
    } })
    if (path === '/exam-points/tree') return route.fulfill({ json: { grades: [{
      name: '六年级上册', chapters: [{ name: '测试章', sections: [{ name: '测试节',
        knowledge_points: [{ key: 'test-kp', name: '有理数', exam_points: [
          { id: currentPointId, knowledge_point_key: 'test-kp', name: '原考点', is_default: true, sort_order: 0, question_count: 2 },
          { id: suggestedPointId, knowledge_point_key: 'test-kp', name: '建议考点', is_default: false, sort_order: 1, question_count: 0 },
        ] }],
      }] }],
    }] } })
    if (path === '/exam-points/relabel-jobs/latest') return route.fulfill({ json: {
      configured: true, default_budget_cny: 20, max_budget_cny: 1000,
      job: { ...latestJob, confirmed_count: submitted.length },
    } })
    if (path === '/exam-points/relabel-jobs' && request.method() === 'POST') {
      started.push(request.postDataJSON() as Record<string, unknown>)
      return route.fulfill({ status: 202, json: job })
    }
    if (path === '/exam-points/relabel-jobs') {
      const pageNumber = Number(new URL(request.url()).searchParams.get('page') || '1')
      return route.fulfill({ json: {
        items: historyRows.slice((pageNumber - 1) * 20, pageNumber * 20),
        total: historyRows.length, page: pageNumber, page_size: 20,
      } })
    }
    if (path === `/exam-points/relabel-jobs/${jobId}`) return route.fulfill({ json: job })
    if (path === `/exam-points/relabel-jobs/${oldJobId}` && oldJobRemoved) {
      return route.fulfill({ status: 404, json: { message: '标签任务不存在' } })
    }
    if (path === `/exam-points/relabel-jobs/${oldJobId}`) return route.fulfill({ json: {
      ...job, id: oldJobId, created_at: '2026-12-19T12:00:00Z',
    } })
    if (path === `/exam-points/relabel-jobs/${jobId}/results` || path === `/exam-points/relabel-jobs/${oldJobId}/results`) {
      const filter = new URL(request.url()).searchParams.get('draft')
      const visible = filter === 'deferred' ? rows.filter(row => drafts.get(row.question_id)?.decision === 'deferred') : rows
      return route.fulfill({ json: {
        items: visible.map(row => ({ ...row, draft: drafts.get(row.question_id) ?? null })),
        total: visible.length, page: 1, page_size: 100,
      } })
    }
    const draftPath = `/exam-points/relabel-jobs/${jobId}/drafts/`
    if (path.startsWith(draftPath) && request.method() === 'PUT') {
      const questionId = path.slice(draftPath.length)
      const body = request.postDataJSON() as { selection: Record<string, unknown>; decision: string | null; expected_review_revision: number }
      const draft = { selection: body.selection, decision: body.decision, review_revision: body.expected_review_revision }
      drafts.set(questionId, draft)
      return route.fulfill({ json: draft })
    }
    if (path === `/exam-points/relabel-jobs/${jobId}/confirm-batch` && request.method() === 'POST') {
      const body = request.postDataJSON() as { items: Array<{ question_id: string; exam_point_id: string }> }
      submitted.push(body)
      body.items.forEach(item => drafts.delete(item.question_id))
      return route.fulfill({ json: { confirmed_count: body.items.length, skipped_count: 0, skipped: [], items: [] } })
    }
    return route.fulfill({ status: 500, json: { message: `未配置测试请求：${path}` } })
  })

  await page.goto('/knowledge-exam-tree')
  await page.getByRole('button', { name: '批量审核工作台' }).click()
  return { submitted, started, drafts,
    removeOldJob: () => { oldJobRemoved = true; historyRows = historyRows.filter(row => row.id !== oldJobId) },
    replaceLatestJob: () => { latestJob = { ...job, id: replacementJobId, status: 'queued',
      requested_by: '教师 B', pending_review_count: 0, created_at: '2026-12-21T12:00:00Z' }
      historyRows = [latestJob, ...historyRows] },
    addHistoryPage: () => { historyRows = [job, ...Array.from({ length: 19 }, (_, index) => ({
      ...job, id: `00000000-0000-4000-8000-${String(200 + index).padStart(12, '0')}`,
      created_at: `2026-12-19T${String(19 - index).padStart(2, '0')}:00:00Z`,
    })), { ...job, id: oldJobId, created_at: '2026-12-18T12:00:00Z' }] },
    review: page.getByRole('dialog', { name: '批量审核工作台' }) }
}

test('bulk review can directly confirm all AI-prefilled suggestions', async ({ page }) => {
  const { submitted, review } = await openReview(page)
  await expect(review.getByText('待确认', { exact: true })).toHaveCount(2)
  await review.getByRole('button', { name: '整批确认已选定的 2 题' }).click()
  const confirmation = page.getByRole('dialog', { name: '确认应用 2 道题的考点标签？' })
  await expect(confirmation.getByText(/AI 建议 2 题/)).toBeVisible()
  await confirmation.getByRole('button', { name: '整批确认并应用' }).click()
  await expect.poll(() => submitted.length).toBe(1)
  expect(submitted[0].items).toEqual([firstQuestionId, secondQuestionId].map(question_id => ({
    question_id, exam_point_id: suggestedPointId, expected_review_revision: 2,
  })))
})

test('bulk review restores deferred drafts and excludes them from confirmation', async ({ page }) => {
  const { submitted, review } = await openReview(page)
  await expect(review.getByRole('button', { name: '整批确认已选定的 2 题' })).toBeEnabled()
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  await page.getByRole('button', { name: '批量审核工作台' }).click()
  await expect(review.getByRole('button', { name: '整批确认已选定的 2 题' })).toBeEnabled()
  await review.getByRole('button', { name: '暂缓审核', exact: true }).first().click()
  await expect(review.getByRole('button', { name: '整批确认已选定的 1 题' })).toBeEnabled()

  const draftFilter = review.locator('div.ant-select[aria-label="审核草稿筛选"]')
  await draftFilter.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').filter({ hasText: '暂缓审核' }).click()
  await expect(review.getByText('测试题 1')).toBeVisible()
  await expect(review.getByText('测试题 2')).toHaveCount(0)
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  await page.getByRole('button', { name: '批量审核工作台' }).click()
  await expect(review.getByText('测试题 1')).toBeVisible()
  await draftFilter.click()
  await page.locator('.ant-select-dropdown:visible .ant-select-item-option').filter({ hasText: '全部待审题' }).click()

  await review.getByRole('button', { name: '保留题库当前标签' }).nth(1).click()
  await review.getByRole('button', { name: '整批确认已选定的 1 题' }).click()
  const confirmation = page.getByRole('dialog', { name: '确认应用 1 道题的考点标签？' })
  await expect(confirmation.getByText(/保留当前标签 1 题/)).toBeVisible()
  await confirmation.getByRole('button', { name: '整批确认并应用' }).click()
  await expect.poll(() => submitted.length).toBe(1)
  expect(submitted[0].items).toEqual([{
    question_id: secondQuestionId, exam_point_id: currentPointId,
    expected_review_revision: 2,
  }])
})

test('historical relabel job shows saved drafts but remains read-only', async ({ page }) => {
  const { drafts, review } = await openReview(page)
  drafts.set(firstQuestionId, { selection: {}, decision: 'deferred', review_revision: 2 })
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  await page.getByRole('button', { name: '查看任务记录' }).click()
  await page.getByRole('dialog', { name: '标签任务记录' }).getByRole('button', { name: '查看历史任务' }).click()
  await expect(page.getByText('正在查看历史任务（只读）')).toBeVisible()
  await expect(page.getByText(/新任务由 教师 A 开启，当前任务已变为只读/)).toBeVisible()
  await page.getByRole('button', { name: '批量审核工作台' }).click()
  await expect(review.getByText('历史任务只读；可核对旧结果和审核草稿，不能再提交。')).toBeVisible()
  await expect(review.getByText('暂缓审核', { exact: true }).first()).toBeVisible()
  await expect(review.getByRole('button', { name: '整批确认已选定的 1 题' })).toBeDisabled()
  await expect(review.getByRole('button', { name: '采用 AI 建议' }).first()).toBeDisabled()
})

test('task history pages within its dialog and opens an older job', async ({ page }) => {
  const { addHistoryPage, review } = await openReview(page)
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  addHistoryPage()
  await page.getByRole('button', { name: '查看任务记录' }).click()
  const records = page.getByRole('dialog', { name: '标签任务记录' })
  await expect(records.getByText('教师 A').first()).toBeVisible()
  await records.locator('.ant-pagination-item-2').click()
  await expect(records.getByRole('button', { name: '查看历史任务' })).toHaveCount(1)
  await records.getByRole('button', { name: '查看历史任务' }).click()
  await expect(page.getByText('正在查看历史任务（只读）')).toBeVisible()
  await page.getByRole('button', { name: '返回最新任务' }).click()
  await expect(page.getByText('正在查看历史任务（只读）')).toHaveCount(0)
})

test('cleaned historical job returns the viewer to the latest job', async ({ page }) => {
  await page.clock.install()
  const { removeOldJob, review } = await openReview(page)
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  await page.getByRole('button', { name: '查看任务记录' }).click()
  await page.getByRole('dialog', { name: '标签任务记录' }).getByRole('button', { name: '查看历史任务' }).click()
  await expect(page.getByText('正在查看历史任务（只读）')).toBeVisible()
  removeOldJob()
  await page.clock.fastForward(15_000)
  await expect(page.getByText('该历史任务已按保留规则清理，已返回最新任务')).toBeVisible()
  await expect(page.getByText('正在查看历史任务（只读）')).toHaveCount(0)
})

test('another teacher starting a new job keeps the old workbench visible with a read-only notice', async ({ page }) => {
  await page.clock.install()
  const { replaceLatestJob, review } = await openReview(page)
  replaceLatestJob()
  await page.clock.fastForward(15_000)
  await expect(page.getByText('正在查看历史任务（只读）')).toBeVisible()
  await expect(page.getByText(/新任务由 教师 B 开启，当前任务已变为只读/)).toBeVisible()
  await expect(review.getByText('历史任务只读；可核对旧结果和审核草稿，不能再提交。')).toBeVisible()
  await expect(review.getByRole('button', { name: '整批确认已选定的 2 题' })).toBeDisabled()
})

test('new relabel job requires explicit replacement of another teacher’s pending review', async ({ page }) => {
  const { started, review } = await openReview(page)
  await review.getByRole('button', { name: /关\s*闭/ }).click()
  await page.getByRole('button', { name: '全部重新打标签' }).first().click()
  const confirmation = page.getByRole('dialog', { name: '对整个题库重新打标签？' })
  await expect(confirmation.getByText('上一个任务还有 2 道待审核题')).toBeVisible()
  await expect(confirmation.getByText(/该任务由 教师 A 创建/)).toBeVisible()
  await confirmation.getByRole('button', { name: '开始重新打标签' }).click()
  expect(started).toHaveLength(0)
  await confirmation.getByRole('checkbox', { name: /仍要替换并重新运行/ }).check()
  await confirmation.getByRole('button', { name: '开始重新打标签' }).click()
  await expect.poll(() => started.length).toBe(1)
  expect(started[0].supersede_job_id).toBe(jobId)
})
