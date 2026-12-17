import { currentTeacherId } from '../api/session'
import { privateStorageKey } from './privateStorage'

const eventName = 'math-agent:grading-progress-changed'

// Only an invalidation token is shared. Each page reads authorized data from
// the server; answers, grades and student details never enter browser storage.
export function notifyGradingProgress(assignmentId: string) {
  if (!currentTeacherId()) return
  const key = privateStorageKey(`grading-progress:${assignmentId}`)
  window.dispatchEvent(new CustomEvent(eventName, { detail: key }))
  try { localStorage.setItem(key, crypto.randomUUID()) } catch { /* Focus also refreshes when storage is unavailable. */ }
}

export function watchGradingProgress(assignmentId: string, refresh: () => void) {
  const teacherId = currentTeacherId()
  const key = privateStorageKey(`grading-progress:${assignmentId}`)
  let timer: ReturnType<typeof setTimeout> | undefined
  const schedule = () => {
    if (document.hidden || currentTeacherId() !== teacherId) return
    // A tab switch often emits both focus and visibilitychange.
    clearTimeout(timer)
    timer = setTimeout(refresh, 100)
  }
  const local = (event: Event) => { if ((event as CustomEvent).detail === key) schedule() }
  const storage = (event: StorageEvent) => { if (event.key === key && event.newValue) schedule() }
  window.addEventListener(eventName, local)
  window.addEventListener('storage', storage)
  window.addEventListener('focus', schedule)
  window.addEventListener('pageshow', schedule)
  document.addEventListener('visibilitychange', schedule)
  return () => {
    clearTimeout(timer)
    window.removeEventListener(eventName, local)
    window.removeEventListener('storage', storage)
    window.removeEventListener('focus', schedule)
    window.removeEventListener('pageshow', schedule)
    document.removeEventListener('visibilitychange', schedule)
  }
}
