import { expect, test, type Page } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000001201'
const batchId = '00000000-0000-4000-8000-000000001202'
const runId = '00000000-0000-4000-8000-000000001203'
const timestamp = '2026-12-17T00:00:00Z'

async function workspace(page: Page, options: { restore?: boolean; pollFailure?: boolean; mode?: string; conflict?: boolean; legacy?: boolean; autoResume?: boolean } = {}) {
  let exists = !!options.restore, started = !!options.restore && !options.legacy, mode = options.mode ?? 'running', reads = 0, writes = 0, calls = 0, overviewReads = 0
  let chosen = false
  const unexpected: string[] = []
  const students = Array.from({ length: 10 }, (_, index) => ({
    paper_instance_id: `paper-${index}`, student_code: `S${index + 1}`, student_name: `学生${index + 1}`,
    instance_code: `TEST-${index}`, version_no: 1, collected: index < 8,
    artifacts: [{ artifact_id: `artifact-${index}`, artifact_code: `ART-${index}`, total_pages: 2,
      uploaded_count: index < 8 ? 2 : 1, missing_page_nos: index < 8 ? [] : [2], recognition_url: `/paper-instances/paper-${index}/recognize` }],
  }))
  const batch = () => ({ id: batchId, assignment_id: assignmentId, grading_run_id: started ? runId : null,
    auto_resume_pending: !!options.autoResume && !started,
    status: options.conflict && !chosen ? 'needs_attention' : started || options.legacy ? 'completed' : 'uploading',
    expected_count: 18, uploaded_count: 18,
    matched_count: options.conflict && !chosen ? 17 : 18, duplicate_count: 0, ignored_count: 0,
    attention_count: options.conflict && !chosen ? 1 : 0, pending_count: 0,
    synthetic: false, created_at: timestamp, images: options.conflict && !chosen ? [{
      id: 'conflict-photo', filename: '重复的答题卡.png', status: 'needs_attention', revision_no: 3,
      error_message: '同一答题页有多张不同照片，请选择使用哪一张', can_use: true,
    }] : [],
  })
  const run = () => ({ id: runId, status: mode === 'retrying' ? 'running' : mode,
    workflow_status: mode, total_count: 10, completed_count: mode === 'completed' ? 10 : 8,
    pending_count: mode === 'needs_attention' || mode === 'completed' ? 0 : 2,
    attention_count: mode === 'needs_attention' ? 2 : 0, skipped_count: 0, cancelled_count: 0,
    retrying_count: mode === 'retrying' ? 1 : 0, graded_count: 9,
    jobs: students.map((student, index) => ({ ...student, id: `job-${index}`,
      status: mode === 'completed' || index < 8 ? 'completed' : 'needs_attention',
      submission_id: index < 9 ? `submission-${index}` : null,
      error_message: index === 9 ? '答题卡缺页，请补齐对应照片' : null,
      grading_url: `/paper-instances/paper-${index}/grading`, recognition_url: `/paper-instances/paper-${index}/recognize`,
      issues: index === 8 ? [{ page_no: 2, order_no: 4, subquestion_no: 2, blank_no: 1,
        message: '涂改答案无法辨认', advice: '已保存其他题目的成绩，请直接人工判定本题对错。' }] : [],
      pages: [],
    })),
  })
  await page.context().route('**/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.replace('/api/v1', '')
    const prefix = `/internal/stage6/assignments/${assignmentId}/answer-uploads`
    if (path === '/auth/me') return route.fulfill({ json: { id: 'offline-teacher', username: '测试教师', is_admin: false, auth_enabled: true } })
    if (request.method() !== 'GET') writes++
    if (path === prefix && request.method() === 'GET') {
      overviewReads++
      return route.fulfill({ json: {
      assignment_id: assignmentId, title: '流程摘要测试', configuration: { provider: 'bailian', synthetic: false },
      max_images: 1000, max_file_bytes: 8388608, max_batch_bytes: 536870912,
      collected_student_count: mode === 'completed' || options.legacy ? 10 : 8,
      students: students.map((student, index) => ({ ...student,
        collected: mode === 'completed' || options.legacy || student.collected,
        submission_id: mode === 'completed' || index < 8 ? `submission-${index}` : null,
        grading_status: mode === 'completed' || index < 8 ? 'completed' : 'unsubmitted',
      })),
      batches: exists ? [batch()] : [],
    } }) }
    if (path === prefix && request.method() === 'POST') { exists = true; return route.fulfill({ status: 201, json: { ...batch(), grading_run_id: null, status: 'uploading' } }) }
    if (path === `${prefix}/${batchId}`) return route.fulfill({ json: batch() })
    if (path === `${prefix}/${batchId}/images`) return route.fulfill({ json: { id: 'photo' } })
    if (path === `${prefix}/${batchId}/start-and-grade`) { calls++; started = true; return route.fulfill({ json: batch() }) }
    if (path === `${prefix}/${batchId}/images/conflict-photo/use`) {
      expect(request.postDataJSON()).toEqual({ expected_revision_no: 3 })
      chosen = true; mode = 'running'
      return route.fulfill({ json: batch() })
    }
    if (path === '/attempts/manual-attempt/review') {
      expect(request.postDataJSON().is_correct).toBe(true)
      mode = 'completed'
      return route.fulfill({ json: submission() })
    }
    if (path === '/paper-instances/paper-8/submission') return route.fulfill({ json: submission() })
    if (path === '/paper-instances/paper-8/accuracy-comparison') return route.fulfill({ status: 503, json: { message: '离线测试' } })
    if (path === `/internal/stage6/assignments/${assignmentId}/grading/progress`) {
      reads++
      if (options.pollFailure) return route.fulfill({ status: 503, json: { message: '暂不可用' } })
      return route.fulfill({ json: { ...run(), has_runs: started } })
    }
    unexpected.push(path)
    return route.fulfill({ status: 500, json: { message: '未配置的离线请求' } })
  })
  await page.goto(`/assignments/${assignmentId}/answer-uploads`)
  await expect(page.getByRole('heading', { name: '流程摘要测试 · 上传并批改' })).toBeVisible()
  function submission() {
    const confirmed = mode === 'completed'
    return { paper_instance_id: 'paper-8', assignment_id: assignmentId, assignment_title: '流程摘要测试',
      student_name: '学生9', student_code: 'S9', student_id: 'student-8', instance_code: 'TEST-8', version_no: 1,
      is_active: true, submission_id: 'submission-8', source: 'image', answer_key_update_count: 0,
      summary: { total_count: 1, correct_count: confirmed ? 1 : 0, incorrect_count: 0, needs_review_count: confirmed ? 0 : 1 },
      items: [{ id: 'item-8', question_id: 'question-8', order_no: 4,
        question_snapshot: { question_text: '离线题目', question_type: 'fill_blank' },
        knowledge_point_snapshot: { id: 'knowledge-8', name: '离线知识点' },
        grading_answer_rule_snapshot: { answer_match_type: 'exact' }, grading_answer_snapshot: '1',
        assets: [], attempt: { id: 'manual-attempt', student_answer: null, revision_no: 1,
          grade_status: confirmed ? 'teacher_confirmed' : 'needs_review', is_correct: confirmed ? true : null,
          grading_details: { recognition_issues: [{ page_no: 2, subquestion_no: 2, blank_no: 1, recognition_status: 'ambiguous' }] } } }],
    }
  }
  return { setMode: (value: string) => { mode = value }, resume: () => { started = true }, counts: () => ({ reads, writes, calls, overviewReads }), unexpected }
}

