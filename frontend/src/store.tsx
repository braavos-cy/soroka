import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { api, apiIfChanged, Folder, Tag, User } from './api'
import { errText, useT } from './i18n'

type Store = {
  user: User
  folders: Folder[]
  tags: Tag[]
  tagById: Map<number, Tag> // one lookup for every tag list on the page
  reviewCount: number
  rejectedNew: number
  tagMaxLen: number
  docTotal: number
  unfiledTotal: number // documents in no folder ("Not in folders")
  reload: () => void
  /** a short message at the bottom; `action`: a button in it (Undo), the message then stays longer */
  toast: (msg: string, action?: ToastAction) => void
}
/** The data fingerprint the open lists were last reloaded for (null before the first status check): a list remembered
 *  for another version is fetched again when it is shown (see Documents listCache). */
let dataVersion: string | null = null
export const currentDataVersion = () => dataVersion


export type ToastAction = { label: string; run: () => void }

// while the processing queues are busy, other open pages are told to reload at most this often
const BUSY_RELOAD_MS = 20000
export const StoreCtx = createContext<Store>(null as any)
export const useStore = () => useContext(StoreCtx)

export function StoreProvider({ user: initialUser, children }: { user: User; children: React.ReactNode }) {
  const [user, setUser] = useState<User>(initialUser)
  useEffect(() => setUser(initialUser), [initialUser])
  const [folders, setFolders] = useState<Folder[]>([])
  const [tags, setTags] = useState<Tag[]>([])
  const [reviewCount, setReviewCount] = useState(0)
  const [msg, setMsg] = useState<{ text: string; action?: ToastAction } | null>(null)
  const { t } = useT()
  const [rejectedNew, setRejectedNew] = useState(0)
  const [tagMaxLen, setTagMaxLen] = useState(40)
  const [docTotal, setDocTotal] = useState(0)
  const [unfiledTotal, setUnfiledTotal] = useState(0)
  const loc = useLocation()
  const path = useRef(loc.pathname)
  path.current = loc.pathname
  const version = useRef<string | null>(null)
  const lastReload = useRef(0)
  // reloaded whenever anything changes (each processing step too): a list that came back the same is not replaced
  const lastFolders = useRef<string | null>(null), lastTags = useRef<string | null>(null)
  const loadLists = useCallback(() => {
    apiIfChanged<Folder[]>('/api/folders', lastFolders).then((f) => f && setFolders(f)).catch(() => {})
    apiIfChanged<Tag[]>('/api/tags', lastTags).then((t) => t && setTags(t)).catch(() => {})
  }, [])
  // stats carry a fingerprint of all listed data: when it changes (new upload, a reject, processing finished,
  // another user's edit…) every open page is told to reload via the 'soroka:reload' event
  const poll = useCallback(async () => {
    try {
      const s = await api('/api/stats')
      setReviewCount(s.review)
      if (path.current === '/rejected' && s.rejected_new > 0) { await api('/api/rejected/seen', { method: 'POST' }); s.rejected_new = 0 }
      setRejectedNew(s.rejected_new)
      if (s.tag_max_length) setTagMaxLen(s.tag_max_length)
      setDocTotal(Object.entries(s.documents || {}).filter(([k]) => k !== 'rejected').reduce((a, [, v]) => a + Number(v), 0))
      setUnfiledTotal(Number(s.unfiled) || 0)
      if (version.current !== null && version.current !== s.version) {
        // while pages are being processed the fingerprint changes on nearly every poll: every open page reloaded
        // its lists every 5 s. Then at most every BUSY_RELOAD_MS (the change is kept and picked up next time).
        const busy = Object.values(s.queues || {}).some((n) => Number(n) > 0)
        if (busy && Date.now() - lastReload.current < BUSY_RELOAD_MS) return
        lastReload.current = Date.now()
        loadLists(); window.dispatchEvent(new Event('soroka:reload'))
      }
      version.current = s.version
      dataVersion = s.version
    } catch { /* offline / logged out */ }
  }, [loadLists])
  const reload = useCallback(() => { loadLists(); poll() }, [loadLists, poll])
  useEffect(() => {
    reload()
    const i = setInterval(() => { if (!document.hidden) poll() }, 5000)
    const vis = () => { if (!document.hidden) poll() }
    document.addEventListener('visibilitychange', vis)
    return () => { clearInterval(i); document.removeEventListener('visibilitychange', vis) }
  }, [reload, poll])
  useEffect(() => { if (loc.pathname === '/rejected') poll() }, [loc.pathname])
  // a new message restarts the timer (the previous message's timer used to hide it early)
  const toastTimer = useRef<number>()
  const toast = useCallback((m: string, action?: ToastAction) => {
    setMsg({ text: m || 'failed', action }) // an error without a message of its own (a script error) still says something went wrong
    window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setMsg(null), action ? 8000 : 3500)
  }, [])
  const tagById = useMemo(() => new Map(tags.map((t) => [t.id, t])), [tags])
  // the same object while nothing in it changed: a navigation or a toast no longer redraws every component using the store
  const value = useMemo(() => ({ user, folders, tags, tagById, reviewCount, rejectedNew, tagMaxLen, docTotal, unfiledTotal, reload, toast }),
    [user, folders, tags, tagById, reviewCount, rejectedNew, tagMaxLen, docTotal, unfiledTotal, reload, toast])
  return (
    <StoreCtx.Provider value={value}>
      {children}
      {msg && <div className="toast" role="status">{errText(t, msg.text)}
        {msg.action && <button className="toast-act" onClick={() => { setMsg(null); msg.action!.run() }}>{msg.action.label}</button>}</div>}
    </StoreCtx.Provider>
  )
}

export function folderPath(folders: Folder[], id: number | null | undefined): string {
  const byId = new Map(folders.map((f) => [f.id, f]))
  const parts: string[] = []
  let f = id != null ? byId.get(id) : undefined
  let guard = 0
  while (f && guard++ < 50) { parts.unshift(f.name); f = f.parent_id != null ? byId.get(f.parent_id) : undefined }
  return parts.join(' / ')
}

/** Every folder's path ("A / B / C") by id, built in one pass (for lists that show a path on every row). */
export function folderPaths(folders: Folder[]): Map<number, string> {
  const byId = new Map(folders.map((f) => [f.id, f]))
  const out = new Map<number, string>()
  const path = (f: Folder, depth: number): string => {
    const known = out.get(f.id)
    if (known != null) return known
    const parent = f.parent_id != null && depth < 50 ? byId.get(f.parent_id) : undefined
    const p = parent ? `${path(parent, depth + 1)} / ${f.name}` : f.name
    out.set(f.id, p)
    return p
  }
  folders.forEach((f) => path(f, 0))
  return out
}

/** Folders in tree order (depth-first, sorted by name) with their depth. */
export function folderTree(folders: Folder[]): (Folder & { depth: number })[] {
  const kids = new Map<number | null, Folder[]>()
  folders.forEach((f) => kids.set(f.parent_id, [...(kids.get(f.parent_id) || []), f]))
  const out: (Folder & { depth: number })[] = []
  const walk = (p: number | null, depth: number) => {
    if (depth > 50) return
    for (const f of (kids.get(p) || []).sort((a, b) => a.name.localeCompare(b.name))) { out.push({ ...f, depth }); walk(f.id, depth + 1) }
  }
  walk(null, 0)
  return out
}
