import { requestScope } from './session'
import { captureCSRF, csrfHeaders } from './csrf'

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

function responseError(status: number, body: ApiErrorShape): ApiError {
  const details = body.details
  const validationMessage = Array.isArray(details)
    ? details.map((detail: { msg?: string }) => detail.msg).filter(Boolean).join('；') : ''
  return new ApiError(validationMessage || body.message || body.detail || `请求失败（${status}）`, status, body.code, details)
}

async function apiResponse<T>(path: string, options: RequestInit, read: (response: Response) => Promise<T>): Promise<T> {
  const authentication = /^\/(?:auth|teaching-auth|import-auth)\//.test(path)
  const scope = requestScope(options.signal ?? undefined, authentication)
  try {
    const headers = new Headers(options.headers)
    if (!['GET', 'HEAD', 'OPTIONS'].includes((options.method ?? 'GET').toUpperCase())) {
      for (const [name, value] of Object.entries(csrfHeaders())) headers.set(name, value)
    }
    const response = await fetch(`${API_BASE_URL}${path}`, { ...options, headers, signal: scope.signal, credentials: 'include' })
    scope.assertCurrent()
    captureCSRF(response.headers.get('X-CSRF-Token'))
    if (!response.ok) {
      const body = await response.json().catch(() => ({})) as ApiErrorShape
      scope.assertCurrent()
      if (response.status === 401 && !authentication) scope.expire()
      throw responseError(response.status, body)
    }
    const value = response.status === 204 ? undefined as T : await read(response)
    scope.assertCurrent()
    return value
  } finally { scope.close() }
}

async function apiRequest<T>(path: string, options: RequestInit): Promise<T> {
  return apiResponse(path, options, response => response.json() as Promise<T>)
}

export function apiBlob(path: string, options: RequestInit = {}): Promise<Blob> {
  return apiResponse(path, options, response => response.blob())
}

export function apiUploadForm<T>(path: string, body: FormData, onProgress: (percent: number) => void, onStatus?: (status: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const scope = requestScope()
    const request = new XMLHttpRequest()
    const abort = () => request.abort()
    const close = () => { scope.signal.removeEventListener('abort', abort); scope.close() }
    scope.signal.addEventListener('abort', abort, { once: true })
    request.open('POST', apiUrl(path))
    request.withCredentials = true
    for (const [name, value] of Object.entries(csrfHeaders())) request.setRequestHeader(name, value)
    request.upload.onprogress = event => {
      if (event.lengthComputable && !scope.signal.aborted) onProgress(Math.round(event.loaded / event.total * 100))
    }
    request.onload = () => {
      try {
        scope.assertCurrent()
        captureCSRF(request.getResponseHeader('X-CSRF-Token'))
        let value: unknown
        try { value = JSON.parse(request.responseText || '{}') }
        catch { if (request.status >= 200 && request.status < 300) throw new Error('上传响应格式无效'); value = {} }
        if (request.status < 200 || request.status >= 300) {
          if (request.status === 401) scope.expire()
          reject(responseError(request.status, value as ApiErrorShape))
        } else { onStatus?.(request.status); resolve(value as T) }
      } catch (cause) { reject(cause) }
      finally { close() }
    }
    request.onerror = () => { close(); reject(new Error('上传网络错误')) }
    request.onabort = () => { close(); reject(new DOMException('登录状态已变更', 'AbortError')) }
    request.send(body)
  })
}

export function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { signal })
}

export async function downloadAssignmentExport(assignmentId: string, jobId: string, filename: string, signal?: AbortSignal): Promise<void> {
  const blob = await apiBlob(`/assignments/${assignmentId}/export-jobs/${jobId}/download`, { signal })
  const url = URL.createObjectURL(blob)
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
