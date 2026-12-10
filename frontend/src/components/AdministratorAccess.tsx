import type { ReactNode } from 'react'
import { Navigate } from 'react-router-dom'
import { useTeachingAccess } from './TeachingAccess'

// Nested inside TeachingAccess: the parent already confirms the server session.
// Also handles an admin tab whose shared cookie is replaced by a teacher login.
export function AdministratorAccess({ children }: { children: ReactNode }) {
  const { teacher } = useTeachingAccess()
  return teacher?.is_admin ? <>{children}</> : <Navigate to="/questions" replace />
}
