export interface SessionMetadata {
  session_id: string
  server_time: string
  idle_expires_at: string
  absolute_expires_at: string
  idle_timeout_seconds: number
  warning_seconds: number
  activity_throttle_seconds: number
}

export function sessionDeadline(session: SessionMetadata) {
  return Math.min(Date.parse(session.idle_expires_at), Date.parse(session.absolute_expires_at))
}

export function mergeSession(previous: SessionMetadata, current: SessionMetadata): SessionMetadata {
  if (previous.session_id !== current.session_id) return current
  if (Date.parse(previous.server_time) > Date.parse(current.server_time)) return previous
  return { ...current,
    idle_expires_at: new Date(Math.max(Date.parse(previous.idle_expires_at), Date.parse(current.idle_expires_at))).toISOString(),
    absolute_expires_at: new Date(Math.min(Date.parse(previous.absolute_expires_at), Date.parse(current.absolute_expires_at))).toISOString(),
  }
}
