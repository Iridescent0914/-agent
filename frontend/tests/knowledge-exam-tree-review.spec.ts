import { expect, test, type Page } from '@playwright/test'

const jobId = '00000000-0000-4000-8000-000000000101'
const firstQuestionId = '00000000-0000-4000-8000-000000000102'
const secondQuestionId = '00000000-0000-4000-8000-000000000103'
const currentPointId = '00000000-0000-4000-8000-000000000104'
const suggestedPointId = '00000000-0000-4000-8000-000000000105'

async function openReview(page: Page) {
  const submitted: Array<{ items: Array<{ question_id: string; exam_point_id: string }> }> = []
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
      job: { id: jobId, status: 'completed', can_resume: false, model: 'test-model',
        total_count: 2, processed_count: 2, confirmed_count: submitted.length,
        updated_count: 2, unchanged_count: 0, uncertain_count: 0, skipped_count: 0,
        stale_count: 0, over_limit_count: 0, unreadable_image_count: 0,
        model_uncertain_count: 0, calls: 1, unpriced_calls: 0,
        budget_cny: 20, estimated_cny: 0.01, error_message: null },
    } })
    if (path === `/exam-points/relabel-jobs/${jobId}/results`) {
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
  return { submitted, review: page.getByRole('dialog', { name: '批量审核工作台' }) }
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
