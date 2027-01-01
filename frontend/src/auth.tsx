import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'

export type UserProfile = {
  id: number
  name: string
  email: string
  is_active: boolean
  timezone_name: string | null
  created_at: string
  updated_at: string
}

type AuthResult = {
  access_token: string
  token_type: string
  user: UserProfile
}

type AuthContextValue = {
  user: UserProfile | null
  loading: boolean
  login: (email: string, password: string) => Promise<void>
  register: (name: string, email: string, password: string) => Promise<void>
  requestPasswordRecovery: (email: string) => Promise<void>
  resetPassword: (token: string, newPassword: string) => Promise<void>
  updateTimezone: (timezoneName: string) => Promise<void>
  logout: () => Promise<void>
  refreshAccessToken: () => Promise<boolean>
  setVoiceSession: (sessionToken: string) => void
  revokeVoiceSession: () => Promise<void>
}

const API =
  (import.meta.env.VITE_HELPMATE_API_URL as string | undefined)?.replace(/\/$/, '') ||
  `http://${window.location.hostname}:8000`

let accessToken: string | null = null
let activeVoiceSessionToken: string | null = null
let refreshPromise: Promise<boolean> | null = null

function readCookie(name: string): string | null {
  const prefix = `${name}=`
  const item = document.cookie
    .split(';')
    .map(cookie => cookie.trim())
    .find(cookie => cookie.startsWith(prefix))
  return item ? decodeURIComponent(item.slice(prefix.length)) : null
}

async function readError(response: Response): Promise<string> {
  try {
    const body = await response.json()
    if (typeof body.detail === 'string') return body.detail
    if (Array.isArray(body.detail)) {
      const messages = body.detail
        .map((item: unknown) => {
          if (!item || typeof item !== 'object') return ''
          const detail = item as { msg?: unknown; loc?: unknown[] }
          if (typeof detail.msg !== 'string') return ''
          if (detail.msg.startsWith('Value error,')) {
            return detail.msg.replace(/^Value error,\s*/, '')
          }
          return detail.msg
        })
        .filter(Boolean)
      if (messages.length) return messages.join(' ')
    }
  } catch {
    // Fall back to the status text.
  }
  return 'The request could not be completed.'
}

async function refreshAccessToken(): Promise<boolean> {
  if (refreshPromise) return refreshPromise
  refreshPromise = (async () => {
    const headers = new Headers()
    const csrfToken = readCookie('helpmate_csrf')
    if (csrfToken) headers.set('X-CSRF-Token', csrfToken)
    const response = await fetch(`${API}/api/auth/refresh`, {
      method: 'POST',
      headers,
      credentials: 'include',
    })
    if (!response.ok) {
      accessToken = null
      return false
    }
    const result = (await response.json()) as AuthResult
    accessToken = result.access_token
    return true
  })()
  try {
    return await refreshPromise
  } finally {
    refreshPromise = null
  }
}

export async function authApi<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  async function send(includeAccessToken: boolean): Promise<Response> {
    const headers = new Headers(options.headers)
    headers.set('Content-Type', 'application/json')
    if (['POST', 'PUT', 'PATCH', 'DELETE'].includes((options.method || 'GET').toUpperCase())) {
      const csrfToken = readCookie('helpmate_csrf')
      if (csrfToken) headers.set('X-CSRF-Token', csrfToken)
    }
    if (includeAccessToken && accessToken) {
      headers.set('Authorization', `Bearer ${accessToken}`)
    }
    return fetch(`${API}${path}`, {
      ...options,
      headers,
      credentials: 'include',
    })
  }

  let response = await send(true)
  if (
    response.status === 401 &&
    !path.startsWith('/api/auth/login') &&
    !path.startsWith('/api/auth/register') &&
    !path.startsWith('/api/auth/refresh')
  ) {
    if (await refreshAccessToken()) {
      response = await send(true)
    }
  }
  if (!response.ok) throw new Error(await readError(response))
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<UserProfile | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    void (async () => {
      try {
        let profile = await authApi<UserProfile>('/api/auth/me')
        if (!profile.timezone_name) {
          const timezoneName = Intl.DateTimeFormat().resolvedOptions().timeZone
          if (timezoneName) {
            try {
              profile = await authApi<UserProfile>('/api/account/timezone', {
                method: 'PUT',
                body: JSON.stringify({ timezone_name: timezoneName }),
              })
            } catch {
              // Keep the authenticated profile if timezone saving is unavailable.
            }
          }
        }
        setUser(profile)
      } catch {
        setUser(null)
      } finally {
        setLoading(false)
      }
    })()
  }, [])

  const login = useCallback(async (email: string, password: string) => {
    const result = await authApi<AuthResult>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ email, password }),
    })
    accessToken = result.access_token
    setUser(result.user)
  }, [])

  const register = useCallback(async (name: string, email: string, password: string) => {
    await authApi<{ user: UserProfile }>('/api/auth/register', {
      method: 'POST',
      body: JSON.stringify({
        name,
        email,
        password,
        timezone_name: Intl.DateTimeFormat().resolvedOptions().timeZone || null,
      }),
    })
    accessToken = null
    setUser(null)
  }, [])

  const requestPasswordRecovery = useCallback(async (email: string) => {
    await authApi('/api/auth/recovery/request', {
      method: 'POST',
      body: JSON.stringify({ email }),
    })
  }, [])

  const resetPassword = useCallback(async (token: string, newPassword: string) => {
    await authApi('/api/auth/recovery/confirm', {
      method: 'POST',
      body: JSON.stringify({ token, new_password: newPassword }),
    })
  }, [])

  const updateTimezone = useCallback(async (timezoneName: string) => {
    const profile = await authApi<UserProfile>('/api/account/timezone', {
      method: 'PUT',
      body: JSON.stringify({ timezone_name: timezoneName }),
    })
    setUser(profile)
  }, [])

  const logout = useCallback(async () => {
    try {
      await authApi<{ logged_out: boolean }>('/api/auth/logout', { method: 'POST' })
    } finally {
      accessToken = null
      activeVoiceSessionToken = null
      refreshPromise = null
      setUser(null)
    }
  }, [])

  const setVoiceSession = useCallback((sessionToken: string) => {
    activeVoiceSessionToken = sessionToken
  }, [])

  const revokeVoiceSession = useCallback(async () => {
    if (!activeVoiceSessionToken) return
    const sessionToken = activeVoiceSessionToken
    try {
      await authApi<{ revoked: boolean }>('/api/voice/session/revoke', {
        method: 'POST',
        body: JSON.stringify({ session_token: sessionToken }),
      })
    } catch {
      // Network failures must not prevent local logout or leak auth state.
    } finally {
      activeVoiceSessionToken = null
    }
  }, [])

  const value = useMemo(
    () => ({
      user,
      loading,
      login,
      register,
      requestPasswordRecovery,
      resetPassword,
      updateTimezone,
      logout,
      refreshAccessToken,
      setVoiceSession,
      revokeVoiceSession,
    }),
    [
      user,
      loading,
      login,
      register,
      requestPasswordRecovery,
      resetPassword,
      updateTimezone,
      logout,
      setVoiceSession,
      revokeVoiceSession,
    ],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext)
  if (!value) throw new Error('useAuth must be used inside AuthProvider')
  return value
}
