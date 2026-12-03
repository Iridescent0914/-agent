import { expect, test, type Page } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000251'
const runId = '00000000-0000-4000-8000-000000000252'
const prefix = `/api/v1/internal/stage6/assignments/${assignmentId}/grading`

async function workspace(page: Page, options: { matching?: boolean; loseReply?: boolean; pollFails?: boolean; students?: number } = {}) {
  let exists = false, status = 'running', operation = '', revision = 2
  let posts = 0, polls = 0, retries = 0, cancels = 0
  let failedReply = false
  const students = options.students ?? 3
  const unexpected: string[] = []
  const run = () => ({
    id: runId, operation_id: operation, assignment_id: assignmentId, status, revision_no: revision,
    total_count: students, completed_count: status === 'completed' ? students : status === 'needs_attention' ? students - 1 : 0,
    graded_count: status === 'completed' ? students : status === 'needs_attention' ? students - 1 : 0,
    attention_count: status === 'needs_attention' ? 1 : 0, skipped_count: 0,
    cancelled_count: status === 'cancelled' ? students : 0,
    pending_count: ['running', 'queued'].includes(status) ? students : 0,
    jobs: Array.from({ length: students }, (_, index) => ({
      id: `job-${index}`, paper_instance_id: `paper-${index}`, student_code: `S${String(index + 1).padStart(3, '0')}`,
      student_name: `示例学生${index + 1}`, status: status === 'completed' ? 'completed'
        : status === 'needs_attention' ? index === 0 ? 'needs_attention' : 'completed' : status === 'cancelled' ? 'cancelled' : 'extracting',
      submission_id: status === 'completed' || (status === 'needs_attention' && index > 0) ? `submission-${index}` : null,
      error_message: status === 'needs_attention' && index === 0 ? '部分答案无法辨认，请处理异常答题页后重试' : null,
      grading_url: `/paper-instances/paper-${index}/grading`, recognition_url: `/paper-instances/paper-${index}/recognize?artifact_id=fixture`,
      summary: { correct_count: 3, incorrect_count: 1, needs_review_count: 0 },
    })),
  })
  const overview = () => ({
    ready_count: exists && status === 'completed' ? 0 : students, student_count: students,
    matching_in_progress: !!options.matching, can_start: !options.matching && !exists,
    configuration: { real_provider_available: true }, active_run_id: exists && status === 'running' ? runId : null,
    runs: exists ? [{ id: runId, status, created_at: '2026-12-02T04:00:00Z' }] : [],
  })
  await page.route('**/api/v1/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path.endsWith('/answer-uploads') && req.method() === 'GET') return route.fulfill({ json: {
      assignment_id: assignmentId, title: '整班自动批改检查', configuration: { provider: 'bailian', synthetic: false },
      max_images: 1000, max_file_bytes: 8388608, max_batch_bytes: 536870912,
      collected_student_count: students, batches: [], students: [],
    } })
    if (path === prefix && req.method() === 'GET') return route.fulfill({ json: overview() })
    if (path === `${prefix}/runs` && req.method() === 'POST') {
      posts++
      const body = req.postDataJSON()
      expect(Object.keys(body).sort()).toEqual(['external_processing_authorized', 'operation_id'])
      expect(body.external_processing_authorized).toBe(true)
      if (operation) expect(body.operation_id).toBe(operation)
      operation = body.operation_id; exists = true
      if (options.loseReply && !failedReply) {
        failedReply = true
        return route.fulfill({ status: 503, json: { message: '请求结果暂未知，请重试' } })
      }
      return route.fulfill({ status: 201, json: run() })
    }
    if (path === `${prefix}/runs/${runId}` && req.method() === 'GET') {
      polls++
      if (options.pollFails) return route.fulfill({ status: 503, json: { message: '进度暂不可用' } })
      return route.fulfill({ json: run() })
    }
    if (path === `${prefix}/runs/${runId}/retry` && req.method() === 'POST') {
      retries++; expect(req.postDataJSON().expected_revision_no).toBe(revision)
      status = 'running'; revision++
      return route.fulfill({ json: run() })
    }
    if (path === `${prefix}/runs/${runId}/cancel` && req.method() === 'POST') {
      cancels++; expect(req.postDataJSON().expected_revision_no).toBe(revision)
      status = 'cancelled'; revision++
      return route.fulfill({ json: run() })
    }
    unexpected.push(`${req.method()} ${path}`)
    return route.fulfill({ status: 404, json: { message: 'unexpected' } })
  })
  await page.goto(`/assignments/${assignmentId}/answer-uploads`)
  await expect(page.getByRole('heading', { name: '整班自动批改检查 · 批量上传答题卡' })).toBeVisible()
  return {
    counts: () => ({ posts, polls, retries, cancels }), unexpected,
    complete: (needsAttention = false) => { status = needsAttention ? 'needs_attention' : 'completed'; revision++ },
  }
}

test('one click grades the entire class across table pages with no review dialogs', async ({ page }, testInfo) => {
  const state = await workspace(page, { students: 51 })
  const button = page.getByRole('button', { name: '全部批改', exact: true })
  await expect(button).toBeEnabled()
  await button.click()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  await expect(button).toBeDisabled()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  state.complete()
  await expect(page.getByText('完成 51 人', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: '查看成绩' }).first()).toHaveAttribute('href', '/paper-instances/paper-0/grading')
  expect(state.counts().posts).toBe(1)
  expect(state.unexpected).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
  await page.locator('.ant-card').filter({ has: button }).screenshot({ path: testInfo.outputPath('batch-grading.png') })
})

test('reloading resumes progress with GET and does not repeat the grading action', async ({ page }) => {
  const state = await workspace(page)
  await page.getByRole('button', { name: '全部批改', exact: true }).click()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  await page.reload()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  state.complete()
  await expect(page.getByText('完成 3 人', { exact: true })).toBeVisible()
  expect(state.counts().posts).toBe(1)
})

test('a lost start response retries the same operation and only exceptions need attention', async ({ page }) => {
  const state = await workspace(page, { loseReply: true })
  const button = page.getByRole('button', { name: '全部批改', exact: true })
  await button.click()
  await expect(page.getByText('请求结果暂未知，请重试')).toBeVisible()
  await button.click()
  state.complete(true)
  await expect(page.getByText('部分答案无法辨认，请处理异常答题页后重试')).toBeVisible()
  await page.getByRole('button', { name: '重试异常批改' }).click()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  state.complete()
  await expect(page.getByText('完成 3 人', { exact: true })).toBeVisible()
  expect(state.counts().retries).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('matching must finish first and running grading can be stopped', async ({ page }) => {
  await workspace(page, { matching: true })
  await expect(page.getByRole('button', { name: '全部批改', exact: true })).toBeDisabled()
  await expect(page.getByText('照片正在上传或匹配，请完成后再批改。')).toBeVisible()
  const state = await workspace(page)
  await page.getByRole('button', { name: '全部批改', exact: true }).click()
  await page.getByRole('button', { name: '停止后续批改' }).click()
  await expect(page.getByRole('button', { name: '停止后续批改' })).toHaveCount(0)
  expect(state.counts().cancels).toBe(1)
})

test('progress errors stop polling without repeating paid actions', async ({ page }) => {
  const state = await workspace(page, { pollFails: true })
  await page.getByRole('button', { name: '全部批改', exact: true }).click()
  await expect(page.getByText('批改进度暂时无法读取，后台会继续处理，请稍后刷新。')).toBeVisible()
  expect(state.counts().posts).toBe(1)
  expect(state.counts().polls).toBe(3)
})
