import { expect, test, type Page } from '@playwright/test'

const assignmentId = '00000000-0000-4000-8000-000000000151'
const batchId = '00000000-0000-4000-8000-000000000152'
const paperId = '00000000-0000-4000-8000-000000000153'
const artifactId = '00000000-0000-4000-8000-000000000154'
const prefix = `/api/v1/internal/stage6/assignments/${assignmentId}/answer-uploads`
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHZkAAAAASUVORK5CYII=', 'base64')
const photo = (name: string) => ({ name, mimeType: 'image/png', buffer: png })

async function workspace(page: Page, { failUpload = false, loseStart = false, conflict = false, pollFails = false, single = false } = {}) {
  let status = conflict ? 'needs_attention' : 'uploading'
  let exists = conflict
  let uploaded = conflict ? 2 : 0
  let uploadPosts = 0, createPosts = 0, startPosts = 0, detailGets = 0, usePosts = 0
  let operationId: string | undefined
  const unexpected: string[] = []
  let firstFailure = failUpload, startFailure = loseStart
  const image = (index: number) => ({
    id: `photo-${index}`, file_index: index, filename: `学生${index + 1}.png`, status: conflict && usePosts === 0 ? 'needs_attention' : index === 1 && usePosts ? 'ignored' : 'matched',
    revision_no: 5, attempt_count: 1, error_code: conflict && usePosts === 0 ? 'DUPLICATE_PAGE' : null,
    error_message: conflict && usePosts === 0 ? '同一答题页有多张不同照片，请选择使用哪一张' : null,
    observed_identity: { instance_code: 'PAPER-S001', page_no: 1, total_pages: 1 },
    paper_instance_id: paperId, artifact_id: artifactId, page_no: 1,
    image_url: `${prefix}/${batchId}/images/photo-${index}`,
    can_retry: conflict && usePosts === 0, can_use: conflict && usePosts === 0, can_ignore: conflict && usePosts === 0,
  })
  const batch = () => ({
    id: batchId, assignment_id: assignmentId, status, expected_count: 2, uploaded_count: uploaded,
    paper_instance_id: single ? paperId : null,
    matched_count: status === 'completed' ? conflict ? 1 : 2 : 0,
    duplicate_count: 0, ignored_count: usePosts ? 1 : 0, attention_count: status === 'needs_attention' ? 2 : 0,
    pending_count: ['queued', 'running'].includes(status) ? 2 : 0,
    synthetic: false, created_at: '2026-12-02T02:00:00Z',
    images: status === 'completed' || status === 'needs_attention' ? [image(0), image(1)] : [],
  })
  const overview = () => ({
    assignment_id: assignmentId, title: '12月2日数学作业',
    configuration: { provider: 'bailian', synthetic: false, error_code: null },
    max_images: 1000, max_file_bytes: 8388608, max_batch_bytes: 536870912,
    budget: { calls: 0, max_calls: 300, estimated_cost_cny: 0, max_budget_cny: 10 },
    batches: exists ? [batch()] : [], collected_student_count: status === 'completed' ? 1 : 0,
    students: [{ paper_instance_id: paperId, student_code: 'S001', student_name: '示例学生',
      instance_code: 'PAPER-S001', version_no: 1, collected: status === 'completed',
      artifacts: [{ artifact_id: artifactId, artifact_code: 'A001', total_pages: 1,
        uploaded_count: status === 'completed' ? 1 : 0, missing_page_nos: status === 'completed' ? [] : [1],
        recognition_url: `/paper-instances/${paperId}/recognize?artifact_id=${artifactId}` }] }],
  })
  await page.route('**/api/v1/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/api/v1/auth/me') return route.fulfill({ json: { id: 'fixture-teacher', username: '测试教师', is_admin: false, auth_enabled: true } })
    if (path.endsWith('/grading/progress')) return route.fulfill({ json: { has_runs: false, status: 'needs_attention',
      total_count: 1, completed_count: 0, pending_count: 0, attention_count: 1, skipped_count: 0, cancelled_count: 0, jobs: [] } })
    if (path.endsWith('/grading') && req.method() === 'GET') return route.fulfill({ json: {
      ready_count: status === 'completed' ? 1 : 0, student_count: 1,
      matching_in_progress: ['uploading', 'queued', 'running'].includes(status), can_start: status === 'completed',
      configuration: { real_provider_available: true }, runs: [], active_run_id: null,
    } })
    if (path === prefix) {
      if (req.method() === 'POST') {
        createPosts++
        const body = req.postDataJSON()
        expect(body.expected_count).toBe(2)
        expect(body.external_images_reviewed).toBe(true)
        if (operationId) expect(body.operation_id).toBe(operationId)
        operationId = body.operation_id
        exists = true
        return route.fulfill({ status: 201, json: batch() })
      }
      return route.fulfill({ json: overview() })
    }
    if (path === `${prefix}/${batchId}`) {
      detailGets++
      if (pollFails && startPosts) return route.fulfill({ status: 503, json: { message: '进度网络失败' } })
      if (status === 'queued' && !loseStart) status = 'completed'
      return route.fulfill({ json: batch() })
    }
    if (path === `${prefix}/${batchId}/images` && req.method() === 'POST') {
      uploadPosts++
      if (firstFailure && uploadPosts === 2) {
        firstFailure = false
        return route.fulfill({ status: 503, json: { message: '第二张照片暂时上传失败' } })
      }
      uploaded = Math.min(2, uploaded + 1)
      return route.fulfill({ json: { id: `photo-${uploadPosts}`, reused: uploadPosts > 2 } })
    }
    if (path === `${prefix}/${batchId}/start-and-grade`) {
      expect(req.postDataJSON()).toEqual({ external_processing_authorized: true, paper_instance_id: single ? paperId : null })
      startPosts++; status = 'queued'
      if (startFailure) {
        startFailure = false
        return route.fulfill({ status: 503, json: { message: '启动请求结果暂未知' } })
      }
      if (loseStart) status = 'completed'
      return route.fulfill({ json: batch() })
    }
    if (path === `${prefix}/${batchId}/images/photo-0/use`) {
      usePosts++
      expect(req.postDataJSON().expected_revision_no).toBe(5)
      status = 'completed'
      return route.fulfill({ json: batch() })
    }
    if (path === `${prefix}/${batchId}/cancel`) { status = 'cancelled'; return route.fulfill({ json: batch() }) }
    if (path.includes('/images/photo-') && req.method() === 'GET') return route.fulfill({ contentType: 'image/png', body: png })
    unexpected.push(`${req.method()} ${path}`)
    return route.fulfill({ status: 404, json: { message: 'unexpected request' } })
  })
  await page.goto(`/assignments/${assignmentId}/answer-uploads${single ? `?paper_instance_id=${paperId}` : ''}`)
  await expect(page.getByRole('heading', { name: '12月2日数学作业 · 上传并批改' })).toBeVisible()
  await expect(page.getByRole('link', { name: '返回本批学生列表', exact: true })).toHaveAttribute('href', `/grading/assignments/${assignmentId}`)
  return { counts: () => ({ uploadPosts, createPosts, startPosts, detailGets, usePosts }), unexpected }
}

