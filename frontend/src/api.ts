export class ApiError extends Error {
  constructor(public status: number, public detail: string) { super(detail) }
}

type Opts = { method?: string; body?: any; form?: FormData; raw?: boolean; noReauth?: boolean }

// The reauth modal registers itself here; sensitive actions retry after a successful re-auth.
let reauthHandler: (() => Promise<boolean>) | null = null
export function setReauthHandler(h: () => Promise<boolean>) { reauthHandler = h }
let unauthHandler: (() => void) | null = null
export function setUnauthHandler(h: () => void) { unauthHandler = h }

/** Changes this tab has sent (every request but a GET, counted when it is through): a list remembered before one may
 *  be out of date even while the server's data fingerprint has not been polled yet (see Documents listCache). */
let writes = 0
export const writeCount = () => writes

export async function api<T = any>(path: string, opts: Opts = {}): Promise<T> {
  const method = opts.method || (opts.form || opts.body !== undefined ? 'POST' : 'GET')
  if (method === 'GET') return apiCall<T>(path, opts)
  try { return await apiCall<T>(path, opts) } finally { writes++ }
}

async function apiCall<T>(path: string, opts: Opts): Promise<T> {
  const headers: Record<string, string> = { 'x-requested-with': 'soroka' }
  let body: BodyInit | undefined
  if (opts.form) body = opts.form
  else if (opts.body !== undefined) { headers['content-type'] = 'application/json'; body = JSON.stringify(opts.body) }
  let r: Response
  try {
    r = await fetch(path, { method: opts.method || (body ? 'POST' : 'GET'), headers, body, credentials: 'same-origin' })
  } catch (e) {
    // no answer at all (offline, server unreachable): a TypeError without a detail, which showed no message anywhere
    console.warn(path, e)
    throw new ApiError(0, 'offline')
  }
  if (!r.ok) {
    let detail: string | null = null
    let raw: unknown = null
    try { const j = await r.json(); raw = j.detail; if (typeof j.detail === 'string') detail = j.detail } catch { /* not JSON */ }
    // the server's own error codes are shown in words (errText); everything else gets a code of its own here, never
    // the browser's English status text ("Bad Gateway", "Not Found") or a validation error's raw JSON
    if (detail === null || detail === 'Not Found') {
      console.warn(path, r.status, raw ?? r.statusText)
      detail = statusCode(r.status)
    }
    if (r.status === 403 && detail === 'reauth_required' && !opts.noReauth && reauthHandler) {
      if (await reauthHandler()) return apiCall(path, { ...opts, noReauth: true })
    }
    if (r.status === 401 && (detail === 'not_authenticated' || detail === 'mfa_required') && unauthHandler) unauthHandler()
    throw new ApiError(r.status, detail)
  }
  if (opts.raw) return r as any
  const ct = r.headers.get('content-type') || ''
  return (ct.includes('json') ? r.json() : r.text()) as Promise<T>
}

function statusCode(status: number): string {
  if (status === 404) return 'not_found'
  if (status === 502 || status === 503 || status === 504) return 'server_unavailable' // restarting (an update) or overloaded
  if (status >= 500) return 'server_error'
  if (status === 413) return 'too_large'
  if (status === 429) return 'too_many_requests'
  if (status === 401) return 'not_authenticated'
  if (status === 403) return 'forbidden'
  return 'request_failed'
}

/** GET that resolves to null when the answer is exactly what `last` holds (the previous answer's text), so repeated
 *  polls of unchanged data cost no parsing and no re-render. Pass the same ref each time. */
export async function apiIfChanged<T = any>(path: string, last: { current: string | null }): Promise<T | null> {
  const r: Response = await api(path, { raw: true })
  const text = await r.text()
  if (text === last.current) return null
  last.current = text
  return JSON.parse(text) as T
}

/** Let the browser download from this URL itself (saved to disk as it arrives, not held in the page's memory).
 *  The answer is an attachment, so the page stays where it is. */
export function downloadUrl(url: string) {
  const a = document.createElement('a')
  a.href = url
  document.body.appendChild(a)
  a.click()
  a.remove()
}

/** Fetch a file (POST when there is a body, else GET) and hand it to the browser as a download named `filename`.
 *  The whole file is held in memory first: for small files only (large ones: a link and downloadUrl). */
export async function downloadFile(path: string, filename: string, body?: any) {
  const r: Response = await api(path, { body, raw: true })
  const blob = await r.blob()
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = filename
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 5000)
}

export type Folder = { id: number; parent_id: number | null; name: string; count: number; tags: number[] }
export type Tag = { id: number; name: string; color: string; count: number }
export type User = { id: number; email: string; name: string; role: string; totp_enabled: boolean; ui_lang: string; must_change_password: boolean; is_active: boolean; last_login_at?: string; created_at?: string }
export type DocSummary = {
  id: number; title: string
  /** the title without the file extension it ends in ("Papa, Moldova, VUT.pdf" -> "Papa, Moldova, VUT"): the name
   *  of its downloads, which add their own */
  file_name: string; folder_id: number; status: string; tier: string | null; needs_review: boolean
  page_count: number; received_at: string; updated_at: string; source: string; file_type: string
  language: string; tags: number[]; trashed_at: string | null; first_page_id: number | null; thumb_v: string | null; snippet: string | null; has_pdf: boolean; hits?: { where: 'title' | 'context' | 'text'; text: string; page?: number | null; field?: string }[]
  sender: string; chat: string
}
