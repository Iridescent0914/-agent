import { matchPath } from 'react-router-dom'

const protectedPaths = [
  '/',
  '/admin/invitations',
  '/admin/overview',
  '/account/security',
  '/analytics', '/questions', '/questions/:questionId', '/question-imports', '/knowledge-exam-tree',
  '/students', '/students/:studentId', '/classes', '/assignments', '/assignments/new',
  '/assignments/weekly-summary/new', '/assignments/:assignmentId', '/assignments/:assignmentId/answer-uploads',
  '/paper-instances/:paperInstanceId', '/paper-instances/:paperInstanceId/print',
  '/paper-instances/:paperInstanceId/recognize', '/paper-instances/:paperInstanceId/grading', '/grading',
]

export function accountHome(isAdmin: boolean): string {
  return isAdmin ? '/admin/overview' : '/analytics'
}

export function safeReturnTo(value: string | null | undefined): string {
  if (!value?.startsWith('/') || value.startsWith('//') || /[\\\u0000-\u001f\u007f]/.test(value)) return '/'
  try {
    const url = new URL(value, window.location.origin)
    const decoded = decodeURIComponent(url.pathname)
    if (url.origin !== window.location.origin || decoded.startsWith('//') || /[\\\u0000-\u001f\u007f]/.test(decoded)) return '/'
    if (!protectedPaths.some(path => matchPath({ path, end: true }, url.pathname))) return '/'
    return `${url.pathname}${url.search}${url.hash}`
  } catch { return '/' }
}

// An allowed local URL may still belong to another role after switching accounts.
export function returnToForAccount(value: string | null | undefined, isAdmin: boolean): string {
  const target = safeReturnTo(value)
  const pathname = new URL(target, window.location.origin).pathname
  if (pathname === '/') return accountHome(isAdmin)
  return !isAdmin && pathname.startsWith('/admin/') ? '/questions' : target
}

export function frozenExportPath(pathname: string): boolean {
  const id = window.__PAPER_EXPORT__?.view.paper_instance_id
  return !!id && pathname === `/paper-instances/${encodeURIComponent(id)}/print`
}
