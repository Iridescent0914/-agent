import { expect, test, type Page } from '@playwright/test'

test.use({ actionTimeout: 10_000 })
const password = 'A quiet river beyond the green forest.'
const code = 'one-use-code-only-in-memory'

async function setup(page: Page, initial: 'admin' | 'teacher' | null = 'admin') {
  const state = { account: initial, active: true, token: 'anonymous-csrf', changes: [] as string[],
    unexpected: [] as string[], unsafe: [] as string[], fail: false }
  await page.context().route('**/api/v1/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname.replace('/api/v1', '')
    const reply = (json: unknown, status = 200) => route.fulfill({ status, json,
      headers: { 'X-CSRF-Token': state.token, 'Access-Control-Expose-Headers': 'X-CSRF-Token' } })
    if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method()) && req.headers()['x-csrf-token'] !== state.token) state.unsafe.push(path)
    const teacher = () => ({ id: state.account, username: state.account, is_admin: state.account === 'admin', auth_enabled: true })
    if (path === '/auth/me') return reply(state.account ? teacher() : { message: '请登录' }, state.account ? 200 : 401)
    if (path === '/auth/login') { state.account = 'teacher'; state.token = 'session-csrf'; return reply(teacher()) }
    if (path === '/auth/logout') { state.account = null; return reply({}) }
    if (path === '/auth/change-password' || path === '/auth/reset-password') {
      state.changes.push(path)
      if (state.fail) return reply({ message: path.endsWith('/reset-password') ? '重置码无效或已过期' : '当前密码错误' }, 403)
      state.account = null; state.token = 'logged-out-csrf'
      return route.fulfill({ status: 204, headers: { 'X-CSRF-Token': state.token, 'Access-Control-Expose-Headers': 'X-CSRF-Token' } })
    }
    if (path === '/analytics/classes') return reply([])
    if (path === '/questions/catalog') return reply([])
    if (path === '/questions/stats') return reply({ total: 0, ready_count: 0, pending_count: 0, type_counts: {} })
    if (path === '/questions') return reply({ items: [], total: 0, page: 1, page_size: 20 })
    if (path === '/csrf-upload-check') { state.changes.push('upload'); state.token = 'updated-after-upload'; return reply({ ok: true }) }
    if (path === '/admin/overview/summary') return reply({ question_count: 12, readiness_counts: {}, import_status_counts: {} })
    if (path === '/admin/overview/accounts') return reply({ items: [{ id: 'teacher-id', username: 'teacher_a', is_admin: false,
      is_active: state.active, active_sessions: 2 }], total: 1 })
    if (path === '/admin/overview/business-events') {
      state.changes.push('logs:' + (url.searchParams.get('teacher_id') || '') + ':' + (url.searchParams.get('action') || ''))
      return reply({ items: [{ id: 'event', actor_username: 'admin', action: 'account_disable', object_type: 'teacher',
        object_id: 'teacher-id', outcome: 'success', reason: '并发联调结束' }], total: 1 })
    }
    if (path.startsWith('/admin/accounts/teacher-id/')) {
      const action = path.split('/').at(-1)!
      state.changes.push(action)
      if (state.fail) return reply({ message: '管理员密码错误' }, 403)
      if (action === 'disable') state.active = false
      return reply({ self_revoked: false, ...(action === 'reset-password' ? { reset_code: code } : {}) })
    }
    state.unexpected.push(req.method() + ' ' + path)
    return reply({ message: '离线测试未配置的请求' }, 500)
  })
  return state
}

async function openAction(page: Page, label: string) {
  await page.goto('/admin/overview')
  await page.getByRole('button', { name: '管理账号 teacher_a', exact: true }).click()
  await page.getByRole('menuitem', { name: label, exact: true }).click()
  await page.getByLabel('管理员当前密码', { exact: true }).fill(password)
  await page.getByLabel('操作原因', { exact: true }).fill('并发联调结束')
}

test('admin reauthentication failure leaves account unchanged; retry disables and refreshes the row', async ({ page }) => {
  const state = await setup(page)
  await openAction(page, '停用账号')
  state.fail = true
  await page.getByRole('button', { name: '确认账号操作', exact: true }).click()
  await expect(page.getByText('管理员密码错误', { exact: true })).toBeVisible()
  expect(state.active).toBe(true)
  state.fail = false
  await page.getByRole('button', { name: '确认账号操作', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('cell', { name: '停用', exact: true })).toBeVisible()
  expect(state.unsafe).toEqual([]); expect(state.unexpected).toEqual([])
})

test('one-use reset code survives account-list refresh then disappears completely on close', async ({ page }) => {
  const state = await setup(page)
  await openAction(page, '生成重置码')
  await page.getByRole('button', { name: '确认账号操作', exact: true }).click()
  await expect(page.getByLabel('一次性密码重置码')).toHaveValue(code)
  expect(await page.evaluate(() => JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage } })) ).not.toContain(code)
  await page.getByRole('button', { name: '已保存，关闭', exact: true }).click()
  await expect(page.getByLabel('一次性密码重置码')).toHaveCount(0)
  expect(await page.content()).not.toContain(code)
  expect(page.url()).not.toContain(code)
  expect(state.unsafe).toEqual([]); expect(state.unexpected).toEqual([])
})

