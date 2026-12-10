// Memory only; never persisted in URLs or localStorage. It cannot log in by itself.
let token: string | null = null
export function captureCSRF(value: string | null) { if (value) token = value }
export function csrfHeaders() { return token ? { 'X-CSRF-Token': token } : {} }
