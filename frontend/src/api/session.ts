let generation = 0
let teacherId: string | null = null
const pending = new Set<AbortController>()

export function currentTeacherId() { return teacherId }
export function sessionGeneration() { return generation }

// A response from an earlier account must never update the next account's UI.
export function changeSession(id: string | null) {
  generation++
  teacherId = id
  for (const controller of pending) controller.abort()
  pending.clear()
}

export function requestScope(signal?: AbortSignal, authentication = false) {
  const started = generation
  if (!authentication && !teacherId) throw new DOMException('请先登录', 'AbortError')
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (signal?.aborted) controller.abort()
  else signal?.addEventListener('abort', abort, { once: true })
  pending.add(controller)
  return {
    signal: controller.signal,
    assertCurrent() {
      if (controller.signal.aborted || started !== generation) throw new DOMException('登录状态已变更', 'AbortError')
    },
    expire() {
      if (started === generation && !controller.signal.aborted) {
        window.dispatchEvent(new CustomEvent('session-expired', { detail: { generation: started } }))
      }
    },
    close() { pending.delete(controller); signal?.removeEventListener('abort', abort) },
  }
}
