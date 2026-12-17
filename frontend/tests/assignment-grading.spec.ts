import { expect, test, type Page } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000251'
const runId = '00000000-0000-4000-8000-000000000252'
const prefix = `/api/v1/internal/stage6/assignments/${assignmentId}/grading`
const uploadPrefix = `/api/v1/internal/stage6/assignments/${assignmentId}/answer-uploads`
const uploadBatchId = '00000000-0000-4000-8000-000000000253'

async function workspace(page: Page, options: { matching?: boolean; loseReply?: boolean; pollFails?: boolean; students?: number;
  pageFailure?: boolean; losePageReply?: boolean } = {}) {
  let exists = false, status = 'running', operation = '', revision = 2
  let posts = 0, polls = 0, retries = 0, cancels = 0
  let failedReply = false
  let pageRetries = 0, pageRetryOperation = '', pageFailedReply = false
  const students = options.students ?? 3
  const unexpected: string[] = []
  let uploadCreated = false
  const uploadBatch = () => ({ id: uploadBatchId, assignment_id: assignmentId,
    status: exists ? 'completed' : 'uploading', expected_count: 1, uploaded_count: 1,
    matched_count: exists ? 1 : 0, duplicate_count: 0, ignored_count: 0, attention_count: 0,
    pending_count: 0, synthetic: false, created_at: '2026-12-17T04:00:00Z', images: [],
    grading_run_id: exists ? runId : null })
  const run = () => ({
    id: runId, operation_id: operation, assignment_id: assignmentId, status, revision_no: revision,
    total_count: students, completed_count: status === 'completed' ? students : status === 'needs_attention' ? students - 1 : 0,
    graded_count: status === 'completed' ? students : status === 'needs_attention' ? students - 1 : 0,
    attention_count: status === 'needs_attention' ? 1 : 0, skipped_count: 0,
    cancelled_count: status === 'cancelled' ? students : 0,
    pending_count: ['running', 'queued'].includes(status) ? students : 0,
    jobs: Array.from({ length: students }, (_, index) => ({
      id: `job-${index}`, paper_instance_id: `paper-${index}`, student_code: `S${String(index + 1).padStart(3, '0')}`,
      student_name: `示例学生${index + 1}`, status: options.pageFailure && index === 0 && !pageRetries ? 'needs_attention' : status === 'completed' ? 'completed'
        : status === 'needs_attention' ? index === 0 ? 'needs_attention' : 'completed' : status === 'cancelled' ? 'cancelled' : 'extracting',
      submission_id: status === 'completed' || (status === 'needs_attention' && index > 0) ? `submission-${index}` : null,
      error_message: status === 'needs_attention' && index === 0 ? '部分答案无法辨认，请处理异常答题页后重试' : null,
      grading_url: `/paper-instances/paper-${index}/grading`, recognition_url: `/paper-instances/paper-${index}/recognize?artifact_id=fixture`,
      summary: { correct_count: 3, incorrect_count: 1, needs_review_count: 0 },
      pages: options.pageFailure ? [
        { page_no: 1, status: 'extracted', task_id: `task-${index}-good`, task_revision_no: 3, can_retry: false, error_message: null },
        { page_no: 2, status: index === 0 && !pageRetries ? 'failed' : status === 'completed' ? 'extracted' : 'extracting',
          task_id: index === 0 && pageRetries ? 'task-retry' : `task-${index}-bad`, task_revision_no: 4,
          can_retry: index === 0 && !pageRetries, error_code: index === 0 && !pageRetries ? 'ANSWERS_UNREADABLE' : null,
          error_message: index === 0 && !pageRetries ? '第 2 页 · 第 4 题（7）第 1 空：涂改答案无法辨认。请将最终答案写清楚后重新上传本页，再重试批改。' : null },
      ] : undefined,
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
    if (path === '/api/v1/auth/me') return route.fulfill({ json: { id: 'fixture-teacher', username: '测试教师', is_admin: false, auth_enabled: true } })
    if (path.endsWith('/answer-uploads') && req.method() === 'GET') return route.fulfill({ json: {
      assignment_id: assignmentId, title: '整班自动批改检查', configuration: { provider: 'bailian', synthetic: false },
      max_images: 1000, max_file_bytes: 8388608, max_batch_bytes: 536870912,
      collected_student_count: students, batches: uploadCreated ? [uploadBatch()] : [], students: [],
    } })
    if (path === uploadPrefix && req.method() === 'POST') {
      const body = req.postDataJSON()
      if (operation) expect(body.operation_id).toBe(operation)
      operation = body.operation_id; uploadCreated = true
      return route.fulfill({ status: 201, json: uploadBatch() })
    }
    if (path === `${uploadPrefix}/${uploadBatchId}` && req.method() === 'GET') return route.fulfill({ json: uploadBatch() })
    if (path === `${uploadPrefix}/${uploadBatchId}/images` && req.method() === 'POST') return route.fulfill({ json: { id: 'photo-1' } })
    if (path === prefix && req.method() === 'GET') return route.fulfill({ json: overview() })
    if (path === `${uploadPrefix}/${uploadBatchId}/start-and-grade` && req.method() === 'POST') {
      posts++
      const body = req.postDataJSON()
      expect(Object.keys(body).sort()).toEqual(['external_processing_authorized', 'paper_instance_id'])
      expect(body.external_processing_authorized).toBe(true)
      expect(body.paper_instance_id).toBeNull()
      exists = true
      if (options.loseReply && !failedReply) {
        failedReply = true
        return route.fulfill({ status: 503, json: { message: '请求结果暂未知，请重试' } })
      }
      return route.fulfill({ status: 201, json: uploadBatch() })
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
    if (path === `${prefix}/runs/${runId}/jobs/job-0/pages/2/retry-extraction` && req.method() === 'POST') {
      const body = req.postDataJSON()
      expect(body.expected_task_id).toBe('task-0-bad')
      expect(body.expected_task_revision_no).toBe(4)
      if (pageRetryOperation) expect(body.operation_id).toBe(pageRetryOperation)
      pageRetryOperation = body.operation_id
      pageRetries = 1
      if (options.losePageReply && !pageFailedReply) {
        pageFailedReply = true
        return route.fulfill({ status: 503, json: { message: '重新提取请求结果暂未知' } })
      }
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
  await expect(page.getByRole('heading', { name: '整班自动批改检查 · 上传并批改' })).toBeVisible()
  await page.getByLabel('选择全班答题卡照片').setInputFiles({ name: 'answer.png', mimeType: 'image/png',
    buffer: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHZkAAAAASUVORK5CYII=', 'base64') })
  await page.getByRole('checkbox', { name: /已核对照片并遮挡/ }).check()
  return {
    counts: () => ({ posts, polls, retries, cancels, pageRetries }), unexpected,
    complete: (needsAttention = false) => { status = needsAttention ? 'needs_attention' : 'completed'; revision++ },
  }
}

test('one click grades the entire class across table pages with no review dialogs', async ({ page }, testInfo) => {
  const state = await workspace(page, { students: 51 })
  const button = page.getByRole('button', { name: '上传并批改', exact: true })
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
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  await page.reload()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  state.complete()
  await expect(page.getByText('完成 3 人', { exact: true })).toBeVisible()
  expect(state.counts().posts).toBe(1)
})

test('a lost start response retries the same operation and only exceptions need attention', async ({ page }) => {
  const state = await workspace(page, { loseReply: true })
  const button = page.getByRole('button', { name: '上传并批改', exact: true })
  await button.click()
  await expect(page.getByText('请求结果暂未知，请重试')).toBeVisible()
  await page.getByRole('button', { name: '继续上传并批改', exact: true }).click()
  state.complete(true)
  await expect(page.getByText('部分答案无法辨认，请处理异常答题页后重试')).toBeVisible()
  await page.getByRole('button', { name: '重试批改异常', exact: true }).click()
  await expect(page.getByText('正在后台批改，进度会自动更新。可离开页面，稍后回来查看结果。')).toBeVisible()
  state.complete()
  await expect(page.getByText('完成 3 人', { exact: true })).toBeVisible()
  expect(state.counts().retries).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('matching must finish first and running grading can be stopped', async ({ page }) => {
  await workspace(page, { matching: true })
  await expect(page.getByRole('button', { name: '全部批改', exact: true })).toHaveCount(0)
  await expect(page.getByText('照片正在上传或匹配，请完成后再批改。')).toBeVisible()
  const state = await workspace(page)
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await page.getByRole('button', { name: '停止后续批改' }).click()
  await expect(page.getByRole('button', { name: '停止后续批改' })).toHaveCount(0)
  expect(state.counts().cancels).toBe(1)
})

test('progress errors stop polling without repeating paid actions', async ({ page }) => {
  const state = await workspace(page, { pollFails: true })
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await expect(page.getByText('批改进度暂时无法读取，后台会继续处理，请稍后刷新。')).toBeVisible()
  expect(state.counts().posts).toBe(1)
  const polls = state.counts().polls
  expect(polls).toBeGreaterThanOrEqual(3)
  expect(polls).toBeLessThanOrEqual(4)
  await page.waitForTimeout(2500)
  expect(state.counts().polls).toBe(polls)
})

test('failed page can be reextracted while classmates run and successful pages have no review action', async ({ page }, testInfo) => {
  const state = await workspace(page, { pageFailure: true })
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await expect(page.getByText('答题页 1 · 提取完成').first()).toBeVisible()
  const retry = page.getByRole('button', { name: '重新提取 S001 第 2 页' })
  await expect(retry).toBeEnabled()
  await expect(page.getByRole('button', { name: /重新提取/ })).toHaveCount(1)
  await expect(page.getByRole('link', { name: '查看答题卡' })).toHaveCount(0)
  await expect(page.getByText('第 2 页 · 第 4 题（7）第 1 空：涂改答案无法辨认。请将最终答案写清楚后重新上传本页，再重试批改。', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: '重新上传答题卡' })).toHaveAttribute('href', '/paper-instances/paper-0/recognize?artifact_id=fixture&page_no=2')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
  await page.locator('.ant-card').filter({ has: retry }).screenshot({ path: testInfo.outputPath('page-retry.png') })
  await retry.click()
  await expect(retry).toHaveCount(0)
  await expect(page.getByRole('link', { name: '重新上传答题卡' })).toHaveCount(0)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  state.complete()
  await expect(page.getByText('完成 3 人', { exact: true })).toBeVisible()
  expect(state.counts()).toMatchObject({ posts: 1, retries: 0, pageRetries: 1 })
  expect(state.unexpected).toEqual([])
})

test('a lost page retry reply refreshes progress without repeating extraction', async ({ page }) => {
  const state = await workspace(page, { pageFailure: true, losePageReply: true })
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await page.getByRole('button', { name: '重新提取 S001 第 2 页' }).click()
  await expect(page.getByText('答题页 2 · 提取中').first()).toBeVisible()
  await expect(page.getByRole('button', { name: /重新提取/ })).toHaveCount(0)
  await page.reload()
  expect(state.counts().pageRetries).toBe(1)
  expect(state.counts().posts).toBe(1)
})