test('ordinary teacher cannot enter account management', async ({ page }) => {
  const state = await setup(page, 'teacher')
  await page.goto('/admin/overview')
  await expect(page).toHaveURL(/\/questions$/)
  await expect(page.getByRole('button', { name: /管理账号/ })).toHaveCount(0)
  expect(state.changes).toEqual([]); expect(state.unexpected).toEqual([])
})

test('password change checks confirmation; success removes fields and requires login', async ({ page }) => {
  const state = await setup(page, 'teacher')
  await page.goto('/account/security')
  await page.getByLabel('当前密码', { exact: true }).fill(password)
  await page.getByLabel('新密码', { exact: true }).fill(password)
  await page.getByLabel('确认新密码', { exact: true }).fill('different confirmation')
  await page.getByRole('button', { name: '更新密码', exact: true }).click()
  await expect(page.getByText('两次新密码不一致', { exact: true })).toBeVisible()
  expect(state.changes).toEqual([])
  await page.getByLabel('确认新密码', { exact: true }).fill(password)
  await page.getByRole('button', { name: '更新密码', exact: true }).click()
  await expect(page).toHaveURL(/\/login/)
  await expect(page.getByLabel('当前密码', { exact: true })).toHaveCount(0)
  expect(state.changes).toEqual(['/auth/change-password']); expect(state.unsafe).toEqual([])
})

test('recovery is public, reports expired code, and never stores it after success', async ({ page }) => {
  const state = await setup(page, null)
  await page.goto('/login')
  await page.getByRole('link', { name: /忘记密码/ }).click()
  await expect(page).toHaveURL(/\/reset-password$/)
  await page.getByLabel('教师账号', { exact: true }).fill('teacher_a')
  await page.getByLabel('一次性重置码', { exact: true }).fill(code)
  await page.getByLabel('新密码', { exact: true }).fill(password)
  await page.getByLabel('确认新密码', { exact: true }).fill(password)
  state.fail = true
  await page.getByRole('button', { name: '更新密码', exact: true }).click()
  await expect(page.getByText('重置码无效或已过期', { exact: true })).toBeVisible()
  state.fail = false
  await page.getByRole('button', { name: '更新密码', exact: true }).click()
  await expect(page.getByText('密码已更新，请重新登录', { exact: true })).toBeVisible()
  await expect(page.getByLabel('一次性重置码', { exact: true })).toHaveCount(0)
  expect(await page.content()).not.toContain(code)
  expect(state.unsafe).toEqual([]); expect(state.unexpected).toEqual([])
})

test('business audit uses teacher filter and Chinese action search', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await page.getByRole('button', { name: '查看 teacher_a 的业务日志', exact: true }).click()
  await expect(page.getByRole('cell', { name: '停用账号', exact: true })).toBeVisible()
  await page.getByLabel('筛选业务操作', { exact: true }).fill('停用账号')
  await page.getByLabel('筛选业务操作', { exact: true }).press('Enter')
  await expect.poll(() => state.changes).toContain('logs:teacher-id:account_disable')
  expect(state.unexpected).toEqual([])
})

test('XHR multipart uploads send current CSRF and accept a rotated response token', async ({ page }) => {
  const state = await setup(page)
  await page.goto('/admin/overview')
  await expect(page.getByRole('heading', { name: '管理员看板', exact: true })).toBeVisible()
  await page.evaluate(async () => {
    // Real browser XHR through the shared upload transport, with no external files.
    const modulePath = '/src/api/client.ts'
    const client = await import(modulePath)
    for (let index = 0; index < 2; index++) {
      const form = new FormData()
      form.append('file', new Blob(['offline upload'], { type: 'text/plain' }), 'offline.txt')
      await client.apiUploadForm('/csrf-upload-check', form, () => {})
    }
  })
  expect(state.changes).toEqual(['upload', 'upload'])
  expect(state.unsafe).toEqual([]); expect(state.unexpected).toEqual([])
})

test('failed session verification destroys the one-time recovery-code portal', async ({ page }) => {
  const state = await setup(page)
  await openAction(page, '生成重置码')
  await page.getByRole('button', { name: '确认账号操作', exact: true }).click()
  await expect(page.getByLabel('一次性密码重置码')).toHaveValue(code)
  state.account = null
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(page).toHaveURL(/\/login/)
  await expect(page.getByLabel('一次性密码重置码')).toHaveCount(0)
  expect(await page.content()).not.toContain(code)
})
