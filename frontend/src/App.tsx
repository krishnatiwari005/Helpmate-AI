import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { PipecatClient } from '@pipecat-ai/client-js'
import {
  PipecatClientAudio,
  PipecatClientProvider,
  usePipecatClientMicControl,
  usePipecatClientTransportState,
  usePipecatConversation,
  type BotOutputText,
  type ConversationMessage,
} from '@pipecat-ai/client-react'
import { WebSocketTransport } from '@pipecat-ai/websocket-transport'
import { authApi as api, useAuth, type UserProfile } from './auth'

type Page = 'Home' | 'AI Assistant' | 'My Tasks' | 'Reminders' | 'My Notes' | 'History' | 'Settings'
type Task = { id: number; title: string; due_date?: string; status: string }
type Reminder = {
  id: number
  title: string
  remind_at: string
  timezone_name: string | null
  status: string
  delivery_status: 'scheduled' | 'sending' | 'retrying' | 'not_configured' | 'delivered' | 'failed' | 'cancelled'
  delivery_attempt_count: number
  delivered_at: string | null
  last_delivery_error_category: string | null
}
type Note = { id: number; title?: string; content: string }
const PIPECAT_START_URL =
  (import.meta.env.VITE_PIPECAT_START_URL as string | undefined) ||
  'http://localhost:7860/start'

const navItems: Page[] = ['Home', 'AI Assistant', 'My Tasks', 'Reminders', 'My Notes', 'History', 'Settings']

export default function App() {
  const {
    user,
    loading,
    login,
    register,
    requestPasswordRecovery,
    resetPassword,
    updateTimezone,
    logout,
    revokeVoiceSession,
  } = useAuth()
  if (loading) return <div className="auth-screen"><div className="auth-card"><p>Loading HelpMate...</p></div></div>
  if (!user) return <AuthScreen
    onLogin={login}
    onRegister={register}
    onRequestRecovery={requestPasswordRecovery}
    onResetPassword={resetPassword}
  />
  return <DashboardApp
    user={user}
    onUpdateTimezone={updateTimezone}
    onLogout={async () => {
      await revokeVoiceSession()
      await logout()
    }}
  />
}

