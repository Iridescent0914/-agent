import { expect, test, type Page } from '@playwright/test'

const assignment = '00000000-0000-4000-8000-000000003001'
const batchId = '00000000-0000-4000-8000-000000003002'
const paper = '00000000-0000-4000-8000-000000003003'
const prefix = `/internal/stage6/assignments/${assignment}/answer-uploads`
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHZkAAAAASUVORK5CYII=', 'base64')

async function setup(page: Page, { orphan = false, noSubmission = false, running = false, identityBlocked = false } = {}) {
  let unfinished = orphan, submitted = !noSubmission, verdict = false, secondVerdict = false
  let submissionReads = 0, cancels = 0, starts = 0
  let processing = running, modelComplete = false
  const uploads: string[] = [], unexpected: string[] = []
  const operation = '00000000-0000-4000-8000-000000003004'
  const batch = () => ({ id: batchId, assignment_id: assignment, status: unfinished ? 'uploading' : 'completed',
    paper_instance_id: paper, grading_run_id: unfinished ? null : 'single-run', expected_count: 2, uploaded_count: 1,
    matched_count: 1, duplicate_count: 0, ignored_count: 0, attention_count: 0, pending_count: 0,
    synthetic: false, created_at: '2026-12-17T00:00:00Z', images: [] })
  const item = (n: number) => ({ id: `item-${n}`, question_id: `question-${n}`, order_no: n,
    question_snapshot: { question_text: `离线题目${n}`, question_type: 'fill_blank' },
    knowledge_point_snapshot: { id: 'kp', name: '离线知识点' }, grading_answer_snapshot: '1',
    grading_answer_rule_snapshot: { answer_match_type: 'numeric' }, assets: [],
    attempt: submitted ? { id: `attempt-${n}`, student_answer: noSubmission ? null : '同义答案',
      revision_no: 2, grade_status: n === 1 && modelComplete ? 'auto_confirmed' : n === 1 && verdict || n === 2 && secondVerdict ? 'teacher_confirmed' : 'needs_review',
      is_correct: n === 1 && (verdict || modelComplete) ? true : n === 2 && secondVerdict ? false : null,
      grading_details: { recognition_accepted_automatically: !noSubmission, automatic_grading_pending: { grading_run_id: 'stopped-run' },
        ...(identityBlocked && n === 1 ? { recognition_issues: [{ page_no: 2, subquestion_no: 5, blank_no: 1,
          recognition_status: 'missing', issue_code: 'PAGE_IDENTITY_MISMATCH' }] } : {}),
        ...(modelComplete && n === 1 ? { equivalence_review: { adoption_mode: 'automatic' } } : {}) } } : null })
  const detail = () => ({ paper_instance_id: paper, assignment_id: assignment, assignment_title: '恢复测试',
    student_code: 'S1', student_name: '学生1', student_id: 'student-1', instance_code: 'TEST-1', version_no: 1,
    is_active: true, can_manual_grade: true, submission_id: submitted ? 'submission-1' : null, source: submitted ? 'manual' : null,
    answer_key_update_count: 0, grading_workflow: { status: processing ? 'equivalence' : 'needs_attention', processing_item_ids: processing ? ['item-1'] : [], error_message: '自动判断已结束，请人工判分' },
    summary: { total_count: submitted ? 2 : 0, correct_count: verdict || modelComplete ? 1 : 0, incorrect_count: secondVerdict ? 1 : 0,
      needs_review_count: submitted ? 2 - Number(verdict || modelComplete) - Number(secondVerdict) : 0 }, items: [item(1), item(2)] })
  await page.context().route('**/api/v1/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname.replace('/api/v1', '')
    if (path === '/auth/me') return route.fulfill({ json: { id: 'offline-teacher', username: 'teacher', is_admin: false, auth_enabled: true } })
    if (path === prefix && req.method() === 'GET') return route.fulfill({ json: {
      assignment_id: assignment, title: '恢复测试', configuration: { provider: 'bailian', synthetic: false },
      max_images: 1000, max_file_bytes: 8388608, max_batch_bytes: 536870912, batches: [batch()],
      unfinished_uploads: unfinished ? [{ ...batch(), operation_id: operation, external_images_reviewed: true,
        uploaded_files: [{ file_index: 1, filename: 'second.png' }] }] : [],
      students: [0, 1].map(n => ({ paper_instance_id: n ? 'other-paper' : paper, student_code: `S${n + 1}`, student_name: `学生${n + 1}`,
        instance_code: `TEST-${n}`, version_no: 1, collected: true, grading_status: n ? 'unsubmitted' : 'completed',
        submission_id: n ? null : 'saved-submission', artifacts: [] })), collected_student_count: 2,
    } })
    if (path === prefix && req.method() === 'POST') {
      expect(req.postDataJSON()).toMatchObject({ operation_id: operation, expected_count: 2, external_images_reviewed: true })
      return route.fulfill({ json: batch() })
    }
    if (path === `${prefix}/${batchId}`) return route.fulfill({ json: batch() })
    if (path === `${prefix}/${batchId}/cancel`) { cancels++; unfinished = false; return route.fulfill({ json: { ...batch(), status: 'cancelled' } }) }
    if (path === `${prefix}/${batchId}/images`) {
      uploads.push(req.postDataBuffer()!.toString('utf8'))
      return route.fulfill({ json: { id: 'uploaded-photo' } })
    }
    if (path === `${prefix}/${batchId}/start-and-grade`) { starts++; unfinished = false; return route.fulfill({ json: batch() }) }
    if (path.endsWith('/grading/progress')) {
      const scoped = url.searchParams.get('paper_instance_id') === paper
      return route.fulfill({ json: { id: assignment, has_runs: !unfinished, status: scoped ? 'completed' : 'needs_attention',
        total_count: scoped ? 1 : 2, completed_count: 1, pending_count: 0, attention_count: scoped ? 0 : 1, skipped_count: 0, cancelled_count: 0,
        photo_issues: [], jobs: scoped ? [] : [{ id: 'old-job', run_id: 'older-class-run', paper_instance_id: 'other-paper',
          student_code: 'S2', student_name: '学生2', status: 'needs_attention', submission_id: null, error_message: '尚未完成批改',
          issues: [], pages: [], grading_url: '/paper-instances/other-paper/grading', recognition_url: '/paper-instances/other-paper/recognize' }],
      } })
    }
    if (path === `/paper-instances/${paper}/submission`) { submissionReads++; return route.fulfill({ json: detail() }) }
    if (path.endsWith('/accuracy-comparison')) return route.fulfill({ status: 503, json: { message: 'offline audit' } })
    if (path === `/paper-instances/${paper}/items/item-1/verdict`) {
      expect(req.postDataJSON()).toMatchObject({ is_correct: true })
      expect(req.postDataJSON().operation_id).toMatch(/^[0-9a-f-]{36}$/)
      submitted = true; verdict = true
      return route.fulfill({ json: detail() })
    }
    if (path === '/attempts/attempt-2/review') {
      expect(req.postDataJSON().is_correct).toBe(false)
      secondVerdict = true
      return route.fulfill({ json: detail() })
    }
    unexpected.push(`${req.method()} ${path}`)
    return route.fulfill({ status: 500, json: { message: 'unexpected offline request' } })
  })
  return { unexpected, counts: () => ({ submissionReads, cancels, starts }), uploads,
    completeModel: () => { processing = false; modelComplete = true } }
}

