import { expect, test, type Page } from '@playwright/test'

test.use({ actionTimeout: 10_000 })
const clientStart = Date.UTC(2026, 11, 10, 10)
const serverStart = clientStart + 5 * 60_000

async function workspace(page: Page, absoluteSeconds = 28_800) {
  const state = {
    now: serverStart, idle: serverStart + 1_800_000, absolute: serverStart + absoluteSeconds * 1000,
    active: true, sessionId: 'session-1', username: 'idle_teacher', activities: 0, logouts: 0,
    meReads: 0, studentReads: 0, importReads: 0, meStatus: 0, activityStatus: 0, switchOnActivity: false,
    unexpected: [] as string[],
  }
  const teacher = () => ({
    id: state.username, username: state.username, is_admin: false, auth_enabled: true,
    session: { session_id: state.sessionId, server_time: new Date(state.now).toISOString(),
      idle_expires_at: new Date(Math.min(state.idle, state.absolute)).toISOString(),
      absolute_expires_at: new Date(state.absolute).toISOString(),
      idle_timeout_seconds: 1800, warning_seconds: 60, activity_throttle_seconds: 60 },
  })
  await page.context().route('**/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.replace('/api/v1', '')
    if (path === '/auth/logout') { state.logouts++; state.active = false; return route.fulfill({ status: 204 }) }
    if (path === '/auth/login') {
      state.username = request.postDataJSON().username
      state.sessionId = `new-${state.username}`; state.active = true
      state.idle = state.now + 1_800_000; state.absolute = state.now + 28_800_000
      return route.fulfill({ json: teacher() })
    }
    if (path === '/auth/me') {
      state.meReads++
      if (state.meStatus) return route.fulfill({ status: state.meStatus, json: { message: '会话检查暂时不可用' } })
    }
    if (!state.active || state.now >= Math.min(state.idle, state.absolute)) return route.fulfill({ status: 401, json: { message: '会话已过期' } })
    if (path === '/auth/me') return route.fulfill({ json: teacher() })
    if (path === '/auth/activity') {
      state.activities++
      if (state.activityStatus) return route.fulfill({ status: state.activityStatus, json: { message: '活动确认暂时不可用' } })
      if (state.switchOnActivity) { state.username = 'other_teacher'; state.sessionId = 'session-2' }
      state.idle = Math.min(state.now + 1_800_000, state.absolute)
      return route.fulfill({ json: teacher() })
    }
    if (path === '/classes' || path === '/questions/catalog' || path === '/question-imports/label-catalog') return route.fulfill({ json: [] })
    if (path === '/question-imports/s2-config') return route.fulfill({ json: { ready: false } })
    if (path === '/question-imports/page') {
      state.importReads++
      return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 10, imported_counts: {}, remaining_counts: {} } })
    }
    if (path === '/students') {
      state.studentReads++
      return route.fulfill({ json: { items: [{ id: 'student-fixture', student_code: 'S001',
        display_name: `${state.username}的学生`, class_id: null, class_name: null, is_demo: false,
        attempt_count: 0, correct_count: 0, pending_review_count: 0, total_attempt_count: 0,
        latest_answered_at: null }], total: 1, page: 1, page_size: 20 } })
    }
    state.unexpected.push(`${request.method()} ${path}`)
    return route.fulfill({ status: 500, json: { message: '未配置的离线请求' } })
  })
  await page.clock.install({ time: new Date(clientStart) })
  return { state, teacher }
}

async function openStudents(page: Page) {
  await page.goto('/students')
  await expect(page.getByRole('heading', { name: '学生管理', exact: true })).toBeVisible()
  await expect(page.getByText('idle_teacher的学生', { exact: true })).toBeVisible()
}

async function advance(page: Page, state: { now: number }, milliseconds: number) {
  state.now += milliseconds
  await page.clock.fastForward(milliseconds)
}