async function choose(page: Page) {
  // Names intentionally have no correspondence to a student or page order.
  await page.getByLabel('选择全班答题卡照片').setInputFiles([photo('杂乱照片B.png'), photo('杂乱照片A.png')])
  await page.getByRole('checkbox', { name: /已核对照片并遮挡/ }).check()
}

test('one selection uploads all photos, matches in background and links to exact artifact', async ({ page }) => {
  const state = await workspace(page)
  await choose(page)
  await expect(page.getByRole('button', { name: '全部批改', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '上传并批改' }).click()
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 2 张')
  await expect(page.getByRole('link', { name: '查看答题卡' })).toHaveCount(0)
  expect(state.counts().uploadPosts).toBe(2)
  expect(state.counts().startPosts).toBe(1)
  expect(state.unexpected).toEqual([])
  expect(await page.evaluate(id => localStorage.getItem(`math-agent:private:fixture-teacher:answer-card-upload:${id}`), assignmentId)).toBeNull()
})

test('single student entry keeps its scope in the upload-and-grade request', async ({ page }) => {
  const state = await workspace(page, { single: true })
  await page.getByLabel('选择学生答题卡照片').setInputFiles([photo('page-1.png'), photo('page-2.png')])
  await page.getByRole('checkbox', { name: /已核对照片并遮挡/ }).check()
  await page.getByRole('button', { name: '上传并批改', exact: true }).click()
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 2 张')
  await expect(page.getByLabel('选择批改批次')).toHaveCount(0)
  expect(state.counts().startPosts).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('interrupted upload keeps operation and file indexes for a safe retry', async ({ page }) => {
  const state = await workspace(page, { failUpload: true })
  await choose(page)
  await page.getByRole('button', { name: '上传并批改' }).click()
  await expect(page.getByText('第二张照片暂时上传失败')).toBeVisible()
  expect(state.counts().startPosts).toBe(0)
  await page.getByRole('button', { name: '继续上传并批改' }).click()
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 2 张')
  expect(state.counts().createPosts).toBe(2)
  expect(state.counts().startPosts).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('lost start response replays same operation without uploading photos again', async ({ page }) => {
  const state = await workspace(page, { loseStart: true })
  await choose(page)
  await page.getByRole('button', { name: '上传并批改' }).click()
  await expect(page.getByText('启动请求结果暂未知')).toBeVisible()
  await page.getByRole('button', { name: '继续上传并批改' }).click()
  await expect(page.getByRole('region', { name: '匹配结果', exact: true })).toContainText('已归入 2 张')
  expect(state.counts().uploadPosts).toBe(2)
  expect(state.unexpected).toEqual([])
})

test('conflicting photos require an explicit choice and never call grading APIs', async ({ page }) => {
  const state = await workspace(page, { conflict: true })
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  expect(state.counts().usePosts).toBe(0)
  await page.getByRole('button', { name: '使用这张照片', exact: true }).first().click()
  await expect(page.getByRole('region', { name: '匹配结果', exact: true }).getByText(/已归入 1 张/)).toBeVisible()
  expect(state.counts().usePosts).toBe(1)
  expect(state.unexpected).toEqual([])
})

test('refresh restores persisted batch without creating a model task', async ({ page }) => {
  const state = await workspace(page, { conflict: true })
  await page.reload()
  await expect(page.getByText('需要人工处理', { exact: true })).toBeVisible()
  expect(state.counts().createPosts).toBe(0)
  expect(state.counts().startPosts).toBe(0)
})

test('progress read failures do not resubmit or restart identification', async ({ page }) => {
  const state = await workspace(page, { pollFails: true })
  await choose(page)
  await page.getByRole('button', { name: '上传并批改' }).click()
  await expect(page.getByText(/进度网络失败|进度暂时无法读取/)).toBeVisible({ timeout: 12000 })
  expect(state.counts().startPosts).toBe(1)
  expect(state.counts().createPosts).toBe(1)
  expect(state.unexpected).toEqual([])
})
