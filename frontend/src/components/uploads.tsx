// Upload manager: uploads run in the background (the dialog only queues them) and show as cards in the
// document list until the server has created the document. Files go in chunks to a resumable upload session
// (/api/uploads), so an upload can be paused and resumed from where it stopped, or cancelled.
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError, Folder } from '../api'
import { useStore } from '../store'
import { useT } from '../i18n'

const CHUNK = 2 * 1024 * 1024  // small: a pause loses at most the chunk in flight
const PARALLEL = 2

export type UpState = 'queued' | 'uploading' | 'paused' | 'saving' | 'error'
export type UpTask = {
  id: string
  name: string
  files: File[]
  size: number
  sent: number
  state: UpState
  error?: string // a code shown through errText (err_<code>), never raw browser text
  retries?: number // automatic retries after a lost connection
  path: string[] // sub-folders below the target folder (folder uploads)
  folder: number | null
  tagIds: number[]
  combine: boolean
  low: boolean
  sessions: (string | null)[] // server upload session per file
  done: number[] // bytes confirmed by the server per file
  gen: number // run generation: a resume starts a new run, an older run still winding down must not touch the task
  /** set once saved: the documents it became. The card stays (as "saving") until the list shows them, so the
   *  upload card turns into the document card without an empty moment in between */
  docIds?: number[]
}
export type NewUpload = Pick<UpTask, 'files' | 'path' | 'folder' | 'tagIds' | 'combine' | 'low'>

type Ctx = {
  tasks: UpTask[]
  add: (u: NewUpload[]) => void
  pause: (ids: string[]) => void
  resume: (ids: string[]) => void
  cancel: (ids: string[]) => Promise<void>
  handedOver: (ids: string[]) => void
}
const UploadsCtx = createContext<Ctx>(null as any)
export const useUploads = () => useContext(UploadsCtx)

export const isActive = (s: UpState) => s === 'queued' || s === 'uploading' || s === 'saving'

class Stopped extends Error {}

// a lost connection (network down, server restarting) is retried by itself after these pauses, then left to Resume.
// About two minutes in all: an update restarts the server for longer than the half minute this used to wait
const RETRY_S = [2, 5, 10, 20, 30, 60]
// answers that mean "not now" rather than "no": the web server finds the API down (502) or too slow (504) while it
// restarts, or the server asks to wait (503, 429). Only a lost connection (status 0) was retried, so every upload
// running during an update stopped with an error, and each one had to be resumed by hand
const RETRY_STATUS = [0, 429, 502, 503, 504]

/** What went wrong, as a code with its own message (i18n err_<code>): the browser's own errors ("TypeError: Failed
 *  to fetch") mean nothing to people. */
function errorCode(e: any): string {
  if (e instanceof ApiError) return RETRY_STATUS.includes(e.status) ? 'network_error' : e.detail || 'upload_failed'
  if (e instanceof TypeError) return 'network_error'  // fetch() could not reach the server
  if (e?.name === 'NotReadableError' || e?.name === 'NotFoundError') return 'file_unreadable'
  return 'upload_failed'
}

function putChunk(url: string, blob: Blob, onProgress: (n: number) => void, setXhr: (x: XMLHttpRequest | null) => void): Promise<number> {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest()
    x.open('PUT', url)
    x.withCredentials = true
    x.setRequestHeader('x-requested-with', 'soroka')
    x.setRequestHeader('content-type', 'application/octet-stream')
    x.upload.onprogress = (e) => onProgress(e.loaded)
    x.onabort = () => reject(new Stopped())
    x.onerror = () => reject(new ApiError(0, 'network_error'))
    x.onload = () => {
      let j: any = null
      try { j = JSON.parse(x.responseText) } catch { /* */ }
      if (x.status === 200) return resolve(j.received)
      // the server has a different amount than we thought (retry after a dropped connection): continue from there
      if (x.status === 409 && j?.detail?.code === 'offset_mismatch') return resolve(j.detail.received)
      reject(new ApiError(x.status, typeof j?.detail === 'string' ? j.detail : x.statusText))
    }
    setXhr(x)
    x.send(blob)
  })
}

// one folder lookup / creation at a time: two uploads from the same new sub-folder (they run in parallel) both found
// it missing and both created it, and the second failed with folder_exists
let folderLock: Promise<unknown> = Promise.resolve()

function ensureFolder(root: number | null, path: string[]): Promise<number | null> {
  if (!path.length) return Promise.resolve(root)
  const run = folderLock.then(() => createPath(root, path))
  folderLock = run.catch(() => {})
  return run
}

async function createPath(root: number | null, path: string[]): Promise<number | null> {
  let known = await api<Folder[]>('/api/folders')
  let cur = root
  for (const name of path) {
    const hit = known.find((f) => f.parent_id === cur && f.name === name)
    if (hit) { cur = hit.id; continue }
    try {
      const r = await api('/api/folders', { body: { name, parent_id: cur } })
      known.push({ id: r.id, parent_id: cur, name } as Folder)
      cur = r.id
    } catch (e) {
      // created meanwhile elsewhere (another tab, another user): use that one
      if (!(e instanceof ApiError && e.status === 409)) throw e
      known = await api<Folder[]>('/api/folders')
      const made = known.find((f) => f.parent_id === cur && f.name === name)
      if (!made) throw e
      cur = made.id
    }
  }
  return cur
}

