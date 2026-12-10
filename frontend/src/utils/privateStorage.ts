import { currentTeacherId } from '../api/session'

const prefix = 'math-agent:private:'
const legacyPrefixes = ['answer-card-upload:', 'assignment-grading-operation:', 'math-agent:s6-pending:']

export function privateStorageKey(key: string) {
  const teacherId = currentTeacherId()
  if (!teacherId) throw new Error('请先登录')
  return `${prefix}${encodeURIComponent(teacherId)}:${key}`
}

export function clearPrivateTaskStorage(teacherId?: string | null) {
  try {
    const ownPrefix = teacherId ? `${prefix}${encodeURIComponent(teacherId)}:` : null
    const keys = Array.from({ length: localStorage.length }, (_, index) => localStorage.key(index))
    for (const key of keys) {
      if (key && ((ownPrefix && key.startsWith(ownPrefix)) || legacyPrefixes.some(value => key.startsWith(value)))) {
        localStorage.removeItem(key)
      }
    }
  } catch { /* Browser storage can be unavailable; the server owns task state. */ }
}
