import { Component, ErrorInfo, ReactNode } from 'react'
import { LangCtx } from '../i18n'

// A part of the app loaded on demand (Review, Admin, Account, the editors, the QR code) could not be fetched: after an
// update the server holds only the new build, and a tab opened before it asks for parts that are gone. The page is
// loaded again (once: a part that still fails shows the message below instead of reloading forever).
const RELOAD_KEY = 'reloaded_for_update'
export function reloadOnce(): boolean {
  try {
    const last = Number(sessionStorage.getItem(RELOAD_KEY) || 0)
    if (Date.now() - last < 30000) return false
    sessionStorage.setItem(RELOAD_KEY, String(Date.now()))
  } catch { /* private mode: reload anyway, the guard below still stops a loop within this page */ }
  if ((window as any).__reloading) return false
  ;(window as any).__reloading = true
  window.location.reload()
  return true
}
const isChunkError = (e: unknown) =>
  /dynamically imported module|Importing a module script failed|error loading dynamically imported|Unable to preload/i.test(String((e as any)?.message ?? e))

/** Instead of a blank page when something on it fails to draw: a message and a button to load the page again. */
export class ErrorBoundary extends Component<{ children: ReactNode; resetKey?: string }, { error: unknown }> {
  static contextType = LangCtx
  declare context: React.ContextType<typeof LangCtx>
  state = { error: null as unknown }
  static getDerivedStateFromError(error: unknown) { return { error } }
  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error(error, info.componentStack)
    if (isChunkError(error)) reloadOnce()
  }
  componentDidUpdate(prev: { resetKey?: string }) {
    // another page opened: it gets its own chance to draw
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null })
  }
  render() {
    if (!this.state.error) return this.props.children
    const { t } = this.context
    return (
      <div className="page-error">
        <h3>{t(isChunkError(this.state.error) ? 'err_app_updated' : 'err_page_failed')}</h3>
        <button className="primary" onClick={() => window.location.reload()}>{t('reload_page')}</button>
      </div>
    )
  }
}
