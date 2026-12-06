const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000/api/v1').replace(/\/$/, '')

export function apiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path
  if (path.startsWith('/api/')) {
    const apiIndex = API_BASE_URL.indexOf('/api/')
    return (apiIndex >= 0 ? API_BASE_URL.slice(0, apiIndex) : API_BASE_URL) + path
  }
  return `${API_BASE_URL}/${path.replace(/^\/+/, '')}`
}

interface ApiErrorShape {
  code?: string
  message?: string
  detail?: string
  details?: unknown
}

export class ApiError extends Error {
  constructor(message: string, public status: number, public code: string | undefined,
    public details: unknown) {
    super(message)
    this.name = 'ApiError'
  }
}

async function apiRequest<T>(path: string, options: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, { ...options, credentials: 'include' })
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith('/import-auth') && !path.startsWith('/question-imports')
      && !path.startsWith('/teaching-auth')) window.dispatchEvent(new Event('teaching-session-expired'))
    let message = `请求失败（${response.status}）`
    let code: string | undefined
    let details: unknown
    try {
      const body = (await response.json()) as ApiErrorShape
      details = body.details
      code = body.code
      const validationMessage = Array.isArray(details)
        ? details.map((detail: { msg?: string }) => detail.msg).filter(Boolean).join('；') : ''
      message = validationMessage || body.message || body.detail || message
    } catch {
      // Keep the status-based fallback when the server did not return JSON.
    }
    throw new ApiError(message, response.status, code, details)
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { signal })
}

export async function downloadAssignment(assignmentId: string, filename: string, signal?: AbortSignal): Promise<void> {
  const response = await fetch(apiUrl(`/assignments/${assignmentId}/export`), { method: 'POST', signal, credentials: 'include' })
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new Event('teaching-session-expired'))
    const body = await response.json().catch(() => ({})) as ApiErrorShape
    throw new Error(body.message || body.detail || `导出失败（${response.status}）`)
  }
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.append(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 60_000)
}

export function apiPost<T>(path: string, body: unknown, signal?: AbortSignal, headers?: Record<string, string>): Promise<T> {
  return apiRequest<T>(path, { method: 'POST', body: JSON.stringify(body), signal, headers: { 'Content-Type': 'application/json', ...headers } })
}

export function apiPostForm<T>(path: string, body: FormData, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method: 'POST', body, signal })
}

export function apiPut<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method: 'PUT', body: JSON.stringify(body), signal, headers: { 'Content-Type': 'application/json' } })
}

export function apiPatch<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method: 'PATCH', body: JSON.stringify(body), signal, headers: { 'Content-Type': 'application/json' } })
}

export function apiDelete<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method: 'DELETE', body: JSON.stringify(body), signal, headers: { 'Content-Type': 'application/json' } })
}

export function queryString(values: Record<string, string | number | boolean | undefined | null>): string {
  const params = new URLSearchParams()
  Object.entries(values).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      params.set(key, String(value))
    }
  })
  const encoded = params.toString()
  return encoded ? `?${encoded}` : ''
}
