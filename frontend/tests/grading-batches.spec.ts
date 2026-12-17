import { expect, test, type Page } from '@playwright/test'

const classId = '00000000-0000-4000-8000-000000000301'
const batchA = '00000000-0000-4000-8000-000000000302'
const batchB = '00000000-0000-4000-8000-000000000303'
const timestamp = '2026-12-17T00:00:00Z'

async function workspace(page: Page) {
  const reads: string[] = [], unexpected: string[] = []
  await page.route('**/api/v1/**', async route => {
    const url = new URL(route.request().url()), path = url.pathname.replace('/api/v1', '')
    reads.push(path + url.search)
    if (path === '/auth/me') return route.fulfill({ json: {
      id: 'offline-teacher', username: '测试教师', is_admin: false, auth_enabled: true,
    } })
    if (path === '/classes') return route.fulfill({ json: [{ id: classId, name: '测试一班', student_count: 70 }] })
    if (path === '/grading/assignments') {
      expect(url.searchParams.get('class_id')).toBe(classId)
      return route.fulfill({ json: { items: [batchA, batchB].map((id, index) => ({
        assignment_id: id, assignment_title: index === 0 ? '第一次作业' : '第二次作业',
        class_id: classId, class_name: '测试一班', student_count: index === 0 ? 70 : 1,
        paper_count: index === 0 ? 70 : 1, unsubmitted_count: index === 0 ? 68 : 1,
        needs_review_count: index === 0 ? 1 : 0, completed_count: index === 0 ? 1 : 0,
        history_count: 0, latest_published_at: timestamp,
      })), total: 2 } })
    }
    if (path === `/grading/assignments/${batchA}` || path === `/grading/assignments/${batchB}`) {
      const first = path.endsWith(batchA), assignmentId = first ? batchA : batchB
      const status = url.searchParams.get('status')
      const rows = Array.from({ length: first ? 70 : 1 }, (_, index) => ({
        paper_instance_id: `${first ? 'a' : 'b'}-paper-${index}`, assignment_id: assignmentId,
        assignment_title: first ? '第一次作业' : '第二次作业', class_id: classId, class_name: '测试一班',
        student_id: `student-${index}`, student_code: `${first ? 'A' : 'B'}${String(index + 1).padStart(3, '0')}`,
        student_name: `${first ? '一批' : '二批'}学生${index + 1}`, version_no: 1,
        instance_code: `TEST-${index}`, is_active: true, invalidation_type: null,
        grading_status: first && index === 0 ? 'completed' : first && index === 1 ? 'needs_review' : 'unsubmitted',
        item_count: 5, needs_review_count: first && index === 1 ? 1 : 0, submitted_at: first && index < 2 ? timestamp : null,
      })).filter(row => !status || row.grading_status === status)
      const offset = Number(url.searchParams.get('offset') ?? 0), limit = Number(url.searchParams.get('limit') ?? 50)
      return route.fulfill({ json: { assignment_id: assignmentId, assignment_title: first ? '第一次作业' : '第二次作业',
        class_id: classId, class_name: '测试一班', total: rows.length, items: rows.slice(offset, offset + limit) } })
    }
    if (path === '/grading/assignments/missing') return route.fulfill({ status: 404, json: { message: '作业不存在或无权查看' } })
    if (path === '/paper-instances/b-paper-0/accuracy-comparison') return route.fulfill({ status: 503, json: { message: '本测试不加载比较统计' } })
    if (path === '/paper-instances/b-paper-0/submission') return route.fulfill({ json: {
      paper_instance_id: 'b-paper-0', assignment_id: batchB, assignment_title: '第二次作业',
      student_id: 'student-0', student_code: 'B001', student_name: '二批学生1',
      submission_id: null, source: null, can_submit: true, is_active: true, paper_status: 'published',
      instance_code: 'TEST-0', version_no: 1, items: [], answer_key_update_count: 0,
      summary: { total_count: 0, correct_count: 0, incorrect_count: 0, needs_review_count: 0 },
    } })
    unexpected.push(`${route.request().method()} ${path}`)
    return route.fulfill({ status: 500, json: { message: '未配置的离线请求' } })
  })
  return { reads, unexpected }
}