function AuthScreen({
  onLogin,
  onRegister,
  onRequestRecovery,
  onResetPassword,
}: {
  onLogin: (email: string, password: string) => Promise<void>
  onRegister: (name: string, email: string, password: string) => Promise<void>
  onRequestRecovery: (email: string) => Promise<void>
  onResetPassword: (token: string, password: string) => Promise<void>
}) {
  type Mode = 'login' | 'register' | 'forgot' | 'reset' | 'reset_success'
  const query = new URLSearchParams(window.location.search)
  const resetToken = query.get('reset') || ''
  const [mode, setMode] = useState<Mode>(() => resetToken ? 'reset' : 'login')
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [submitting, setSubmitting] = useState(false)

  async function submitAuth(event: FormEvent) {
    event.preventDefault()
    setError('')
    if (mode === 'register' || mode === 'reset') {
      if (password.length < 10) {
        setError('Password must be at least 10 characters.')
        return
      }
      if (!/[A-Z]/.test(password)) {
        setError('Password must contain an uppercase letter.')
        return
      }
      if (!/[a-z]/.test(password)) {
        setError('Password must contain a lowercase letter.')
        return
      }
      if (!/[0-9]/.test(password)) {
        setError('Password must contain a number.')
        return
      }
    }
    setSubmitting(true)
    try {
      if (mode === 'register') {
        await onRegister(name, email, password)
        setMode('login')
        setPassword('')
        setNotice('Account created. You can sign in now.')
      } else if (mode === 'login') {
        await onLogin(email, password)
      } else if (mode === 'forgot') {
        await onRequestRecovery(email)
        setNotice('If an eligible account exists, reset instructions will be sent when email delivery is configured.')
      } else if (mode === 'reset') {
        if (password !== confirmPassword) throw new Error('Passwords do not match.')
        await onResetPassword(resetToken, password)
        setMode('reset_success')
        window.history.replaceState(null, '', window.location.pathname)
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Authentication failed.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <main className="auth-screen">
      <section className="auth-card card">
        <div className="brand auth-brand"><span className="brand-mark">H</span><span>HelpMate AI</span></div>
        <h1>{mode === 'login' ? 'Welcome back' : mode === 'register' ? 'Create your account' : mode === 'forgot' ? 'Reset your password' : mode === 'reset' ? 'Choose a new password' : 'Password updated'}</h1>
        <p className="muted">{mode === 'login' ? 'Sign in to access your personal dashboard.' : mode === 'register' ? 'Create a private account for your tasks, reminders and notes.' : mode === 'forgot' ? 'Enter your email. The response is the same whether an account exists or not.' : mode === 'reset' ? 'Use at least 10 characters with upper and lowercase letters and a number.' : 'Your password has been changed. Sign in with your new password.'}</p>
        {(mode === 'login' || mode === 'register') && <div className="auth-tabs">
          <button type="button" className={mode === 'login' ? 'active' : ''} onClick={() => setMode('login')}>Login</button>
          <button type="button" className={mode === 'register' ? 'active' : ''} onClick={() => setMode('register')}>Register</button>
        </div>}
        {['login', 'register', 'forgot', 'reset'].includes(mode) && <form className="auth-form" onSubmit={submitAuth}>
          {mode === 'register' && <input value={name} onChange={event => setName(event.target.value)} placeholder="Name" autoComplete="name" required />}
          {(mode === 'login' || mode === 'register' || mode === 'forgot') && <input value={email} onChange={event => setEmail(event.target.value)} placeholder="Email" type="email" autoComplete="email" required />}
          {(mode === 'login' || mode === 'register' || mode === 'reset') && <input value={password} onChange={event => setPassword(event.target.value)} placeholder={mode === 'reset' ? 'New password' : 'Password'} type="password" minLength={mode === 'register' || mode === 'reset' ? 10 : undefined} autoComplete={mode === 'login' ? 'current-password' : 'new-password'} required />}
          {mode === 'reset' && <input value={confirmPassword} onChange={event => setConfirmPassword(event.target.value)} placeholder="Confirm new password" type="password" minLength={10} autoComplete="new-password" required />}
          {mode === 'register' && <p className="password-hint">Use at least 10 characters with uppercase, lowercase, and a number.</p>}
          {error && <p className="auth-error" role="alert">{error}</p>}
          {notice && <p className="muted" role="status">{notice}</p>}
          <button className="primary" type="submit" disabled={submitting}>{submitting ? 'Please wait...' : mode === 'login' ? 'Login' : mode === 'register' ? 'Create account' : mode === 'forgot' ? 'Send reset link' : 'Save new password'}</button>
        </form>}
        {error && !['login', 'register', 'forgot', 'reset'].includes(mode) && <p className="auth-error" role="alert">{error}</p>}
        {mode !== 'login' && <button type="button" onClick={() => { setMode('login'); setError(''); setNotice('') }}>Back to login</button>}
        {mode === 'login' && <div className="auth-form"><button type="button" onClick={() => { setMode('forgot'); setError(''); setNotice('') }}>Forgot password?</button></div>}
      </section>
    </main>
  )
}

function DashboardApp({ user, onLogout, onUpdateTimezone }: { user: UserProfile; onLogout: () => Promise<void>; onUpdateTimezone: (timezoneName: string) => Promise<void> }) {
  const [page, setPage] = useState<Page>('Home')
  const [tasks, setTasks] = useState<Task[]>([])
  const [reminders, setReminders] = useState<Reminder[]>([])
  const [notes, setNotes] = useState<Note[]>([])
  const [history, setHistory] = useState<Array<{ id: number; kind: string; title: string; created_at: string }>>([])
  const [error, setError] = useState('')

  const refresh = useCallback(async () => {
    try {
      const [taskData, reminderData, noteData, historyData] = await Promise.all([
        api<Task[]>('/api/tasks?status=all'),
        api<Reminder[]>('/api/reminders?status=all'),
        api<Note[]>('/api/notes'),
        api<Array<{ id: number; kind: string; title: string; created_at: string }>>('/api/history'),
      ])
      setTasks(taskData)
      setReminders(reminderData)
      setNotes(noteData)
      setHistory(historyData)
      setError('')
    } catch {
      setError('Dashboard API is offline. Start it with "python main.py api".')
    }
  }, [])

  useEffect(() => {
    window.scrollTo(0, 0)
  }, [page])

  useEffect(() => {
    void refresh()
    void api('/api/conversation', { method: 'DELETE' }).catch(() => {
      setError('Could not clear previous assistant conversation.')
    })
  }, [refresh])

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><span className="brand-mark">H</span><span>HelpMate AI</span></div>
        <nav>
          {navItems.map(item => (
            <button key={item} className={page === item ? 'nav-item active' : 'nav-item'} onClick={() => setPage(item)}>
              <span className="nav-dot" />{item}
            </button>
          ))}
        </nav>
        <div className="sidebar-account">
          <span className="sidebar-user-name">{user.name}</span>
          <button
            type="button"
            className="logout-button"
            onClick={() => void onLogout().catch(() => undefined)}
          >
            Log out
          </button>
        </div>
      </aside>
      <main>
        {page !== 'AI Assistant' && (
          <header className="topbar">
            <div>
              <p className="eyebrow">Personal assistant</p>
              <h1>{page}</h1>
            </div>
            <button className="avatar" title="Settings" onClick={() => setPage('Settings')}>
              {user.name.trim().slice(0, 2).toUpperCase()}
            </button>
          </header>
        )}
        {error && <div className="notice">{error}</div>}
        {page === 'Home' && <Home name={user.name} tasks={tasks} reminders={reminders} notes={notes} setPage={setPage} />}
        {page === 'AI Assistant' && <Assistant refresh={refresh} />}
        {page === 'My Tasks' && <Tasks tasks={tasks} refresh={refresh} />}
        {page === 'Reminders' && <Reminders reminders={reminders} refresh={refresh} />}
        {page === 'My Notes' && <Notes notes={notes} refresh={refresh} />}
        {page === 'History' && <History history={history} />}
        {page === 'Settings' && <Settings user={user} onLogout={onLogout} onUpdateTimezone={onUpdateTimezone} />}
      </main>
    </div>
  )
}

function Card({ title, value, detail }: { title: string; value: string | number; detail: string }) {
  return <section className="card stat-card"><p>{title}</p><strong>{value}</strong><span>{detail}</span></section>
}

function Home({ name, tasks, reminders, notes, setPage }: { name: string; tasks: Task[]; reminders: Reminder[]; notes: Note[]; setPage: (page: Page) => void }) {
  const pending = tasks.filter(task => task.status === 'pending')
  const upcoming = reminders.filter(reminder => reminder.status === 'pending').slice(0, 4)
  const firstName = name.trim().split(/\s+/)[0] || name
  return (
    <div className="content-grid">
      <section className="welcome card">
        <div><p className="eyebrow">Your personal assistant</p><h2>Welcome back, {firstName}!</h2><p>What would you like to do today?</p></div>
        <button className="primary" onClick={() => setPage('AI Assistant')}>Start conversation</button>
      </section>
      <div className="stats">
        <Card title="Pending tasks" value={pending.length} detail="Across your task list" />
        <Card title="Reminders" value={upcoming.length} detail="Still upcoming" />
        <Card title="Saved notes" value={notes.length} detail="Open My Notes" />
      </div>
      <section className="card list-card">
        <div className="section-heading"><h3>Today's tasks</h3><button onClick={() => setPage('My Tasks')}>View all</button></div>
        {pending.length ? pending.slice(0, 5).map(task => <div className="row" key={task.id}><span className="check" /><div><strong>{task.title}</strong><small>{task.due_date || 'No due date'}</small></div></div>) : <p className="empty">No pending tasks.</p>}
      </section>
      <section className="card list-card">
        <div className="section-heading"><h3>Upcoming reminders</h3><button onClick={() => setPage('Reminders')}>View all</button></div>
        {upcoming.length ? upcoming.map(reminder => <div className="row" key={reminder.id}><span className="clock">◷</span><div><strong>{reminder.title}</strong><small>{reminder.remind_at}</small></div></div>) : <p className="empty">No upcoming reminders.</p>}
      </section>
    </div>
  )
}

function Assistant({ refresh }: { refresh: () => Promise<void> }) {
  const { setVoiceSession, revokeVoiceSession } = useAuth()
  const client = useMemo(() => new PipecatClient({
    transport: new WebSocketTransport(),
    enableMic: true,
    enableCam: false,
  }), [])

  return (
    <PipecatClientProvider client={client}>
      <AssistantSession
        client={client}
        refresh={refresh}
        setVoiceSession={setVoiceSession}
        revokeVoiceSession={revokeVoiceSession}
      />
    </PipecatClientProvider>
  )
}

function AssistantSession({
  client,
  refresh,
  setVoiceSession,
  revokeVoiceSession,
}: {
  client: PipecatClient
  refresh: () => Promise<void>
  setVoiceSession: (sessionToken: string) => void
  revokeVoiceSession: () => Promise<void>
}) {
  const transportState = usePipecatClientTransportState()
  const { enableMic, isMicEnabled } = usePipecatClientMicControl()
  const handleMessageUpdated = useCallback((message: ConversationMessage) => {
    if (message.role === 'function_call' && message.functionCall?.status === 'completed') {
      void refresh()
    }
  }, [refresh])
  const { messages, sendText } = usePipecatConversation({
    onMessageUpdated: handleMessageUpdated,
  })
  const [connecting, setConnecting] = useState(false)
  const [voiceError, setVoiceError] = useState('')
  const [showConversation, setShowConversation] = useState(true)
  const [draft, setDraft] = useState('')
  const connectionAttempt = useRef(0)
  const connectionInProgress = useRef(false)
  const connected = transportState === 'connected' || transportState === 'ready'

  useEffect(() => () => {
    connectionAttempt.current += 1
    void revokeVoiceSession()
    void client.disconnect()
  }, [client, revokeVoiceSession])

  useEffect(() => {
    if (!connected) return
    const timer = window.setInterval(() => { void refresh() }, 2000)
    return () => window.clearInterval(timer)
  }, [connected, refresh])

  async function startCall(initialMessage?: string) {
    if (connectionInProgress.current) return
    if (connected) {
      if (initialMessage) await sendText(initialMessage)
      return
    }

    connectionInProgress.current = true
    const attempt = ++connectionAttempt.current
    setConnecting(true)
    setVoiceError('')
    try {
      const voiceSession = await api<{ session_token: string; expires_at: string }>(
        '/api/voice/session',
        { method: 'POST' },
      )
      const response = await client.startBot({
        endpoint: PIPECAT_START_URL,
        requestData: {
          transport: 'websocket',
        },
      })
      if (attempt !== connectionAttempt.current) return
      const runnerToken = websocketRunnerToken(response)
      await api<{ bound: boolean }>('/api/voice/session/bind', {
        method: 'POST',
        body: JSON.stringify({
          session_token: voiceSession.session_token,
          runner_token: runnerToken,
        }),
      })
      setVoiceSession(voiceSession.session_token)
      const connectParams = websocketConnectionParams(response)
      await client.connect(connectParams)
      if (attempt !== connectionAttempt.current) {
        await client.disconnect()
        return
      }
      if (initialMessage) {
        setShowConversation(true)
        await sendText(initialMessage)
      }
    } catch (error) {
      if (attempt === connectionAttempt.current) {
        setVoiceError(error instanceof Error
          ? `Could not connect to the Pipecat voice agent: ${error.message}`
          : 'Could not connect to the Pipecat voice agent.')
        await client.disconnect()
      }
    } finally {
      if (attempt === connectionAttempt.current) {
        connectionInProgress.current = false
        setConnecting(false)
      }
    }
  }

  async function send(message: string) {
    const text = message.trim()
    if (!text || connectionInProgress.current) return
    setShowConversation(true)
    setDraft('')
    try {
      if (connected) await sendText(text)
      else await startCall(text)
    } catch (error) {
      setVoiceError(error instanceof Error ? error.message : 'Could not send your message to the voice agent.')
    }
  }

  async function endCall() {
    connectionAttempt.current += 1
    connectionInProgress.current = false
    setConnecting(false)
    await revokeVoiceSession()
    await client.disconnect()
  }

  async function toggleFullscreen() {
    try {
      if (document.fullscreenElement) await document.exitFullscreen()
      else await document.documentElement.requestFullscreen()
    } catch {
      setVoiceError('Fullscreen mode is not available in this browser.')
    }
  }

  const state = connecting ? 'thinking' : connected && isMicEnabled ? 'listening' : 'idle'
  const statusText = connecting ? 'Connecting to Pipecat' : connected ? isMicEnabled ? 'Listening' : 'Microphone muted' : 'Ready to talk'
  const suggestions = [
    'How do I add a task for tomorrow?',
    'How can I set a reminder?',
    'What can you help me with?',
    'Explain what an API is',
    'Help me plan my day',
  ]

  return (
    <section className="assistant-screen">
      <div className="assistant-page-heading">
        <div>
          <p>AI Assistant</p>
          <span>Talk with HelpMate AI for your everyday tasks, questions and more.</span>
        </div>
        <div className="assistant-page-actions">
          <span className={`ready-badge ${state}`}><i />{statusText}</span>
          <button type="button" className="round-utility" title="Enter or exit fullscreen" aria-label="Toggle fullscreen" onClick={() => void toggleFullscreen()}>
            <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M8 3H5a2 2 0 0 0-2 2v3m13-5h3a2 2 0 0 1 2 2v3M3 16v3a2 2 0 0 0 2 2h3m13-5v3a2 2 0 0 1-2 2h-3" /></svg>
          </button>
        </div>
      </div>
      <div className="assistant-layout">
        <div className="voice-hero">
          <PipecatClientAudio />
          <div className={`orb-wrap ${state}`} aria-hidden="true"><div className="help-orb" /></div>
          <div className="voice-label"><span>✦</span> Voice Assistant</div>
          <h2>HelpMate <em>AI</em></h2>
          <h3>Your Everyday Voice Assistant</h3>
          <p className="voice-tagline">Talk, ask, plan, remind and stay organized<br />with your AI companion.</p>
          <div className="voice-controls">
            <button type="button" className={`round-control chat-control ${showConversation ? 'selected' : ''}`} title="Show conversation" aria-label="Show conversation" onClick={() => setShowConversation(value => !value)}>
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H6l-3 2v-6a7.5 7.5 0 1 1 17-3.5Z" /><path d="M8 11h8m-8 3h5" /></svg>
            </button>
            <button
              type="button"
              className={`call-button ${state}`}
              onClick={() => connected ? enableMic(!isMicEnabled) : void startCall()}
              disabled={connecting}
              aria-label={connected ? isMicEnabled ? 'Mute microphone' : 'Unmute microphone' : 'Start voice call'}
              title={connected ? isMicEnabled ? 'Mute microphone' : 'Unmute microphone' : 'Start voice call'}
            >
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 14a3 3 0 0 0 3-3V6a3 3 0 0 0-6 0v5a3 3 0 0 0 3 3Z" /><path d="M19 11a7 7 0 0 1-14 0M12 18v4m-4 0h8" /></svg>
            </button>
            <button type="button" className="round-control hangup-control" title="End conversation" aria-label="End conversation" onClick={() => void endCall()} disabled={!connected && !connecting}>
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4.5 15.5a12 12 0 0 1 15 0l1.5 1.2-2.2 3.1a1.5 1.5 0 0 1-1.8.5l-2.5-1a1.5 1.5 0 0 1-.9-1.3l-.1-1.2a13 13 0 0 0-3 0l-.1 1.2a1.5 1.5 0 0 1-.9 1.3l-2.5 1a1.5 1.5 0 0 1-1.8-.5L3 16.7Z" /></svg>
            </button>
          </div>
          <p className="tap-hint">{connected ? 'Your audio is connected to the HelpMate voice pipeline.' : 'Tap the microphone to start a continuous voice conversation.'}</p>
          {voiceError && <p className="voice-error" role="alert">{voiceError}</p>}
        </div>
        <aside className="try-saying">
          <h3><span>✦</span> Try saying</h3>
          {suggestions.map((suggestion, index) => (
            <button type="button" key={suggestion} disabled={connecting} onClick={() => void send(suggestion)}>
              <span className="suggestion-icon">{['✓', '♧', '☷', '▣', '◷'][index]}</span>
              <span>{suggestion}</span>
            </button>
          ))}
        </aside>
        {showConversation && (
          <section className="conversation-panel">
            <div className="conversation-heading"><h3>Conversation</h3><button type="button" onClick={() => setShowConversation(false)} aria-label="Hide conversation">Hide</button></div>
            <div className="chat-area">
              {messages.map((message, index) => {
                const isToolCall = message.role === 'function_call'
                const text = isToolCall
                  ? `${message.functionCall?.function_name?.replace(/_/g, ' ') || 'Assistant tool'} · ${message.functionCall?.status || 'started'}`
                  : conversationMessageText(message)
                return <div className={`bubble ${isToolCall ? 'function-call' : message.role}`} key={message.functionCall?.tool_call_id || message.msgId || `${message.role}-${message.createdAt}-${index}`}>{text}</div>
              })}
              {!messages.length && <p className="empty">Start a voice call or send a message to talk with HelpMate.</p>}
            </div>
            <form className="conversation-input" onSubmit={event => { event.preventDefault(); void send(draft) }}>
              <input value={draft} onChange={event => setDraft(event.target.value)} placeholder="Message HelpMate..." aria-label="Message HelpMate" />
              <button className="send" type="submit" disabled={!draft.trim() || connecting} aria-label="Send message">Send</button>
            </form>
          </section>
        )}
      </div>
    </section>
  )
}

function websocketRunnerToken(response: unknown): string {
  if (!response || typeof response !== 'object' || !('token' in response) || typeof response.token !== 'string' || !response.token) {
    throw new Error('The Pipecat runner did not return a WebSocket session token.')
  }
  return response.token
}

function websocketConnectionParams(response: unknown): { wsUrl: string } {
  if (!response || typeof response !== 'object' || !('wsUrl' in response) || typeof response.wsUrl !== 'string') {
    throw new Error('The Pipecat runner did not return a WebSocket URL.')
  }
  const socketUrl = new URL(response.wsUrl)
  if ('token' in response && typeof response.token === 'string' && response.token) {
    socketUrl.searchParams.set('token', response.token)
  }
  return { wsUrl: socketUrl.toString() }
}

function conversationMessageText(message: ConversationMessage): string {
  return message.parts.map(part => {
    if (typeof part.text === 'string' || typeof part.text === 'number') return String(part.text)
    if (isBotOutputText(part.text)) return `${part.text.spoken}${part.text.unspoken}`
    return ''
  }).join('')
}

function isBotOutputText(value: unknown): value is BotOutputText {
  return typeof value === 'object' && value !== null && 'spoken' in value && 'unspoken' in value
    && typeof value.spoken === 'string' && typeof value.unspoken === 'string'
}

function Tasks({ tasks, refresh }: { tasks: Task[]; refresh: () => Promise<void> }) {
  const [title, setTitle] = useState('')
  const [dueDate, setDueDate] = useState('')
  async function add(event: FormEvent) {
    event.preventDefault()
    if (!title.trim()) return
    await api('/api/tasks', { method: 'POST', body: JSON.stringify({ title, due_date: dueDate || null }) })
    setTitle(''); setDueDate(''); await refresh()
  }
  return (
    <section className="card manager">
      <form className="inline-form" onSubmit={add}><input value={title} onChange={e => setTitle(e.target.value)} placeholder="New task" /><input type="date" value={dueDate} onChange={e => setDueDate(e.target.value)} /><button className="primary" type="submit">Add task</button></form>
      <div className="task-list">{tasks.map(task => (
        <div className="manager-row" key={task.id}>
          <button className={task.status === 'completed' ? 'check done' : 'check'} title="Complete" onClick={async () => { await api(`/api/tasks/${task.id}/complete`, { method: 'POST' }); await refresh() }} />
          <div className="grow"><strong className={task.status === 'completed' ? 'completed' : ''}>{task.title}</strong><small>{task.due_date || 'No due date'}</small></div>
          <button className="danger" onClick={async () => { await api(`/api/tasks/${task.id}`, { method: 'DELETE' }); await refresh() }}>Delete</button>
        </div>
      ))}{!tasks.length && <p className="empty">No tasks saved yet.</p>}</div>
    </section>
  )
}

function Reminders({ reminders, refresh }: { reminders: Reminder[]; refresh: () => Promise<void> }) {
  const [title, setTitle] = useState('')
  const [at, setAt] = useState('')
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editAt, setEditAt] = useState('')
  const [error, setError] = useState('')
  async function add(event: FormEvent) {
    event.preventDefault()
    if (!title.trim() || !at) return
    try {
      setError('')
      await api('/api/reminders', { method: 'POST', body: JSON.stringify({ title, remind_at: at }) })
      setTitle(''); setAt(''); await refresh()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Could not create reminder.')
    }
  }
  async function saveEdit(reminder: Reminder) {
    if (!editAt) return
    try {
      setError('')
      await api(`/api/reminders/${reminder.id}`, { method: 'PATCH', body: JSON.stringify({ remind_at: editAt }) })
      setEditingId(null); setEditAt(''); await refresh()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Could not update reminder.')
    }
  }
  async function complete(reminder: Reminder) {
    try {
      setError('')
      await api(`/api/reminders/${reminder.id}/complete`, { method: 'POST' })
      await refresh()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Could not complete reminder.')
    }
  }
  async function remove(reminder: Reminder) {
    try {
      setError('')
      await api(`/api/reminders/${reminder.id}`, { method: 'DELETE' })
      await refresh()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Could not delete reminder.')
    }
  }
  return (
    <section className="card manager">
      <form className="inline-form" onSubmit={add}>
        <input value={title} onChange={e => setTitle(e.target.value)} placeholder="Reminder" aria-label="Reminder title" required />
        <input type="datetime-local" value={at} onChange={e => setAt(e.target.value)} aria-label="Reminder date and time" required />
        <span className="muted">{Intl.DateTimeFormat().resolvedOptions().timeZone}</span>
        <button className="primary" type="submit">Add reminder</button>
      </form>
      {error && <p className="auth-error" role="alert">{error}</p>}
      <div>{reminders.map(reminder => <div className="manager-row" key={reminder.id}>
        <span className="clock">◷</span>
        <div className="grow">
          <strong>{reminder.title}</strong>
          {editingId === reminder.id
            ? <input type="datetime-local" value={editAt} onChange={event => setEditAt(event.target.value)} aria-label="Updated reminder date and time" />
            : <small>{formatReminderTime(reminder.remind_at, reminder.timezone_name)}</small>}
          <small>Reminder: {reminder.status} · Delivery: {reminder.delivery_status.replace(/_/g, ' ')}{reminder.delivery_attempt_count ? ` · Attempts: ${reminder.delivery_attempt_count}` : ''}</small>
          {reminder.last_delivery_error_category && <small className="auth-error">Delivery issue: {reminder.last_delivery_error_category.replace(/_/g, ' ')}</small>}
        </div>
        {editingId === reminder.id
          ? <><button onClick={() => void saveEdit(reminder)}>Save time</button><button onClick={() => { setEditingId(null); setEditAt('') }}>Cancel edit</button></>
          : reminder.status === 'pending' && <>
            <button onClick={() => { setEditingId(reminder.id); setEditAt(toReminderInputValue(reminder.remind_at, reminder.timezone_name)) }}>Edit time</button>
            <button onClick={() => void complete(reminder)}>Complete</button>
            <button className="danger" onClick={() => void remove(reminder)}>Cancel reminder</button>
          </>}
      </div>)}</div>
    </section>
  )
}