test('class progress includes unfinished classmates after the latest single-student upload', async ({ page }) => {
  const state = await setup(page)
  await page.goto(`/assignments/${assignment}/answer-uploads`)
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 1 / 2 人')
  await expect(page.getByText('S2 · 学生2', { exact: true })).toBeVisible()
  await expect(page.getByText(/本轮处理完成/)).toHaveCount(0)
  await page.goto(`/assignments/${assignment}/answer-uploads?paper_instance_id=${paper}`)
  await expect(page.getByRole('region', { name: '批改进度', exact: true })).toContainText('已完成 1 / 1 人')
  await expect(page.getByText('S2 · 学生2', { exact: true })).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('terminal model uncertainty shows manual grading and stops processing polling', async ({ page }) => {
  await page.clock.install()
  const state = await setup(page)
  await page.goto(`/paper-instances/${paper}/grading`)
  await expect(page.getByText('自动判断已结束，请人工判分', { exact: true })).toBeVisible()
  await expect(page.getByText(/模型处理中/)).toHaveCount(0)
  const initialReads = state.counts().submissionReads
  await page.clock.fastForward(10000)
  expect(state.counts().submissionReads).toBe(initialReads)
  expect(state.unexpected).toEqual([])
})

test('identity-blocked results are not presented as missing answer regions', async ({ page }) => {
  const state = await setup(page, { identityBlocked: true })
  await page.goto(`/paper-instances/${paper}/grading`)
  await expect(page.getByText(/本页编号识别未通过，暂未采用该页答案/)).toBeVisible()
  await expect(page.getByText(/答题页或作答区域缺失/)).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('active grading polls actual server state and displays the finished model result', async ({ page }) => {
  const state = await setup(page, { running: true })
  await page.goto(`/paper-instances/${paper}/grading`)
  await expect(page.getByText('模型处理中，可直接人工判分', { exact: true })).toBeVisible()
  state.completeModel()
  await expect(page.getByText('模型自动批改', { exact: true })).toBeVisible()
  await expect(page.getByText(/模型处理中/)).toHaveCount(0)
  expect(state.counts().submissionReads).toBeGreaterThan(1)
  expect(state.unexpected).toEqual([])
})

test('all extraction failures still allow per-question correct and incorrect verdicts without editing answers', async ({ page }) => {
  const state = await setup(page, { noSubmission: true })
  await page.goto(`/paper-instances/${paper}/grading`)
  await expect(page.getByText('尚无自动批改结果', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '判为正确', exact: true }).first().click()
  await expect(page.getByText('人工判定已保存，画像已更新', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '判为错误', exact: true }).nth(1).click()
  await expect(page.getByText('教师已判分', { exact: true })).toHaveCount(2)
  await expect(page.getByRole('textbox')).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('server-side unfinished upload can be cancelled without the original browser session', async ({ page }) => {
  const state = await setup(page, { orphan: true })
  await page.goto(`/assignments/${assignment}/answer-uploads`)
  await expect(page.getByText('有未完成上传：已上传 1 / 2 张', { exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBeTruthy()
  await page.getByRole('button', { name: '取消此批上传', exact: true }).click()
  await expect(page.getByText('有未完成上传：已上传 1 / 2 张', { exact: true })).toHaveCount(0)
  expect(state.counts().cancels).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('server-side upload recovery restores file indexes after photos are selected in a different order', async ({ page }) => {
  const state = await setup(page, { orphan: true })
  await page.goto(`/assignments/${assignment}/answer-uploads`)
  await page.getByRole('button', { name: '继续此批上传', exact: true }).click()
  await page.getByLabel('选择全班答题卡照片').setInputFiles(['second.png', 'first.png'].map(name => ({ name, mimeType: 'image/png', buffer: png })))
  await page.getByRole('button', { name: '继续上传并批改', exact: true }).click()
  await expect.poll(() => state.counts().starts).toBe(1)
  expect(state.uploads).toHaveLength(2)
  expect(state.uploads[0]).toContain('filename="first.png"')
  expect(state.uploads[1]).toContain('filename="second.png"')
  expect(state.unexpected).toEqual([])
})