test('one upload action shows three summaries and hides normal student/photo details', async ({ page }) => {
  const state = await workspace(page)
  await expect(page.locator('.page-stack button')).toHaveCount(1)
  await page.getByLabel('选择全班答题卡照片').setInputFiles({ name: 'photo.png', mimeType: 'image/png', buffer: Buffer.from('fixture') })
  await page.getByRole('checkbox', { name: /已核对照片并遮挡/ }).check()
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 8 / 10 人')
  await expect(page.getByRole('region', { name: '答题卡收齐情况', exact: true })).toContainText('8 / 10 人')
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 18 张')
  await expect(page.locator('table, .ant-select')).toHaveCount(0)
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  await expect(page.getByText('S1 · 学生1', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /刷新|全部批改|重试批改异常|停止后续/ })).toHaveCount(0)
  await expect(page.getByLabel('选择全班答题卡照片')).toBeDisabled()
  expect(state.counts().calls).toBe(1)
  expect(state.unexpected).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
})

test('automatic retry stays in progress and success leaves no exception list', async ({ page }) => {
  const state = await workspace(page, { restore: true })
  state.setMode('retrying')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('自动重试中')
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  state.setMode('completed')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  expect(state.counts().writes).toBe(0)
})

test('final exceptions contain only affected students, coordinates and handling advice', async ({ page }, testInfo) => {
  const state = await workspace(page, { restore: true })
  state.setMode('needs_attention')
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  await expect(page.getByText('S9 · 学生9', { exact: true })).toBeVisible()
  await expect(page.getByText('第 2 页 · 第 4 题（2）第 1 空：涂改答案无法辨认', { exact: true })).toBeVisible()
  await expect(page.locator('a[href="/paper-instances/paper-8/grading"]')).toHaveText('人工判对／错')
  await expect(page.locator('a[href="/paper-instances/paper-9/grading"]')).toHaveText('人工判对／错')
  await expect(page.getByText('缺答题页 2，请补齐对应照片后继续。', { exact: true })).toBeVisible()
  await expect(page.getByText('S1 · 学生1', { exact: true })).toHaveCount(0)
  await expect(page.locator('table')).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
  await page.screenshot({ path: testInfo.outputPath('compact-workflow.png'), fullPage: true })
  expect(state.unexpected).toEqual([])
})