function formatReminderTime(value: string, timezoneName: string | null): string {
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
      ...(timezoneName ? { timeZone: timezoneName } : {}),
    }).format(new Date(value))
  } catch {
    return new Date(value).toLocaleString()
  }
}

function toReminderInputValue(value: string, timezoneName: string | null): string {
  const parts = new Intl.DateTimeFormat('en-CA', {
    ...(timezoneName ? { timeZone: timezoneName } : {}),
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(value))
  const values = Object.fromEntries(parts.map(part => [part.type, part.value]))
  return `${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}`
}

function Notes({ notes, refresh }: { notes: Note[]; refresh: () => Promise<void> }) {
  const [query, setQuery] = useState('')
  const [title, setTitle] = useState('')
  const [content, setContent] = useState('')
  const [editing, setEditing] = useState<number | null>(null)
  async function save(event: FormEvent) {
    event.preventDefault()
    if (!content.trim()) return
    if (editing) await api(`/api/notes/${editing}`, { method: 'PATCH', body: JSON.stringify({ title, content }) })
    else await api('/api/notes', { method: 'POST', body: JSON.stringify({ title, content }) })
    setTitle(''); setContent(''); setEditing(null); await refresh()
  }
  async function search() {
    try {
      const found = await api<Note[]>(`/api/notes?q=${encodeURIComponent(query)}`)
      if (found.length) {
        setTitle(found[0].title || '')
        setContent(found[0].content)
        setEditing(found[0].id)
      }
    } catch { /* Notice is handled by the parent refresh state. */ }
  }
  return (
    <section className="notes-layout">
      <div className="card note-search"><div className="search-row"><input value={query} onChange={e => setQuery(e.target.value)} placeholder="Search notes..." /><button onClick={() => void search()}>Search</button></div>{notes.map(note => <button className="note-list-item" key={note.id} onClick={() => { setEditing(note.id); setTitle(note.title || ''); setContent(note.content) }}><strong>{note.title || 'Untitled note'}</strong><span>{note.content}</span></button>)}</div>
      <form className="card note-editor" onSubmit={save}><input value={title} onChange={e => setTitle(e.target.value)} placeholder="Note title" /><textarea value={content} onChange={e => setContent(e.target.value)} placeholder="Write a note..." /><div className="editor-actions">{editing && <button type="button" className="danger" onClick={async () => { await api(`/api/notes/${editing}`, { method: 'DELETE' }); setEditing(null); setTitle(''); setContent(''); await refresh() }}>Delete</button>}<button className="primary" type="submit">Save note</button></div></form>
    </section>
  )
}

function History({ history }: { history: Array<{ id: number; kind: string; title: string; created_at: string }> }) {
  return <section className="card list-card history-list">{history.length ? history.map(item => <div className="row" key={item.id}><span className="clock">◷</span><div><strong>{item.title}</strong><small>{item.kind} · {item.created_at}</small></div></div>) : <p className="empty">No activity recorded yet.</p>}</section>
}

function Settings({
  user,
  onLogout,
  onUpdateTimezone,
}: {
  user: UserProfile
  onLogout: () => Promise<void>
  onUpdateTimezone: (timezoneName: string) => Promise<void>
}) {
  const [voice, setVoice] = useState(true)
  const [timezoneName, setTimezoneName] = useState(user.timezone_name || Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [timezoneMessage, setTimezoneMessage] = useState('')
  const [savingTimezone, setSavingTimezone] = useState(false)
  return (
    <section className="card settings-card">
      <h3>Account</h3>
      <p><strong>{user.name}</strong><br /><span className="muted">{user.email}</span></p>
      <form className="inline-form" onSubmit={event => { event.preventDefault(); setSavingTimezone(true); void onUpdateTimezone(timezoneName).then(() => setTimezoneMessage('Timezone saved.')).catch(caught => setTimezoneMessage(caught instanceof Error ? caught.message : 'Could not save timezone.')).finally(() => setSavingTimezone(false)) }}>
        <label htmlFor="account-timezone">Reminder timezone</label>
        <input id="account-timezone" value={timezoneName} onChange={event => setTimezoneName(event.target.value)} placeholder="Region/City" required />
        <button type="submit" disabled={savingTimezone}>{savingTimezone ? 'Saving...' : 'Save timezone'}</button>
        {timezoneMessage && <span role="status">{timezoneMessage}</span>}
      </form>
      <h3>Assistant preferences</h3>
      <label><span>Voice responses</span><input type="checkbox" checked={voice} onChange={e => setVoice(e.target.checked)} /></label>
      <label><span>Default task view</span><select><option>Pending tasks</option><option>All tasks</option></select></label>
      <p className="muted">Provider and API settings remain on the server.</p>
      <button className="danger" type="button" onClick={() => void onLogout().catch(() => undefined)}>Logout</button>
    </section>
  )
}
