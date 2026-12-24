import { expect, test, type Page } from '@playwright/test'

test.use({ actionTimeout: 10_000 })
const password = 'Bright river stones under moonlight.'
const start = Date.UTC(2026, 11, 10, 12)
const code = 'one-time-private-invitation'

async function setup(page: Page, account: 'admin' | 'teacher' | null = null) {
  const state = { account, now: start, loginStatus: 0, activityStatus: 0, policyStatus: 0, closed: false,
    registrations: [] as Record<string, unknown>[], inviteReads: 0, creates: 0, revoked: 0,
    items: [] as { id: string; label: string; status: string; expires_at: string; created_at: string }[],
    unexpected: [] as string[] }
  const teacher = () => ({ id: state.account, username: state.account, is_admin: state.account === 'admin', auth_enabled: true,
    session: { session_id: `session-${state.account}`, server_time: new Date(state.now).toISOString(),
      idle_expires_at: new Date(start + 1_800_000).toISOString(), absolute_expires_at: new Date(start + 28_800_000).toISOString(),
      idle_timeout_seconds: 1800, warning_seconds: 60, activity_throttle_seconds: 60 } })
  await page.context().route('**/api/v1/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.replace('/api/v1', '')
    if (path === '/auth/me') return route.fulfill(state.account ? { json: teacher() } : { status: 401, json: { message: '请登录' } })
    if (path === '/auth/registration-policy') return route.fulfill(state.policyStatus
      ? { status: state.policyStatus, json: { message: '无法读取规则' } }
      : { json: { registration_enabled: !state.closed, invite_required: true, password_min_length: 15, password_max_length: 128 } })
    if (path === '/auth/register') {
      const body = request.postDataJSON(); state.registrations.push(body)
      if (body.invite_code !== code) return route.fulfill({ status: 403, json: { message: '邀请码无效、已使用或已过期；请先核对输入，若已失效请联系管理员获取新邀请码' } })
      if (body.password === 'Password123456789!') return route.fulfill({ status: 422, json: { message: '密码过于简单，请使用更长且独立的密码短语' } })
      state.account = 'teacher'
      return route.fulfill({ status: 201, json: teacher() })
    }
    if (path === '/auth/login') return route.fulfill({ status: state.loginStatus || 401,
      json: { message: state.loginStatus === 429 ? '尝试过于频繁，请在 120 秒后重试' : '账号或密码错误' } })
    if (path === '/auth/activity') return route.fulfill(state.activityStatus
      ? { status: state.activityStatus, json: { message: '活动确认暂时不可用' } } : { json: teacher() })
    if (path === '/classes') return route.fulfill({ json: [] })
    if (path === '/questions/catalog') return route.fulfill({ json: [] })
    if (path === '/exam-points/tree') return route.fulfill({ json: { grades: [] } })
    if (path === '/questions/stats') return route.fulfill({ json: { total: 0, ready_count: 0, pending_count: 0, type_counts: {} } })
    if (path === '/questions') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    if (path === '/students') return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    if (path === '/admin/invitations') {
      if (request.method() === 'GET') { state.inviteReads++; return route.fulfill({ json: state.items }) }
      state.creates++
      const body = request.postDataJSON()
      const value = { id: `invite-${state.creates}`, label: body.label || '', status: 'active',
        created_at: new Date(state.now).toISOString(), expires_at: new Date(state.now + body.lifetime_hours * 3_600_000).toISOString() }
      state.items.unshift(value)
      return route.fulfill({ status: 201, json: { ...value, code } })
    }
    if (path.startsWith('/admin/invitations/') && path.endsWith('/revoke')) {
      state.revoked++
      state.items[0].status = 'revoked'
      return route.fulfill({ json: state.items[0] })
    }
    state.unexpected.push(`${request.method()} ${path}`)
    return route.fulfill({ status: 500, json: { message: '未配置的离线接口' } })
  })
  await page.clock.install({ time: new Date(start) })
  return state
}

async function fillRegistration(page: Page, value = password) {
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('new_teacher')
  await page.getByLabel('密码', { exact: true }).fill(value)
  await page.getByLabel('确认密码', { exact: true }).fill(value)
}

test('invitation registration validates new password length, handles rejection and preserves the destination', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/register?returnTo=%2Fstudents')
  await fillRegistration(page, 'short')
  await page.getByLabel('邀请码', { exact: true }).fill(code)
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('密码长度须为 15–128 位', { exact: true })).toBeVisible()
  expect(state.registrations).toHaveLength(0)
  await fillRegistration(page)
  await page.getByLabel('邀请码', { exact: true }).fill('invalid-code')
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('邀请码无效、已使用或已过期；请先核对输入，若已失效请联系管理员获取新邀请码', { exact: true })).toBeVisible()
  await page.getByLabel('邀请码', { exact: true }).fill(code)
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByRole('heading', { name: '学生管理', exact: true })).toBeVisible()
  expect(state.registrations.at(-1)).toEqual({ username: 'new_teacher', password, invite_code: code })
  expect(page.url()).not.toContain(code)
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain(code)
  expect(state.unexpected).toEqual([])
})

test('weak password server errors remain on registration and never establish a session', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/register')
  await fillRegistration(page, 'Password123456789!')
  await page.getByLabel('邀请码', { exact: true }).fill(code)
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page.getByText('密码过于简单，请使用更长且独立的密码短语', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  expect(state.registrations).toHaveLength(1)
})