test('polling and synthetic events do not renew idle time; warning precedes automatic expiry', async ({ page }) => {
  const { state } = await workspace(page)
  await page.goto('/question-imports')
  await expect(page.getByText('批量题目导入', { exact: true })).toBeVisible()
  const reads = state.importReads
  await advance(page, state, 1_740_000)
  await expect(page.getByRole('dialog', { name: '会话即将到期' })).toBeVisible()
  expect(state.importReads).toBeGreaterThan(reads)
  expect(state.activities).toBe(0)
  await page.evaluate(() => {
    document.dispatchEvent(new Event('input', { bubbles: true }))
    document.dispatchEvent(new Event('scroll'))
    document.dispatchEvent(new PointerEvent('pointermove', { bubbles: true }))
  })
  expect(state.activities).toBe(0)
  await page.evaluate(() => localStorage.setItem('math-agent:private:idle_teacher:answer-card-upload:fixture', 'pending'))
  await advance(page, state, 60_000)
  await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  expect(await page.evaluate(() => localStorage.getItem('math-agent:private:idle_teacher:answer-card-upload:fixture'))).toBeNull()
  expect(state.activities).toBe(0)
  expect(state.logouts).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('trusted interaction is throttled and continue renews without remounting the form', async ({ page }) => {
  const { state } = await workspace(page)
  await openStudents(page)
  const search = page.getByLabel('搜索学生', { exact: true })
  await search.fill('保留未提交内容')
  const reads = state.studentReads
  await advance(page, state, 65_000)
  await search.press('ArrowLeft')
  await expect.poll(() => state.activities).toBe(1)
  await search.press('ArrowRight')
  await search.press('ArrowLeft')
  expect(state.activities).toBe(1)
  await advance(page, state, 1_675_000)
  await expect(page.getByRole('dialog', { name: '会话即将到期' })).toBeHidden()
  await expect(search).toHaveValue('保留未提交内容')
  await advance(page, state, 65_000)
  await expect(page.getByRole('dialog', { name: '会话即将到期' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width + 1)
  await page.getByRole('button', { name: '继续使用', exact: true }).click()
  await expect.poll(() => state.activities).toBe(2)
  await expect(page.getByRole('dialog', { name: '会话即将到期' })).toBeHidden()
  await expect(search).toHaveValue('保留未提交内容')
  expect(state.studentReads).toBe(reads)
  expect(state.unexpected).toEqual([])
})

test('confirmed activity in another tab updates the same session without clearing forms', async ({ page }) => {
  const { state } = await workspace(page)
  await openStudents(page)
  await page.getByLabel('搜索学生', { exact: true }).fill('原标签页草稿')
  const other = await page.context().newPage()
  // Playwright's clock belongs to the BrowserContext and already covers both tabs.
  await other.goto('/students')
  await expect(other.getByText('当前教师：idle_teacher', { exact: true })).toBeVisible()
  state.now += 600_000
  await page.clock.fastForward(600_000)
  const reads = state.meReads
  await other.getByLabel('搜索学生', { exact: true }).press('ArrowLeft')
  await expect.poll(() => state.activities).toBe(1)
  await expect.poll(() => state.meReads).toBeGreaterThan(reads)
  state.now += 310_000
  await page.clock.fastForward(310_000)
  await page.bringToFront()
  await expect(page.getByText('当前教师：idle_teacher', { exact: true })).toBeVisible()
  await expect(page.getByLabel('搜索学生', { exact: true })).toHaveValue('原标签页草稿')
  expect(state.logouts).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('a locally expired tab confirms a missed renewal instead of logging out the active session', async ({ page }) => {
  const { state } = await workspace(page)
  await openStudents(page)
  const search = page.getByLabel('搜索学生', { exact: true })
  await search.fill('到期确认后仍保留')
  const reads = state.studentReads
  await advance(page, state, 600_000)
  state.idle = state.now + 1_800_000 // Another tab renewed; its broadcast was missed.
  const checks = state.meReads
  await advance(page, state, 1_200_000)
  await expect.poll(() => state.meReads).toBeGreaterThan(checks)
  await expect(search).toBeVisible()
  await expect(search).toHaveValue('到期确认后仍保留')
  expect(state.studentReads).toBe(reads)
  expect(state.activities).toBe(0)
  expect(state.logouts).toBe(0)
})

test('continued activity cannot extend the absolute session limit', async ({ page }) => {
  const { state } = await workspace(page, 120)
  await openStudents(page)
  await advance(page, state, 65_000)
  await expect(page.getByRole('dialog', { name: '会话即将到期' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width + 1)
  await page.getByRole('button', { name: '继续使用', exact: true }).click()
  await expect.poll(() => state.activities).toBeGreaterThan(0)
  expect(state.idle).toBe(state.absolute)
  await advance(page, state, 55_000)
  await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  expect(state.logouts).toBe(0)
})

test('failed expiry verification hides private content and explicit retry restores the same form', async ({ page }) => {
  const { state } = await workspace(page)
  await openStudents(page)
  const search = page.getByLabel('搜索学生', { exact: true })
  await search.fill('网络恢复后保留')
  const reads = state.studentReads
  state.meStatus = 503
  await advance(page, state, 1_800_000)
  await expect(page.getByText('无法确认会话是否仍然有效，请检查网络后重试', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toBeHidden()
  await expect(search).toBeHidden()
  state.meStatus = 0; state.idle = state.now + 1_800_000
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(search).toBeVisible()
  await expect(search).toHaveValue('网络恢复后保留')
  expect(state.studentReads).toBe(reads)
  expect(state.logouts).toBe(0)
})

test('an activity response for a different account locks and confirms its identity', async ({ page }) => {
  const { state } = await workspace(page)
  await openStudents(page)
  await page.getByLabel('搜索学生', { exact: true }).fill('旧账号内容')
  state.switchOnActivity = true
  await advance(page, state, 65_000)
  const checks = state.meReads
  await page.getByLabel('搜索学生', { exact: true }).press('ArrowLeft')
  await expect(page.getByText('当前教师：other_teacher', { exact: true })).toBeVisible()
  await expect(page.getByText('other_teacher的学生', { exact: true })).toBeVisible()
  await expect(page.getByText('idle_teacher的学生', { exact: true })).toHaveCount(0)
  await expect(page.getByLabel('搜索学生', { exact: true })).toHaveValue('')
  expect(state.meReads).toBeGreaterThan(checks)
})

test('an aborted focus check cannot replace an activity failure lock or discard the form', async ({ page }) => {
  const { state, teacher } = await workspace(page)
  await openStudents(page)
  const search = page.getByLabel('搜索学生', { exact: true })
  await search.fill('并发失败后保留')
  const reads = state.studentReads
  await advance(page, state, 65_000)
  let release!: () => void
  let held = false
  const ready = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/v1/auth/me', async route => {
    const old = teacher()
    held = true
    await ready
    await route.fulfill({ json: old }).catch(() => undefined)
  }, { times: 1 })
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect.poll(() => held).toBe(true)
  state.activityStatus = 503
  await search.press('ArrowLeft')
  await expect(page.getByText('无法确认会话是否仍然有效，请检查网络后重试', { exact: true })).toBeVisible()
  release()
  await expect(page.locator('.app-header')).toBeHidden()
  await expect(search).toHaveCount(1)
  await expect(search).toBeHidden()
  state.activityStatus = 0
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(search).toBeVisible()
  await expect(search).toHaveValue('并发失败后保留')
  expect(state.studentReads).toBe(reads)
})

test('late activity replies and old-session broadcasts cannot renew a replacement session', async ({ page }) => {
  const { state, teacher } = await workspace(page)
  await openStudents(page)
  let release!: () => void
  let held = false
  const ready = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/v1/auth/activity', async route => {
    held = true
    const old = teacher()
    old.session.idle_expires_at = new Date(state.now + 99_999_000).toISOString()
    await ready
    await route.fulfill({ json: old }).catch(() => undefined)
  }, { times: 1 })
  await advance(page, state, 65_000)
  await page.getByLabel('搜索学生', { exact: true }).press('ArrowLeft')
  await expect.poll(() => held).toBe(true)
  await page.getByRole('button', { name: '退出登录', exact: true }).click()
  await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('replacement_teacher')
  await page.getByLabel('密码', { exact: true }).fill('offline-test-password')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.getByText('当前教师：replacement_teacher', { exact: true })).toBeVisible()
  release()
  await page.evaluate(() => window.dispatchEvent(new StorageEvent('storage', {
    key: 'math-agent:auth-event', newValue: JSON.stringify({ source: 'old-tab', id: 'stale-activity', kind: 'activity',
      session: { session_id: 'session-1', idle_expires_at: '2099-01-01T00:00:00Z' } }),
  })))
  await advance(page, state, 1_800_000)
  await expect(page.getByRole('heading', { name: '登录数学教学 Agent', exact: true })).toBeVisible()
  expect(state.logouts).toBe(1)
})