test('grading homepage has one row per assignment and bulk answer entry in its operations', async ({ page }) => {
  const mock = await workspace(page)
  await page.goto('/grading')
  await expect(page.getByRole('heading', { name: '作业批改', exact: true })).toBeVisible()
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(2)
  await expect(page.getByText('共 2 批作业', { exact: true })).toBeVisible()
  await expect(page.getByText('一批学生1', { exact: true })).toHaveCount(0)
  const row = page.locator(`tr[data-row-key="${batchA}"]`)
  await expect(row.getByRole('link', { name: '批量录入答案', exact: true })).toHaveAttribute('href', `/assignments/${batchA}/answer-uploads`)
  await row.getByRole('link', { name: '查看批改', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/grading/assignments/${batchA}`))
  await expect(page.getByRole('heading', { name: '第一次作业 · 学生批改', exact: true })).toBeVisible()
  await expect(page.getByText('A001 · 一批学生1', { exact: true })).toBeVisible()
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(50)
  await expect(page.getByRole('link', { name: '批量录入答案', exact: true })).toHaveAttribute('href', `/assignments/${batchA}/answer-uploads`)
  await expect(page.locator('tbody tr[data-row-key="a-paper-2"] a').filter({ hasText: '上传并批改' }))
    .toHaveAttribute('href', `/assignments/${batchA}/answer-uploads?paper_instance_id=a-paper-2`)
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflow).toBeLessThanOrEqual(1)
  expect(mock.unexpected).toEqual([])
})

test('student pagination and status filter stay inside the selected assignment', async ({ page }) => {
  const mock = await workspace(page)
  await page.goto(`/grading/assignments/${batchA}`)
  await expect(page.getByText('共 70 份试卷', { exact: true })).toBeVisible()
  await page.locator('.ant-pagination-next').click()
  await expect(page.getByText('A051 · 一批学生51', { exact: true })).toBeVisible()
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(20)
  expect(mock.reads.some(path => path.includes(`/grading/assignments/${batchA}?`) && path.includes('offset=50'))).toBe(true)
  await page.locator('.ant-select').filter({ has: page.locator('input[aria-label="学生批改状态"]') }).click()
  await page.getByText('需人工处理', { exact: true }).click()
  await expect(page.getByText('A002 · 一批学生2', { exact: true })).toBeVisible()
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(1)
  expect(mock.reads.at(-1)).toContain('offset=0')
  await page.getByRole('link', { name: '返回作业批次列表', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/grading\\?class_id=${classId}`))
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(2)
  expect(mock.unexpected).toEqual([])
})

test('single-student grading returns to its assignment instead of the whole queue', async ({ page }) => {
  const mock = await workspace(page)
  await page.goto(`/grading/assignments/${batchB}`)
  await expect(page.getByText('B001 · 二批学生1', { exact: true })).toBeVisible()
  await expect(page.getByText('A001 · 一批学生1', { exact: true })).toHaveCount(0)
  await page.getByRole('link', { name: '查看作业', exact: true }).click()
  await expect(page.getByRole('link', { name: '返回本批学生列表', exact: true })).toHaveAttribute('href', `/grading/assignments/${batchB}`)
  await expect(page.locator('math-field, textarea, .manual-answer-editor')).toHaveCount(0)
  await page.getByRole('link', { name: '返回本批学生列表', exact: true }).click()
  await expect(page.getByText('B001 · 二批学生1', { exact: true })).toBeVisible()
  expect(mock.unexpected).toEqual([])
})

test('unavailable assignment shows an explicit error without student data', async ({ page }) => {
  const mock = await workspace(page)
  await page.goto('/grading/assignments/missing')
  await expect(page.getByText('作业不存在或无权查看', { exact: true })).toBeVisible()
  await expect(page.locator('tbody tr[data-row-key]')).toHaveCount(0)
  expect(mock.unexpected).toEqual([])
})