export function UploadsProvider({ children }: { children: React.ReactNode }) {
  const { reload, toast } = useStore()
  const { t } = useT()
  const tasks = useRef<UpTask[]>([])
  const xhrs = useRef(new Map<string, XMLHttpRequest | null>())
  const [tick, setTick] = useState(0)
  const frame = useRef(0)
  // progress events are frequent: re-render at most once per animation frame
  const render = useCallback(() => {
    if (frame.current) return
    frame.current = requestAnimationFrame(() => { frame.current = 0; setTick((n) => n + 1) })
  }, [])
  const find = (id: string) => tasks.current.find((x) => x.id === id)
  const remove = (id: string) => { tasks.current = tasks.current.filter((x) => x.id !== id); xhrs.current.delete(id); render() }

  const run = useCallback(async (task: UpTask) => {
    const gen = ++task.gen
    task.state = 'uploading'; task.error = undefined; render()
    xhrs.current.set(task.id, null)
    // a pause (state) or a pause + resume (new generation) ends this run; checked after every await
    const stopped = () => task.state !== 'uploading' || task.gen !== gen
    const check = () => { if (stopped()) throw new Stopped() }
    try {
      for (let i = 0; i < task.files.length; i++) {
        const f = task.files[i]
        // the file must still be readable: moved or deleted since it was picked, or only a placeholder of an
        // online file (Google Drive streaming, OneDrive "online-only") fails here with a clear message, not
        // half-way through as a network error
        if (task.done[i] === undefined || task.done[i] < f.size) {
          if (f.size === 0) throw new ApiError(-1, 'file_empty')
          try { await f.slice(0, 1).arrayBuffer() } catch { throw new ApiError(-1, 'file_unreadable') }
          check()
        }
        if (!task.sessions[i]) {
          const s = await api('/api/uploads', { body: { filename: f.name, size: f.size } })
          if (task.gen !== gen) { api(`/api/uploads/${s.id}`, { method: 'DELETE' }).catch(() => {}); throw new Stopped() }  // a newer run makes its own
          task.sessions[i] = s.id
          task.done[i] = 0
          // cancelled while the session was being created: cancel() did not know this id yet
          if (!tasks.current.includes(task)) { api(`/api/uploads/${s.id}`, { method: 'DELETE' }).catch(() => {}); throw new Stopped() }
        } else {
          let s
          try {
            s = await api(`/api/uploads/${task.sessions[i]}`)  // resume: how much did the server keep?
          } catch (e) {
            // the server no longer has the session (abandoned for 48 h, or dropped by a save that failed): this file
            // starts again in a new one (resuming kept asking for the lost session and failed every time)
            if (!(e instanceof ApiError && e.status === 404)) throw e
            check()
            task.sessions[i] = null
            task.done[i] = 0
            i--
            continue
          }
          check()
          task.done[i] = s.received
          task.sent = task.done.reduce((a, b) => a + b, 0); render()
        }
        while (task.done[i] < f.size) {
          check()
          const base = task.done.reduce((a, b) => a + b, 0)
          const start = task.done[i]
          const received = await putChunk(`/api/uploads/${task.sessions[i]}?offset=${start}`, f.slice(start, start + CHUNK),
            (n) => { if (task.gen === gen) { task.sent = base + n; render() } },
            (x) => { if (task.gen === gen) xhrs.current.set(task.id, x) })
          check()
          task.done[i] = received
          task.sent = task.done.reduce((a, b) => a + b, 0); render()
        }
      }
      check()
      task.state = 'saving'; task.retries = 0; render()
      const folder = await ensureFolder(task.folder, task.path)
      const fd = new FormData()
      fd.append('meta', JSON.stringify({ platform: 'upload', folder_id: folder, tag_ids: task.tagIds, combine: task.combine,
        priority: task.low ? 'low' : 'high' }))
      fd.append('upload_ids', JSON.stringify(task.sessions))
      const r = await api('/api/ingest', { form: fd })
      // already stored: nothing new is made, the existing document stays in its own folder; say so (it looked lost)
      if (r.duplicates?.length) toast(t('dup_already_stored').replace('{name}', r.duplicates.length === 1 ? r.duplicates[0].filename : task.name)
        .replace('{ids}', r.duplicates.map((x: any) => x.document_id ? `#${x.document_id}` : '').filter(Boolean).join(', ') || '—'))
      if (r.document_ids?.length) {
        // hand over to the document card: the list hides this card once it shows the documents (see Documents);
        // removed here a little later in any case (a list that does not show them: other folder, filters)
        task.docIds = r.document_ids
        render()
        window.setTimeout(() => remove(task.id), 15000)
      } else remove(task.id)
      reload(); window.dispatchEvent(new Event('soroka:reload'))
    } catch (e: any) {
      if (e instanceof Stopped) return  // paused or cancelled: state already set by pause()/cancel()
      if (task.gen === gen && (task.state === 'uploading' || task.state === 'saving')) {
        const code = errorCode(e)
        task.state = 'error'; task.error = code
        const n = task.retries || 0
        if (code === 'network_error' && n < RETRY_S.length) {
          // what the server already has is kept: the retry continues from there (see the resume above)
          task.retries = n + 1; task.error = 'network_retrying'
          window.setTimeout(() => {
            if (task.state === 'error' && task.gen === gen && tasks.current.includes(task)) { task.state = 'queued'; pump() }
          }, RETRY_S[n] * 1000)
        }
        render()
      }
    } finally {
      if (task.gen === gen) xhrs.current.set(task.id, null)
      pump()
    }
  }, [render, reload, toast, t])

  const pump = useCallback(() => {
    // a saved task waiting for its document card to appear (docIds) no longer takes a slot
    let active = tasks.current.filter((x) => !x.docIds && (x.state === 'uploading' || x.state === 'saving')).length
    for (const task of tasks.current) {
      if (active >= PARALLEL) break
      if (task.state === 'queued') { active++; run(task) }
    }
  }, [run])

  const add = useCallback((list: NewUpload[]) => {
    for (const u of list) {
      tasks.current.push({
        ...u, id: Math.random().toString(36).slice(2), state: 'queued', sent: 0,
        name: u.files.length === 1 ? u.files[0].name : `${u.files[0].name} +${u.files.length - 1}`,
        size: u.files.reduce((a, f) => a + f.size, 0), sessions: u.files.map(() => null), done: u.files.map(() => 0), gen: 0,
      })
    }
    render(); pump()
  }, [render, pump])

  const pause = useCallback((ids: string[]) => {
    for (const id of ids) {
      const task = find(id)
      if (!task || !(task.state === 'queued' || task.state === 'uploading')) continue  // 'saving' cannot be paused
      task.state = 'paused'
      xhrs.current.get(id)?.abort()
      task.sent = task.done.reduce((a, b) => a + b, 0)  // show what the server has, not the aborted chunk
    }
    render(); pump()
  }, [render, pump])

  const resume = useCallback((ids: string[]) => {
    for (const id of ids) { const task = find(id); if (task && (task.state === 'paused' || task.state === 'error')) task.state = 'queued' }
    render(); pump()
  }, [render, pump])

  const cancel = useCallback(async (ids: string[]) => {
    const gone = ids.map(find).filter((x): x is UpTask => !!x && x.state !== 'saving')
    for (const task of gone) { task.state = 'paused'; xhrs.current.get(task.id)?.abort(); remove(task.id) }
    pump()
    // discard what the server already received (best effort; the scheduler removes leftovers after 48 h)
    await Promise.all(gone.flatMap((task) => task.sessions.filter(Boolean).map((s) =>
      api(`/api/uploads/${s}`, { method: 'DELETE' }).catch(() => {}))))
  }, [pump])

  /** Saved uploads whose documents the list now shows: done with. (Kept any longer, a card would come back if
   *  the document then leaves the list, e.g. moved to the trash while it is still being processed.) */
  const handedOver = useCallback((ids: string[]) => {
    const done = ids.filter((id) => find(id)?.docIds)
    if (!done.length) return
    tasks.current = tasks.current.filter((x) => !done.includes(x.id))
    done.forEach((id) => xhrs.current.delete(id))
    render()
  }, [render])

  // closing or reloading the tab loses the files (the browser does not keep them): warn while uploads are open
  useEffect(() => {
    const h = (e: BeforeUnloadEvent) => { if (tasks.current.some((x) => !x.docIds)) { e.preventDefault(); e.returnValue = '' } }
    window.addEventListener('beforeunload', h)
    return () => window.removeEventListener('beforeunload', h)
  }, [])

  // task objects are mutated in place; the list gets a copy of each, the same copy while nothing shown on its card
  // changed: the cards are memoized, so a progress tick redraws only the uploads that moved (it redrew all of them,
  // about half of the main thread with 400 files queued)
  const snaps = useRef(new Map<string, { key: string; snap: UpTask }>())
  const value = useMemo<Ctx>(() => {
    const next = new Map<string, { key: string; snap: UpTask }>()
    const list = tasks.current.map((task) => {
      const key = [task.state, task.sent, task.size, task.error, task.retries, task.docIds?.join(',')].join('|')
      const old = snaps.current.get(task.id)
      const keep = old && old.key === key ? old : { key, snap: { ...task } }
      next.set(task.id, keep)
      return keep.snap
    })
    snaps.current = next
    return { tasks: list, add, pause, resume, cancel, handedOver }
  }, [tick, add, pause, resume, cancel, handedOver])
  return <UploadsCtx.Provider value={value}>{children}</UploadsCtx.Provider>
}

export const fmtMB = (b: number) => (b / 1048576).toFixed(b < 10 * 1048576 ? 1 : 0)