test('registration policy failure can be retried and closed registration has no submit form', async ({ page }) => {
  const state = await setup(page)
  state.policyStatus = 503
  await page.goto('/register')
  await expect(page.getByText('无法读取注册规则，请重试', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '注册并登录', exact: true })).toHaveCount(0)
  state.policyStatus = 0; state.closed = true
  await page.getByRole('button', { name: '重试注册规则', exact: true }).click()
  await expect(page.getByText('当前暂停注册，请联系管理员', { exact: true })).toBeVisible()
  await expect(page.getByLabel('密码', { exact: true })).toHaveCount(0)
  expect(state.registrations).toHaveLength(0)
})

test('login cooldown shows a specific wait and does not open private pages', async ({ page }) => {
  const state = await setup(page)
  state.loginStatus = 429
  await page.goto('/login')
  await page.getByRole('textbox', { name: '教师账号', exact: true }).fill('existing_teacher')
  await page.getByLabel('密码', { exact: true }).fill(password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.getByText('尝试过于频繁，请在 120 秒后重试', { exact: true })).toBeVisible()
  await expect(page.locator('.app-header')).toHaveCount(0)
  expect(state.unexpected).toEqual([])
})

test('administrators see invitation once, then only its status and can revoke it', async ({ page }) => {
  const state = await setup(page, 'admin')
  await page.goto('/admin/invitations')
  await expect(page.getByRole('heading', { name: '注册邀请', exact: true })).toBeVisible()
  await page.getByLabel('备注', { exact: true }).fill('新教师试用')
  await page.getByRole('button', { name: '生成邀请码', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '邀请码仅显示一次', exact: true })).toBeVisible()
  await expect(page.getByRole('textbox', { name: '新生成的邀请码', exact: true })).toHaveValue(code)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.getByRole('button', { name: '已保存，关闭', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '邀请码仅显示一次', exact: true })).toBeHidden()
  await page.reload()
  await expect(page.getByRole('cell', { name: '可使用', exact: true })).toBeVisible()
  await expect(page.getByRole('textbox', { name: '新生成的邀请码', exact: true })).toBeHidden()
  await page.getByRole('button', { name: /撤\s*销/, exact: true }).click()
  await expect(page.getByRole('cell', { name: '已撤销', exact: true })).toBeVisible()
  expect(state.creates).toBe(1); expect(state.revoked).toBe(1)
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain(code)
  expect(state.unexpected).toEqual([])
})

test('ordinary teachers cannot read or create invitations even by opening the admin URL', async ({ page }) => {
  const state = await setup(page, 'teacher')
  await page.goto('/admin/invitations')
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  await expect(page.getByText('此页面需要管理员权限', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('link', { name: '注册邀请', exact: true })).toHaveCount(0)
  expect(state.inviteReads).toBe(0); expect(state.creates).toBe(0)
})

test('invited teachers with a bookmarked admin return URL enter the shared library after registration', async ({ page }) => {
  const state = await setup(page)
  await page.goto(`/register?returnTo=${encodeURIComponent('/admin/invitations?status=active#history')}`)
  await fillRegistration(page)
  await page.getByLabel('邀请码', { exact: true }).fill(code)
  await page.getByRole('button', { name: '注册并登录', exact: true }).click()
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('heading', { name: '题库', exact: true })).toBeVisible()
  expect(state.registrations).toHaveLength(1)
  expect(state.inviteReads).toBe(0); expect(state.creates).toBe(0)
  expect(state.unexpected).toEqual([])
})

test('session verification failure hides invitation portal and clears its one-time code', async ({ page }) => {
  const state = await setup(page, 'admin')
  await page.goto('/admin/invitations')
  await page.getByRole('button', { name: '生成邀请码', exact: true }).click()
  await expect(page.getByRole('textbox', { name: '新生成的邀请码', exact: true })).toHaveValue(code)
  state.now += 65_000
  await page.clock.fastForward(65_000)
  state.activityStatus = 503
  await page.getByRole('textbox', { name: '新生成的邀请码', exact: true }).press('ArrowLeft')
  await expect(page.getByText('无法确认会话是否仍然有效，请检查网络后重试', { exact: true })).toBeVisible()
  await expect(page.getByRole('dialog', { name: '邀请码仅显示一次', exact: true })).toBeHidden()
  state.activityStatus = 0
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.getByRole('heading', { name: '注册邀请', exact: true })).toBeVisible()
  await expect(page.locator('[aria-label="新生成的邀请码"]')).toHaveCount(0)
})

test('session locks also hide existing business portals and restore the same draft after verification', async ({ page }) => {
  const state = await setup(page, 'teacher')
  await page.route('**/api/v1/classes', route => route.fulfill({ json: [{
    id: 'private-class', name: '测试班级', school_year: '2026', student_count: 0,
  }] }))
  await page.goto('/students')
  await page.getByRole('button', { name: /添加学生/ }).click()
  const dialog = page.getByRole('dialog', { name: '添加学生', exact: true })
  await expect(dialog).toBeVisible()
  await page.getByLabel('学生姓名', { exact: true }).fill('未提交的学生姓名')
  state.now += 65_000
  await page.clock.fastForward(65_000)
  state.activityStatus = 503
  await page.getByLabel('学生姓名', { exact: true }).press('ArrowLeft')
  await expect(page.getByText('无法确认会话是否仍然有效，请检查网络后重试', { exact: true })).toBeVisible()
  await expect(dialog).toBeHidden()
  state.activityStatus = 0
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(dialog).toBeVisible()
  await expect(page.getByLabel('学生姓名', { exact: true })).toHaveValue('未提交的学生姓名')
  expect(state.unexpected).toEqual([])
})