test('manual resolution updates progress and collection automatically without reloading', async ({ page }) => {
  const state = await workspace(page, { restore: true, mode: 'needs_attention' })
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  await expect.poll(() => state.counts().overviewReads).toBeGreaterThanOrEqual(3)
  state.setMode('completed')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect(page.getByRole('region', { name: '答题卡收齐情况', exact: true })).toContainText('10 / 10 人')
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  expect(state.counts().writes).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('choosing a conflicting photo resumes grading immediately without reloading', async ({ page }) => {
  const state = await workspace(page, { restore: true, mode: 'needs_attention', conflict: true })
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '使用这张照片', exact: true }).click()
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('处理中', { timeout: 3000 })
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  state.setMode('completed')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  expect(state.counts().writes).toBe(1)
  expect(state.counts().calls).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('returning to a settled page rereads progress with no paid action', async ({ page }) => {
  const state = await workspace(page, { restore: true, mode: 'completed' })
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect.poll(() => state.counts().overviewReads).toBeGreaterThanOrEqual(3)
  state.setMode('needs_attention')
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible({ timeout: 3000 })
  expect(state.counts().writes).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('cross-tab invalidations only refresh the current teacher and assignment', async ({ page }) => {
  const state = await workspace(page, { restore: true, mode: 'completed' })
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect.poll(() => state.counts().overviewReads).toBeGreaterThanOrEqual(3)
  await page.clock.install()
  const send = (key: string) => page.evaluate(key => window.dispatchEvent(new StorageEvent('storage', { key, newValue: 'changed' })), key)
  const before = state.counts().reads
  await send(`math-agent:private:another-teacher:grading-progress:${assignmentId}`)
  await send('math-agent:private:offline-teacher:grading-progress:another-assignment')
  await page.clock.runFor(200)
  expect(state.counts().reads).toBe(before)
  state.setMode('needs_attention')
  await send(`math-agent:private:offline-teacher:grading-progress:${assignmentId}`)
  await page.clock.runFor(200)
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  expect(state.counts().writes).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('a manual verdict in another tab synchronizes the assignment summary', async ({ page, context }) => {
  const state = await workspace(page, { restore: true, mode: 'needs_attention' })
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  const manual = await context.newPage()
  await manual.goto('/paper-instances/paper-8/grading')
  await manual.getByRole('button', { name: '判为正确', exact: true }).click()
  await expect(manual.getByText('教师已判分', { exact: true })).toBeVisible()
  await page.bringToFront()
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人', { timeout: 3000 })
  await expect(page.getByRole('region', { name: '答题卡收齐情况', exact: true })).toContainText('10 / 10 人')
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  expect(state.counts().writes).toBe(1)
  expect(state.counts().calls).toBe(0)
  expect(state.unexpected).toEqual([])
  await manual.close()
})

test('read failures show an automatic reconnection hint without starting paid work', async ({ page }) => {
  const state = await workspace(page, { restore: true, pollFailure: true })
  await expect(page.getByText('进度暂时无法读取，后台会继续处理，页面将自动重新连接。', { exact: true })).toBeVisible({ timeout: 15000 })
  expect(state.counts().reads).toBeGreaterThanOrEqual(3)
  expect(state.counts().writes).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('legacy matched photos never imply grading success and continue without reuploading', async ({ page }) => {
  const state = await workspace(page, { restore: true, legacy: true })
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 18 张')
  await expect(page.getByRole('region', { name: '答题卡收齐情况', exact: true })).toContainText('10 / 10 人')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已有成绩 8 / 10 人 · 2 人未批改')
  await expect(page.getByText('本轮处理完成，无需人工处理。完整成绩可返回本批学生列表查看。', { exact: true })).toHaveCount(0)
  await expect(page.getByText('照片已匹配，但仍有 2 份作业尚未批改', { exact: true })).toBeVisible()
  expect(state.counts().writes).toBe(0)
  await page.getByRole('button', { name: '继续批改未完成作业', exact: true }).click()
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('处理中')
  expect(state.counts().calls).toBe(1)
  expect(state.counts().writes).toBe(1) // Only the handoff; no upload/image requests.
  state.setMode('completed')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect(page.getByRole('button', { name: '继续批改未完成作业', exact: true })).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('legacy batches with all grades saved show completion without restarting grading', async ({ page }) => {
  const state = await workspace(page, { restore: true, legacy: true, mode: 'completed' })
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('完成 · 已有成绩 10 / 10 人')
  await expect(page.getByText('本轮处理完成，无需人工处理。完整成绩可返回本批学生列表查看。', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '继续批改未完成作业', exact: true })).toHaveCount(0)
  expect(state.counts().writes).toBe(0)
  expect(state.counts().reads).toBeGreaterThan(0)
  expect(state.unexpected).toEqual([])
})

test('resolved legacy photos automatically continue the existing grading task without another click', async ({ page }) => {
  const state = await workspace(page, { restore: true, legacy: true, autoResume: true })
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('正在自动继续批改 · 已有成绩 8 / 10 人')
  await expect(page.getByRole('button', { name: '继续批改未完成作业', exact: true })).toHaveCount(0)
  await expect(page.getByLabel('选择全班答题卡照片')).toBeDisabled()
  state.resume() // The backend worker associates the old authorized run.
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('处理中')
  state.setMode('completed')
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 10 / 10 人')
  await expect(page.getByText('需要人工处理', { exact: true })).toHaveCount(0)
  expect(state.counts().writes).toBe(0)
  expect(state.counts().calls).toBe(0)
  expect(state.unexpected).toEqual([])
})
