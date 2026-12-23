import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { api, DocSummary, downloadUrl, Folder, writeCount } from '../api'
import { errText, plural, useT } from '../i18n'
import { currentDataVersion, folderPath, folderPaths, useStore } from '../store'
import { DND, DND_DOCS, DND_LOCKED } from '../components/Sidebar'
import { setMultiDragImage } from '../components/dragGhost'
import UploadModal, { checkItems, dragVerdict, Item, itemsFromDrop, skippedMessage, toUploads } from '../components/Upload'
import { fmtMB, UpTask, useUploads } from '../components/uploads'
import { DateRangeFilter, FileName, FolderMenu, fmtDate, PageThumb, Snippet, TagAdder, TagChips, TierBadge } from '../components/Pickers'
import { Combo, Menu, pressable, Select, useDialog } from '../components/ui'
import { ArchiveRestore, ArrowDownWideNarrow, ArrowUpNarrowWide, Ban, Files, Download, FileText, Folder as FolderIcon, LayoutGrid, LifeBuoy, List, MoreHorizontal, Pause, Play, RefreshCw, SlidersHorizontal, TagIcon, Tags, Trash2, Upload as UploadIcon, X } from 'lucide-react'

const PAGE = 60
// search results come in smaller pages: each one is ranked and given its hit lines (more load while scrolling)
const SEARCH_PAGE = 20
const pageSize = (q: string) => (isSearch(q) ? SEARCH_PAGE : PAGE)
const SEARCH_RELOAD_MS = 120000
const AUTO_MAX = 200 // documents loaded by scrolling alone; beyond that the Load more button
// the most one list request may ask for (backend api/documents.py list_documents: limit <= 1000). Reloading more than
// that in one request was refused (422): the list stopped updating and Back from a document showed an empty list
const MAX_LIST = 1000

// per history entry (location.key): how many documents the list had loaded and how far it was scrolled when it
// was left, so going back to it returns to the same place
const listPlaces = new Map<string, { n: number; top: number }>()
/** The last answer for each of the lists seen lately (by query: folder, filters, search), first page(s) only: going
 *  back to one shows it at once. It is fetched again only when something may have changed since it was fetched: the
 *  server's data fingerprint (store) moved on, or this tab sent a change (api writeCount). */
const listCache = new Map<string, { text: string; n: number; seq: number; version: string | null; writes: number }>()
const LIST_CACHE_SIZE = 20

// sort: a field from the dropdown plus a direction (the arrow button); choosing a field starts in its natural direction
const SORT_FIELDS = ['received', 'date', 'title', 'size', 'pages'] as const
type SortField = typeof SORT_FIELDS[number]
const SORT_DEFAULT_DIR: Record<SortField, 'asc' | 'desc'> = { received: 'desc', date: 'desc', title: 'asc', size: 'desc', pages: 'desc' }
/** What a document card / row can do; one unchanging object for all of them (see `acts` in the page). */
type CardActs = {
  click: (d: DocSummary) => void; toggle: (id: number) => void; dragStart: (e: React.DragEvent, d: DocSummary) => void
  rescue: (id: number) => void; restore: (id: number) => void
}

/** Documents are dragged into a folder, out of folders or to the trash. From Trash or Rejected only into a folder (or
 *  out of folders): that restores / rescues them there; the Trash tab does not take them. */
function docDrag(_view: string, d: DocSummary, acts: CardActs) {
  return { draggable: true, onDragStart: (e: React.DragEvent) => acts.dragStart(e, d) }
}

/** A card's tag line, over the bottom of its picture (nothing when there are no tags). */
function CardTags({ ids }: { ids: number[] }) {
  return ids.length > 0 ? <div className="card-tags"><TagChips ids={ids} singleLine /></div> : null
}

const BADGE_STATES = ['queued', 'processing', 'stopped', 'excluded', 'error', 'infected', 'rejected']
/** Whether a card shows its badge: "check" / "review" and the processing states; OK (and no tier yet) shows nothing. */
const cardBadge = (d: DocSummary) => d.needs_review || BADGE_STATES.includes(d.status) || (!!d.tier && d.tier !== 'high')

/** A document in the grid (and in search results). Memoized: redrawn only when its document or selection changes. */
const DocCard = memo(function DocCard({ d, selected, view, acts }: { d: DocSummary; selected: boolean; view: string; acts: CardActs }) {
  const { t, lang } = useT()
  return (
    <div data-doc-id={d.id} className={'doc-card' + (selected ? ' sel' : '')} onClick={() => acts.click(d)} {...pressable(() => acts.click(d))} {...docDrag(view, d, acts)}>
      <input type="checkbox" className="chk" checked={selected} onClick={(e) => e.stopPropagation()} onChange={() => acts.toggle(d.id)} />
      {/* OK says nothing: only "check" / "review" and the processing states are shown */}
      {cardBadge(d) && <span className="tierdot"><TierBadge tier={d.needs_review ? 'low' : d.tier} status={d.status} /></span>}
      <div className="thumb">
        <PageThumb pageId={d.first_page_id} v={d.thumb_v} status={d.status} original={d.status === 'rejected'} />
        {view === 'active' && <CardTags ids={d.tags} />}
      </div>
      <div className="body">
        <div className="card-title">
          <FileName name={d.title} className="t" />
          {d.page_count > 0 && <span className="pages-count" title={plural(t, lang, d.page_count, 'pl_pages')}><Files size={13} />{d.page_count}</span>}
        </div>
        {view === 'rejected' && <button title={t('rescue')} onClick={(e) => { e.stopPropagation(); acts.rescue(d.id) }}>{t('rescue_short')}</button>}
        {view === 'trash' && <button onClick={(e) => { e.stopPropagation(); acts.restore(d.id) }}>{t('restore')}</button>}
      </div>
    </div>
  )
})

/** What a subfolder card / row can do (one unchanging object, like CardActs). */
type FolderActs = {
  click: (id: number) => void; toggle: (id: number) => void
  dragStart: (e: React.DragEvent, id: number) => void; drop: (e: React.DragEvent, id: number) => void
  /** the drop highlight: kept by the page rather than set on the element by hand (a class set by hand stayed on
   *  when the drag left without a dragleave: dropped elsewhere, Esc, the list redrawn under the pointer) */
  over: (id: number | null) => void
}

/** Behaviour shared by a subfolder card and row: click (open or, while selecting, select), drag (itself, or the whole
 *  selection when it is selected) and drop (documents and folders dropped on it go into it). */
function folderProps(id: number, acts: FolderActs) {
  const accept = (e: React.DragEvent) => {
    e.preventDefault()
    if (!Array.from(e.dataTransfer.types).includes(DND)) { e.dataTransfer.dropEffect = 'none'; return }
    e.stopPropagation() // not the list's own file-drop handling
    e.dataTransfer.dropEffect = 'move'
    acts.over(id)
  }
  return {
    'data-folder-id': id,
    onClick: () => acts.click(id),
    draggable: true,
    onDragStart: (e: React.DragEvent) => acts.dragStart(e, id),
    onDragEnter: accept,
    onDragOver: accept,
    onDragLeave: (e: React.DragEvent) => {
      if (!(e.currentTarget as HTMLElement).contains(e.relatedTarget as Node)) acts.over(null)
    },
    onDrop: (e: React.DragEvent) => { acts.over(null); acts.drop(e, id) },
  }
}

/** kids: how many folders are directly in it (f.count: how many documents are directly in it) */
type FolderItemProps = { f: Folder; kids: number; selected: boolean; over: boolean; acts: FolderActs }

/** What a subfolder holds directly (not counting its subfolders' contents): folders, then documents; none shown when 0. */
function FolderCounts({ f, kids }: { f: Folder; kids: number }) {
  const { t, lang } = useT()
  return <>
    {kids > 0 && <span className="pages-count" title={plural(t, lang, kids, 'pl_folders')}><FolderIcon size={13} />{kids}</span>}
    {f.count > 0 && <span className="pages-count" title={plural(t, lang, f.count, 'pl_docs')}><FileText size={13} />{f.count}</span>}
  </>
}

/** A subfolder of the folder shown, in the grid before its documents (as in a file explorer). */
const FolderCard = memo(function FolderCard({ f, kids, selected, over, acts }: FolderItemProps) {
  return (
    <div className={'doc-card folder-card' + (selected ? ' sel' : '') + (over ? ' drop' : '')} title={f.name} {...folderProps(f.id, acts)}>
      <input type="checkbox" className="chk" checked={selected} onClick={(e) => e.stopPropagation()} onChange={() => acts.toggle(f.id)} />
      {/* a folder whose front flap leans forward slightly while hovered or while something is dragged over it (CSS) */}
      <div className="thumb">
        {/* the outline of the sidebar's folder icon; the flap lies on its front, its top edge showing only as it opens */}
        <svg className="folder-svg" width="72" height="72" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.2} strokeLinecap="round" strokeLinejoin="round">
          <path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />
          {/* sides and bottom always drawn (over the outline, which the flap's fill would half cover); the top edge fades in */}
          <g className="flap">
            <path d="M2 10v8a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-8" />
            <path className="flap-top" d="M2 10h20" />
          </g>
        </svg>
        <CardTags ids={f.tags} />
      </div>
      <div className="body">
        <div className="card-title"><span className="t">{f.name}</span><FolderCounts f={f} kids={kids} /></div>
      </div>
    </div>
  )
})

const FolderRow = memo(function FolderRow({ f, kids, selected, over, acts }: FolderItemProps) {
  return (
    <tr className={'folder-row' + (selected ? ' sel' : '') + (over ? ' drop' : '')} style={{ cursor: 'pointer' }} {...folderProps(f.id, acts)}>
      <td onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={selected} onChange={() => acts.toggle(f.id)} /></td>
      <td className="title-cell"><div className="card-title"><FolderIcon size={16} /><b title={f.name}>{f.name}</b><FolderCounts f={f} kids={kids} /></div></td>
      <td /><td><TagChips ids={f.tags} /></td><td colSpan={3} />
    </tr>
  )
})

/** A document in the list layout. Memoized like DocCard. */
const DocRow = memo(function DocRow({ d, selected, view, folder, acts }: { d: DocSummary; selected: boolean; view: string; folder: string; acts: CardActs }) {
  const { t } = useT()
  return (
    <tr data-doc-id={d.id} className={selected ? 'sel' : ''} onClick={() => acts.click(d)} style={{ cursor: 'pointer' }} {...docDrag(view, d, acts)}>
      <td onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={selected} onChange={() => acts.toggle(d.id)} /></td>
      <td className="title-cell"><FileName name={d.title} /><Snippet text={d.snippet} /></td>
      <td className="small muted">{folder}</td>
      {view === 'active' && <td><TagChips ids={d.tags} /></td>}
      <td className="small">{t('source_' + d.source)}{d.chat ? ` · ${d.chat}` : ''}</td>
      <td className="small">{fmtDate(d.received_at, true)}</td>
      <td><TierBadge tier={d.needs_review ? 'low' : d.tier} status={d.status} />{view === 'rejected' && <button className="link" title={t('rescue')} onClick={(e) => { e.stopPropagation(); acts.rescue(d.id) }}>{t('rescue_short')}</button>}</td>
    </tr>
  )
})

/** The new list, with each document that did not change kept as the very same object (so its card is not redrawn). */
function keepUnchanged(cur: DocSummary[], next: DocSummary[]): DocSummary[] {
  const old = new Map(cur.map((d) => [d.id, d]))
  return next.map((d) => { const o = old.get(d.id); return o && JSON.stringify(o) === JSON.stringify(d) ? o : d })
}

function parseSort(s: string | null): [SortField, 'asc' | 'desc'] {
  if (s === 'title') return ['title', 'asc'] // older links
  const m = /^(\w+)_(asc|desc)$/.exec(s || '')
  return m && (SORT_FIELDS as readonly string[]).includes(m[1]) ? [m[1] as SortField, m[2] as 'asc' | 'desc'] : ['received', 'desc']
}

// filters in the Filters panel; dates count once per range
const FILTER_GROUPS = [['source'], ['file_type'], ['review', 'upload'], ['language'], ['received_from', 'received_to'], ['date_from', 'date_to'], ['sender'], ['chat']]

/** What an upload card / row can do: one unchanging object for all of them (like CardActs) */
type UpActs = { toggle: (id: string) => void; pause: (id: string) => void; resume: (id: string) => void; cancel: (id: string) => void }
type UpProps = { task: UpTask; selected: boolean; acts: UpActs }
// upload cards drawn at most; the rest of a large queue is one line ("+ 350 more uploads waiting")
const UP_SHOWN = 50

const upPct = (u: UpTask) => (u.size ? Math.floor((u.sent / u.size) * 100) : 100)
const canPause = (u: UpTask) => u.state === 'queued' || u.state === 'uploading'
const canResume = (u: UpTask) => u.state === 'paused' || u.state === 'error'

function UpButtons({ task, acts }: { task: UpTask; acts: UpActs }) {
  const { t } = useT()
  const stop = (f: (id: string) => void) => (e: React.MouseEvent) => { e.stopPropagation(); f(task.id) }
  return <>
    {canPause(task) && <button title={t('up_pause')} onClick={stop(acts.pause)}><Pause size={14} /></button>}
    {canResume(task) && <button title={t('up_resume')} onClick={stop(acts.resume)}><Play size={14} /></button>}
    {task.state !== 'saving' && <button className="danger" title={t('up_cancel')} onClick={stop(acts.cancel)}><X size={14} /></button>}
  </>
}

function upStatus(u: UpTask, t: (k: string) => string): string {
  if (u.state === 'error') {
    if (u.error === 'network_retrying') return errText(t, 'network_retrying')
    // a code without its own message (an internal one) is not shown as such: the general message instead
    const code = u.error || 'upload_failed'
    return `${t('up_error')}: ${t('err_' + code) === 'err_' + code ? t('err_upload_failed') : errText(t, code)}`
  }
  return t('up_' + u.state)
}

/** An upload in progress, shown as a card until the server has created the document. Memoized: redrawn only when
 *  its upload (a new copy when it changed, see uploads.tsx) or its selection changes. */
const UploadCard = memo(function UploadCard(p: UpProps) {
  const { t } = useT()
  const u = p.task, pct = upPct(u)
  const toggle = () => p.acts.toggle(u.id)
  return (
    <div data-upload-id={u.id} className={'doc-card upload-card' + (p.selected ? ' sel' : '') + ' up-' + u.state} onClick={toggle}>
      <input type="checkbox" className="chk" checked={p.selected} onClick={(e) => e.stopPropagation()} onChange={toggle} />
      {/* everything about the upload sits in the picture area, the body holds only the name: the card is exactly
          as tall as the document card that replaces it, so nothing around it moves at the hand-over */}
      <div className="thumb up-thumb">
        {u.state === 'paused' ? <Pause size={24} /> : <UploadIcon size={24} />}
        <div className="up-pct">{u.state === 'saving' ? t('up_saving') : `${pct}%`}</div>
        <div className="progress"><div style={{ width: `${pct}%` }} /></div>
        <div className="small muted">{fmtMB(u.sent)} / {fmtMB(u.size)} {t('unit_mb')}</div>
        <div className="row up-actions">
          <span className={'small ' + (u.state === 'error' ? 'danger-text' : 'muted')} title={upStatus(u, t)}>{upStatus(u, t)}</span>
          <UpButtons task={u} acts={p.acts} />
        </div>
      </div>
      <div className="body">
        <div className="card-title"><FileName name={u.name} className="t" /></div>
      </div>
    </div>
  )
})

const UploadRow = memo(function UploadRow(p: UpProps) {
  const { t } = useT()
  const u = p.task, pct = upPct(u)
  const toggle = () => p.acts.toggle(u.id)
  return (
    <tr data-upload-id={u.id} className={'upload-row up-' + u.state + (p.selected ? ' sel' : '')} onClick={toggle}>
      <td onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={p.selected} onChange={toggle} /></td>
      <td className="title-cell"><FileName name={u.name} /><div className="progress"><div style={{ width: `${pct}%` }} /></div></td>
      <td colSpan={3} className="small muted">{fmtMB(u.sent)} / {fmtMB(u.size)} {t('unit_mb')} · {pct}%</td>
      <td className="small">{upStatus(u, t)}</td>
      <td className="up-actions"><UpButtons task={u} acts={p.acts} /></td>
    </tr>
  )
})

/** Documents dragged out of the browser (onto the desktop, a folder, or an installed app such as WhatsApp Desktop)
 *  arrive as a file: one document as its PDF, several as a zip of their PDFs. Only those with a PDF (processed) are
 *  included. Chrome and Edge only ("DownloadURL": mime:file name:address; the browser fetches the file at the drop);
 *  other browsers ignore it. A web page in another tab, such as WhatsApp Web, is not given the file by any browser. */
function dragOutFile(docs: DocSummary[]): string | null {
  const withPdf = docs.filter((d) => d.has_pdf)
  if (!withPdf.length) return null
  const origin = window.location.origin
  if (withPdf.length === 1) {
    const d = withPdf[0]
    const name = (d.file_name.replace(/[:\\/\u0000-\u001f]+/g, ' ').trim() || `document-${d.id}`) + '.pdf'
    return `application/pdf:${name}:${origin}/api/documents/${d.id}/download?kind=pdf`
  }
  return `application/zip:Soroka (${withPdf.length}).zip:${origin}/api/documents/download-zip?kind=pdf&ids=${withPdf.map((d) => d.id).join(',')}`
}

export default function DocumentsPage({ view }: { view: 'active' | 'rejected' | 'trash' }) {
  const { t, lang } = useT()
  const { folders, user, reload, toast, tagById, unfiledTotal } = useStore()
  const dlg = useDialog()
  const [params, setParams] = useSearchParams()
  const nav = useNavigate()
  const loc = useLocation()
  const area = useRef<HTMLDivElement>(null)
  const [sel, setSel] = useState<Set<number>>(new Set())
  const [upSel, setUpSel] = useState<Set<string>>(new Set())
  const [fSel, setFSel] = useState<Set<number>>(new Set()) // selected subfolders
  const [dropOver, setDropOver] = useState<number | null>(null) // the subfolder something is dragged over
  const uploads = useUploads()
  const [upload, setUpload] = useState(false)
  const [showFilters, setShowFilters] = useState(false)
  const [layout, setLayout] = useState<'grid' | 'list'>(() => { try { return (localStorage.getItem('layout') as any) || 'grid' } catch { return 'grid' } })

  // the list's query, without paging
  const query = useCallback(() => listQuery(params, view), [params, view])

  const { items, setItems, total, setTotal, loading, fetchList, itemsRef, shown, shownQuery, gone } = useDocList(query, toast)
  const fileTypes = useFileTypes(showFilters, total)
  useListPlace(area, items, itemsRef, fetchList, loc.key, pageSize(query()))
  /** reload everything loaded so far, in one request (up to MAX_LIST; documents loaded past that are kept as they are) */
  const load = useCallback(() => fetchList(0, Math.min(MAX_LIST, Math.max(pageSize(query()), itemsRef.current.length))), [fetchList, query])
  const loadMore = () => fetchList(itemsRef.current.length, pageSize(query()))
  const { moreRef, showMoreBtn } = useAutoLoad(items, total, loading, loadMore, fetchList, itemsRef)
  // arriving from a document ("Show in folders"): scroll to it and flash it once; load further pages until it is found
  const hl: number | undefined = (loc.state as any)?.highlight
  const hlDone = useRef('')
  useEffect(() => {
    if (!hl || hlDone.current === loc.key || loading) return
    if (!items.some((d) => d.id === hl)) {
      if (items.length && items.length < total && items.length < MAX_LIST) loadMore()
      else if (items.length >= total && total > 0) hlDone.current = loc.key
      return
    }
    hlDone.current = loc.key
    const el = area.current?.querySelector<HTMLElement>(`[data-doc-id="${hl}"]`)
    if (!el) return
    el.scrollIntoView({ block: 'center' })
    el.classList.add('flash')
    setTimeout(() => el.classList.remove('flash'), 1600)
  }, [hl, loc.key, items, total, loading, layout])
  useEffect(() => { setSel(new Set()); setUpSel(new Set()); setFSel(new Set()) }, [params, view])
  // a selected document that left the list (dropped on Trash or into another folder, deleted in another tab) is no
  // longer selected: the selection bar and its actions must not act on documents that are not shown
  useEffect(() => {
    const have = new Set(items.map((d) => d.id))
    setSel((cur) => { const next = new Set([...cur].filter((id) => have.has(id))); return next.size === cur.size ? cur : next })
  }, [items])
  // something changed (an upload, a processing step, another user's edit): the store's status check notices within 5 s
  // and tells every open page; that also covers documents being processed, so the list has no poll of its own.
  // Search results are found, ranked and given their hit lines again each time: while documents are processed that
  // came every 20 s for every open search. They are refreshed at most every SEARCH_RELOAD_MS (a change in between is
  // picked up at the end of it); the user's own actions reload them at once (load() directly).
  useEffect(() => {
    let last = Date.now() // the list was loaded just now (a new query or a new list)
    let timer: number | undefined
    const run = () => { timer = undefined; last = Date.now(); load() }
    const h = () => {
      if (!isSearch(query())) return load()
      const wait = last + SEARCH_RELOAD_MS - Date.now()
      if (wait <= 0) run()
      else if (timer === undefined) timer = window.setTimeout(run, wait)
    }
    window.addEventListener('soroka:reload', h)
    return () => { window.removeEventListener('soroka:reload', h); window.clearTimeout(timer) }
  }, [load, query])

  const setParam = (k: string, v: string) => { const p = new URLSearchParams(params); v ? p.set(k, v) : p.delete(k); setParams(p) }
  const nSel = sel.size + upSel.size + fSel.size
  // while something is selected a click on a document or folder adds it to / removes it from the selection instead of opening it
  const selecting = nSel > 0
  const { band, startBand } = useRubberBand(area, sel, upSel, fSel, setSel, setUpSel, setFSel)
  const folderToggle = (id: number) => setFSel((cur) => { const s = new Set(cur); s.has(id) ? s.delete(id) : s.add(id); return s })
  const toggle = (id: number) => setSel((cur) => { const s = new Set(cur); s.has(id) ? s.delete(id) : s.add(id); return s })
  const upToggle = (id: string) => setUpSel((cur) => { const s = new Set(cur); s.has(id) ? s.delete(id) : s.add(id); return s })
  // uploads in progress: only in the main list, only those going to the folder shown; optional state filter
  const upFilter = params.get('upload') || ''
  // a saved upload's card gives way to its document card the moment the list shows that document (no gap)
  const listed = new Set(items.map((d) => d.id))
  const shownUp = (u: UpTask) => !!u.docIds && u.docIds.some((id) => listed.has(id))
  // and from then on that upload is finished with (it must not come back if the document leaves the list)
  const handedIds = uploads.tasks.filter(shownUp).map((u) => u.id).join(',')
  useEffect(() => { if (handedIds) uploads.handedOver(handedIds.split(',')) }, [handedIds])
  // uploads are not documents yet: a document filter (status, source, type, dates, tags ...) leaves them out
  const docFilter = FILTER_GROUPS.flat().some((k) => k !== 'upload' && params.get(k)) || !!params.get('tags') || !!params.get('tags_not')
  const upVisible = view !== 'active' || docFilter ? [] : uploads.tasks.filter((u) => !shownUp(u) &&
    (params.get('folder') === 'none' ? u.folder == null : params.get('folder') ? u.folder === Number(params.get('folder')) : true) &&
    (upFilter === 'uploading' ? ['queued', 'uploading', 'saving'].includes(u.state)
      : upFilter === 'paused' ? u.state === 'paused' : upFilter === 'failed' ? u.state === 'error' : true))
  // the documents on screen answer another search than the one in the address (the first render after a new search,
  // before fetchList has cleared them): not shown, or the old list flashed up as results of the new search
  const stale = (() => { const q = query(); return q !== shownQuery.current && (isSearch(q) || isSearch(shownQuery.current)) })()
  const docsShown = upFilter || stale ? [] : items  // the upload filters show uploads only
  // another folder or filter, its answer not here yet: the documents of the one before are dimmed and cannot be
  // clicked or dragged (they showed under the new folder's name as if they were in it)
  const dimmed = !stale && query() !== shownQuery.current && shownQuery.current !== null
  // how many documents a folder (or "Not in folders") holds is known from the folder list: said at once while its
  // documents load. Not with a filter or the upload filter, which list fewer
  const folderParam = params.get('folder')
  const knownCount = view !== 'active' || docFilter || upFilter || params.get('status') || !folderParam || folderParam === 'root' ? null
    : folderParam === 'none' ? unfiledTotal : folders.find((f) => f.id === Number(folderParam))?.count ?? null
  // everything the list shows (documents loaded so far and the uploads in it): the "Select all" link and Ctrl+A
  const selectAll = () => { setSel(new Set(docsShown.map((d) => d.id))); setUpSel(new Set(upVisible.map((u) => u.id))); setFSel(new Set(subfolders.map((f) => f.id))) }
  const selectAllNow = useRef(selectAll)
  selectAllNow.current = selectAll
  const selCount = useRef(0)
  selCount.current = sel.size + upSel.size + fSel.size
  // Ctrl+A selects everything shown; Esc clears the selection. Registered when the list opens, so before the
  // filter panel's Esc: with something selected, Esc only clears the selection (marked handled, so neither the
  // panel nor the page-wide search Esc acts on the same press); the next Esc closes the filters / ends the search
  useEffect(() => {
    const h = (e: KeyboardEvent) => {
      if (e.defaultPrevented || document.querySelector('.modal-bg')) return
      const el = document.activeElement as HTMLElement | null
      // a field keeps its own keys; a ticked checkbox (how a selection usually starts) is not a field
      if (el?.matches(TEXT_FIELD)) return
      if (e.key === 'Escape' && selCount.current > 0) {
        e.preventDefault()
        setSel(new Set()); setUpSel(new Set()); setFSel(new Set())
        return
      }
      // e.code: the A key in any keyboard layout (Ф on the Russian one)
      if (!(e.ctrlKey || e.metaKey) || e.code !== 'KeyA' || e.altKey || e.shiftKey) return
      e.preventDefault() // not the browser's select-all of the page text
      selectAllNow.current()
    }
    document.addEventListener('keydown', h)
    return () => document.removeEventListener('keydown', h)
  }, [])
  const cancelUploads = async (ids: string[]) => {
    const n = ids.length
    if (!n || !(await dlg.confirm({ title: n === 1 ? t('up_cancel_q') : `${t('up_cancel_many_q')} (${n})`,
      message: t('up_cancel_msg'), ok: t('up_cancel'), danger: true }))) return
    await uploads.cancel(ids)
    setUpSel((s) => { const x = new Set(s); ids.forEach((i) => x.delete(i)); return x })
  }
  const upActsNow = useRef<UpActs>(null as any)
  upActsNow.current = { toggle: upToggle, pause: (id) => uploads.pause([id]), resume: (id) => uploads.resume([id]), cancel: (id) => cancelUploads([id]) }
  const upActs = useMemo<UpActs>(() => ({
    toggle: (id) => upActsNow.current.toggle(id), pause: (id) => upActsNow.current.pause(id),
    resume: (id) => upActsNow.current.resume(id), cancel: (id) => upActsNow.current.cancel(id),
  }), [])
  const upProps = (u: UpTask) => ({ task: u, selected: upSel.has(u.id), acts: upActs })
  const upMore = upVisible.length - UP_SHOWN
  const bulk = async (action: string, extra: any = {}) => {
    // folders sent to the trash are deleted (only their documents can be restored): asked first, as in the sidebar
    if (action === 'trash' && fSel.size && !(await dlg.confirm({ title: t('to_trash') + '?', message: t('confirm_trash_folders'), ok: t('to_trash'), danger: true }))) return
    if (action === 'reprocess' && !(await dlg.confirm({ title: t('reprocess') + '?', message: t('confirm_reprocess'), ok: t('sel_reprocess') }))) return
    const ids = [...sel], fids = [...fSel]
    try {
      await api('/api/documents/bulk', { body: { ids, folder_ids: fids, action, ...extra } })
      setSel(new Set()); setFSel(new Set()); load(); reload()
      bulkDone(action, ids, fids, extra)
    } catch (e: any) { toast(e.detail) }
  }
  /** What a selection action did, said once it is done: a trashed document just vanished, and a move within "All
   *  documents" changed nothing to see. Trashing documents can be undone from the message (their folders cannot:
   *  a folder sent to the trash is deleted). */
  const bulkDone = (action: string, ids: number[], fids: number[], extra: any) => {
    const n = `: ${ids.length + fids.length}`
    if (action === 'trash') toast(t('dropped_to_trash') + n, fids.length ? undefined : { label: t('undo'), run: () => restoreIds(ids) })
    else if (action === 'move') toast(t('moved_to_folder').replace('{name}', extra.folder_id ? folderPath(folders, extra.folder_id) : t('not_in_folders')) + n)
    else if (action === 'tag_add' || action === 'tag_remove') toast(t(action === 'tag_add' ? 'tag_added_to' : 'tag_removed_from').replace('{name}', tagById.get(extra.tag_ids?.[0])?.name || '') + n)
    else if (action === 'reprocess') toast(t('reprocess_started') + n)
    else if (action === 'restore') toast(t('restored') + n)
  }
  const restoreIds = (ids: number[]) => api('/api/documents/bulk', { body: { ids, action: 'restore' } })
    .then(() => { toast(t('restored') + `: ${ids.length}`); load(); reload(); window.dispatchEvent(new Event('soroka:reload')) }).catch((e) => toast(e.detail))
  const downloadZip = (kind: 'original' | 'pdf') => api('/api/documents/download-zip/ticket', { body: { ids: [...sel], folder_ids: [...fSel], kind } })
    .then((r) => downloadUrl(r.url)).catch((e) => toast(errText(t, e.detail)))
  const rescue = async (id: number) => { try { await api(`/api/documents/${id}/rescue`, { method: 'POST' }); load(); reload() } catch (e: any) { toast(e.detail) } }
  /** Rejected: every selected document saved as a document, in one request (processed pages are not run again) */
  const rescueSelected = () => bulk('rescue')
  /** Permanent deletion: the documents leave the list at once and the request runs behind it (it takes a while for
   *  many documents); on failure the list is reloaded with what is really still there. `all`: every document in the
   *  list goes (Empty trash), also those not loaded yet. */
  const deleteNow = async (ids: number[], request: () => Promise<unknown>, all = false) => {
    ids.forEach((id) => gone.current.add(id))
    shown.current = null
    setSel(new Set())
    const cur = itemsRef.current
    const left = all ? [] : cur.filter((d) => !gone.current.has(d.id))
    setItems(left)
    setTotal((n) => all ? 0 : Math.max(0, n - (cur.length - left.length)))
    try { await request() } catch (e: any) { toast(e.detail) }
    ids.forEach((id) => gone.current.delete(id))
    load(); reload()
  }
  const purge = async (ids: number[]) => {
    if (!(await dlg.confirm({ title: t('purge') + '?', message: t('confirm_purge'), ok: t('purge'), danger: true }))) return
    await deleteNow(ids, () => api('/api/documents/purge', { body: { ids } }))
  }
  const emptyTrash = async () => {
    if (!(await dlg.confirm({ title: t('empty_trash') + '?', message: t('confirm_purge'), ok: t('empty_trash'), danger: true }))) return
    await deleteNow(itemsRef.current.map((d) => d.id), () => api('/api/trash/empty', { method: 'POST' }), true)
  }
  const setLayoutP = (l: 'grid' | 'list') => { setLayout(l); try { localStorage.setItem('layout', l) } catch { /* */ } }
  const open = (d: DocSummary) => nav(`/doc/${d.id}${params.get('q') ? '?q=' + encodeURIComponent(params.get('q')!) : ''}`)
  const dragStart = (e: React.DragEvent, d: DocSummary) =>
    startDrag(e, sel.has(d.id) ? [...sel] : [d.id], sel.has(d.id) ? [...fSel] : [])
  const folderDragStart = (e: React.DragEvent, id: number) =>
    startDrag(e, fSel.has(id) ? [...sel] : [], fSel.has(id) ? [...fSel] : [id])
  /** documents and subfolders dragged from the list: moved into a folder (sidebar or a subfolder card), out of folders,
   *  or to the trash */
  const startDrag = (e: React.DragEvent, ids: number[], folderIds: number[]) => {
    e.dataTransfer.setData(DND, JSON.stringify({ type: 'docs', ids, folders: folderIds }))
    e.dataTransfer.setData(DND_DOCS, '') // readable during the drag (data is not): lets Trash light up for documents only
    if (view !== 'active') e.dataTransfer.setData(DND_LOCKED, '') // out of Trash / Rejected: into folders only
    // inside the app documents are only moved (to a folder, out of folders, to the trash); dropped outside it they
    // are a file (see dragOutFile), which the desktop and other apps take as a copy
    const out = folderIds.length ? null : dragOutFile(ids.map((i) => itemsRef.current.find((d) => d.id === i)).filter((d): d is DocSummary => !!d))
    if (out) e.dataTransfer.setData('DownloadURL', out)
    e.dataTransfer.effectAllowed = out ? 'copyMove' : 'move'
    // while documents are dragged the Trash tab has a larger drop area (styles: body.dragging-docs); not when it
    // does not take them
    if (view === 'active') document.body.classList.add('dragging-docs')
    const end = () => { document.body.classList.remove('dragging-docs'); window.removeEventListener('dragend', end, true); window.removeEventListener('drop', end, true) }
    window.addEventListener('dragend', end, true)
    window.addEventListener('drop', end, true)
    if (ids.length + folderIds.length > 1) setMultiDragImage(e, ids.length + folderIds.length, (e.currentTarget as HTMLElement).querySelector('.thumb img'))
  }
  const activeFilters = FILTER_GROUPS.filter((g) => g.some((k) => params.get(k))).length
  const resetFilters = () => { const p = new URLSearchParams(params); FILTER_GROUPS.flat().forEach((k) => p.delete(k)); setParams(p) }
  // closing the filter panel (its button again, or Esc) also clears the filters it set
  const closeFilters = () => { setShowFilters(false); if (activeFilters) resetFilters() }
  const closeNow = useRef(closeFilters)
  closeNow.current = closeFilters
  useEffect(() => {
    if (!showFilters) return
    // on document: a dropdown open in the panel takes Esc first (it stops it there) and only closes itself; marked
    // handled so the page-wide Esc (App: ends a search) does not act on the same press
    const h = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('.modal-bg')) return
      e.preventDefault()
      closeNow.current()
    }
    document.addEventListener('keydown', h)
    return () => document.removeEventListener('keydown', h)
  }, [showFilters])
  const unfiled = params.get('folder') === 'none' // "Not in folders"; uploads from here go to no folder (folderId null)
  // Home (sidebar): the top-level folders only, no documents (a search from there still searches everything)
  const home = params.get('folder') === 'root' && !params.get('q')
  const folderId = params.get('folder') && !unfiled && params.get('folder') !== 'root' ? Number(params.get('folder')) : null
  const heading = view === 'trash' ? t('trash') : view === 'rejected' ? t('rejected') : home ? t('home') : folderId ? folderPath(folders, folderId) : unfiled ? t('not_in_folders') : t('all_documents')
  // the folder's own subfolders, shown before its documents like in a file explorer (not in a search or the
  // upload-state filter, which show other things)
  // The sidebar's tag filters apply to them as to documents (by the folder's own tags): included tags all of them
  // (or any, in OR mode), excluded tags none of them
  const subfolders = useMemo(() => {
    if (view !== 'active' || (folderId == null && !home) || params.get('q') || params.get('upload')) return []
    const ids = (k: string) => (params.get(k) || '').split(',').filter(Boolean).map(Number)
    const inc = ids('tags'), exc = ids('tags_not'), any = params.get('tag_mode') === 'or'
    const parent = home ? null : folderId
    return folders.filter((f) => f.parent_id === parent
      && (!inc.length || (any ? inc.some((t) => f.tags.includes(t)) : inc.every((t) => f.tags.includes(t))))
      && !exc.some((t) => f.tags.includes(t)))
      .sort((a, b) => a.name.localeCompare(b.name))
  }, [folders, folderId, home, view, params])
  const kidCount = useMemo(() => { const n = new Map<number, number>(); folders.forEach((f) => f.parent_id != null && n.set(f.parent_id, (n.get(f.parent_id) || 0) + 1)); return n }, [folders])
  // a selected folder that is no longer shown (deleted, moved elsewhere) is no longer selected
  useEffect(() => {
    const have = new Set(subfolders.map((f) => f.id))
    setFSel((cur) => { const next = new Set([...cur].filter((id) => have.has(id))); return next.size === cur.size ? cur : next })
  }, [subfolders])
  // documents (or a folder) dropped on a subfolder card go into it, as on the folder in the sidebar
  const dropOnFolder = async (e: React.DragEvent, target: number) => {
    const raw = e.dataTransfer.getData(DND)
    if (!raw) return
    e.preventDefault(); e.stopPropagation()
    const d = JSON.parse(raw)
    try {
      if (d.type === 'docs') {
        const folderIds = (d.folders || []).filter((x: number) => x !== target) // not into itself
        if (!d.ids.length && !folderIds.length) return
        await api('/api/documents/bulk', { body: { ids: d.ids, folder_ids: folderIds, action: 'move', folder_id: target } })
        setSel(new Set()); setFSel(new Set())
      }
      else if (d.type === 'folder' && d.id !== target) await api(`/api/folders/${d.id}`, { method: 'PATCH', body: { move: true, parent_id: target } })
      else return
      reload(); load()
    } catch (err: any) { toast(err.detail) }
  }

  // files dragged in from the computer and dropped anywhere on the list: uploaded into the folder shown (as the
  // dialog would with its defaults); only what can be uploaded (type, size), the rest is named in a message
  const { fileOver, dropCenter, fileDrop } = useFileDrop(area, view === 'active' && !upload, (items) => {
    const { ok, skipped } = checkItems(items)
    if (ok.length) uploads.add(toUploads(ok, { folder: folderId, tagIds: [], combine: false, low: false }))
    // Home shows no documents: files dropped there go into no folder and the list switches to Not in folders,
    // where they appear
    if (ok.length && home) setParam('folder', 'none')
    if (skipped.length) toast(skippedMessage(t, skipped))
  })

  const searchMode = !!params.get('q')
  const narrow = useNarrow()
  // an occurrence opens the place it is in: page text -> that page with the Text tab, context -> the Info tab with
  // the field / message marked, title or file name -> just the document
  const openHit = (d: DocSummary, h: NonNullable<DocSummary['hits']>[number]) => {
    const p = new URLSearchParams({ q: params.get('q') || '' })
    if (h.where === 'text') {
      p.set('tab', 'text')
      if (h.page != null) p.set('page', String(h.page + 1))
      // which occurrence on that page: its text without the hit marks, and where the first matched word starts
      p.set('at', h.text.replace(/[\x01\x02]/g, ''))
      p.set('ao', String(Math.max(0, h.text.indexOf('\x01'))))
    }
    else if (h.where === 'context') { p.set('tab', 'info'); if (h.field) p.set('focus', h.field) }
    else return nav(`/doc/${d.id}`)
    nav(`/doc/${d.id}?${p}`)
  }
  const restore = (id: number) => api('/api/documents/bulk', { body: { ids: [id], action: 'restore' } })
    .then(() => { setSel((o) => { const n = new Set(o); n.delete(id); return n }); load(); reload() }).catch((err) => toast(err.detail))
  // the cards get one unchanging set of actions that always calls the current handlers, so a card is redrawn only
  // when its document or its selection changes
  const actsNow = useRef<CardActs>(null as any)
  actsNow.current = { click: (d) => (selecting ? toggle(d.id) : open(d)), toggle, dragStart, rescue, restore }
  const acts = useMemo<CardActs>(() => ({
    click: (d) => actsNow.current.click(d), toggle: (id) => actsNow.current.toggle(id),
    dragStart: (e, d) => actsNow.current.dragStart(e, d), rescue: (id) => actsNow.current.rescue(id), restore: (id) => actsNow.current.restore(id),
  }), [])
  // opening a folder ends a search, also one typed but not made yet
  const openFolder = (id: number) => { window.dispatchEvent(new Event('soroka:end-search')); setParam('folder', String(id)) }
  const folderActsNow = useRef<FolderActs>(null as any)
  folderActsNow.current = {
    click: (id) => (selecting ? folderToggle(id) : openFolder(id)), toggle: (id) => folderToggle(id),
    dragStart: folderDragStart, drop: dropOnFolder, over: setDropOver,
  }
  const folderActs = useMemo<FolderActs>(() => ({
    click: (id) => folderActsNow.current.click(id), toggle: (id) => folderActsNow.current.toggle(id),
    dragStart: (e, id) => folderActsNow.current.dragStart(e, id), drop: (e, id) => folderActsNow.current.drop(e, id),
    over: (id) => folderActsNow.current.over(id),
  }), [])
  // the drop highlight goes when the drag ends anywhere (a drop elsewhere or Esc does not always send a dragleave)
  useEffect(() => {
    const off = () => setDropOver(null)
    window.addEventListener('dragend', off, true)
    window.addEventListener('drop', off, true)
    return () => { window.removeEventListener('dragend', off, true); window.removeEventListener('drop', off, true) }
  }, [])
  const paths = useMemo(() => folderPaths(folders), [folders]) // the Folder column: one map, not one per row
  const card = (d: DocSummary) => <DocCard key={d.id} d={d} selected={sel.has(d.id)} view={view} acts={acts} />
  return (
    <div className={nSel > 0 ? 'has-selection' : undefined} {...fileDrop}>
      {/* the toolbar and the filter panel stay at the top while the list scrolls under them */}
      <div className="list-head">
      {/* while documents are selected the selection actions replace the regular toolbar (same place, same height) */}
      <div className={'toolbar' + (nSel > 0 ? ' selecting' : '')}>
        {nSel > 0 ? <>
        <b>{nSel} {t('selected')}</b>
        <span className="spacer" />
        <button className="link" onClick={selectAll} title="Ctrl+A">{t('select_all')}</button>
        <button className="link" onClick={() => { setSel(new Set()); setUpSel(new Set()); setFSel(new Set()) }}><X size={14} /> {t('clear_selection')}</button>
        {/* desktop: on the right of the bar; phone: a bottom action bar in place of the tab bar */}
        <div className="sel-actions">
          {upSel.size > 0 && <>
            <button onClick={() => uploads.pause([...upSel])}><Pause size={16} /> <span>{t('up_pause')}</span></button>
            <button onClick={() => uploads.resume([...upSel])}><Play size={16} /> <span>{t('up_resume')}</span></button>
            <button className="danger" onClick={() => cancelUploads([...upSel])}><X size={16} /> <span>{t('up_cancel')}</span></button>
          </>}
          {view === 'active' && sel.size + fSel.size > 0 && <>
            <FolderMenu label={t('sel_move')} onPick={(f) => bulk('move', { folder_id: f })} />
            <TagAdder exclude={[]} icon={<TagIcon size={16} />} label={t('sel_tag_add')} onAdd={(id) => bulk('tag_add', { tag_ids: [id] })} />
            <TagAdder exclude={[]} icon={<Tags size={16} />} label={t('sel_tag_remove')} noCreate onAdd={(id) => bulk('tag_remove', { tag_ids: [id] })} />
            <Menu className="sel-more-item" icon={<Download size={16} />} label={t('download')} align="right"
              items={[{ key: 'original', label: t('sel_dl_originals') }, { key: 'pdf', label: t('sel_dl_pdfs') }]}
              onSelect={(k) => downloadZip(k as 'original' | 'pdf')} />
            <button className="sel-more-item" onClick={() => bulk('reprocess')} title={t('reprocess')}><RefreshCw size={16} /> <span>{t('sel_reprocess')}</span></button>
            <button className="danger" onClick={() => bulk('trash')}><Trash2 size={16} /> <span>{t('to_trash')}</span></button>
            {/* phone: six actions did not fit the bar (labels on top of each other); downloads and re-processing go in here */}
            <Menu className="sel-more" icon={<MoreHorizontal size={16} />} label={t('more')} caret={false} align="right"
              items={[{ key: 'original', label: t('sel_dl_originals'), icon: <Download size={14} /> }, { key: 'pdf', label: t('sel_dl_pdfs'), icon: <Download size={14} /> }, { key: 'reprocess', label: t('sel_reprocess'), icon: <RefreshCw size={14} /> }]}
              onSelect={(k) => (k === 'reprocess' ? bulk('reprocess') : downloadZip(k as 'original' | 'pdf'))} />
          </>}
          {view === 'rejected' && sel.size > 0 && <button title={t('rescue')} onClick={rescueSelected}><LifeBuoy size={16} /> <span><span className="lbl-wide">{t('rescue')}</span><span className="lbl-narrow">{t('rescue_short')}</span></span></button>}
          {view === 'trash' && sel.size > 0 && <button onClick={() => bulk('restore')}><ArchiveRestore size={16} /> <span>{t('restore')}</span></button>}
          {(view === 'trash' || view === 'rejected') && sel.size > 0 && user.role === 'admin' && <button className="danger" onClick={() => purge([...sel])}><Trash2 size={16} /> <span>{t('purge')}</span></button>}
        </div>
        </> : <>
        <div className="tb-title">
          <h2>{heading}</h2>
          <span className="muted">{params.get('q') ? ((loading || stale) && !docsShown.length ? t('searching') : `${total} ${t('results')}`) : dimmed ? (knownCount == null ? t('loading') : plural(t, lang, knownCount, 'pl_docs')) : home ? plural(t, lang, subfolders.length, 'pl_folders') : plural(t, lang, total, 'pl_docs')}</span>
          {upVisible.length > 0 && <button className="link small" onClick={() => setParam('upload', upFilter ? '' : 'uploading')}>· {upVisible.length} {t('up_count')}</button>}
        </div>
        <span className="spacer" />
        {view === 'active' && !home && <button onClick={() => (showFilters ? closeFilters() : setShowFilters(true))} className={showFilters || activeFilters ? 'active' : ''}>
          <SlidersHorizontal size={15} /> {t('filters')}{activeFilters > 0 && <span className="count">{activeFilters}</span>}</button>}
        {total > 0 && (() => {
          // sort = "<field>_<asc|desc>"; none = newest received first
          const [field, dir] = parseSort(params.get('sort'))
          const set = (f: SortField, d: 'asc' | 'desc') => setParam('sort', f === 'received' && d === 'desc' ? '' : `${f}_${d}`)
          return <div className="seg sort-btn">
            <button onClick={() => set(field, dir === 'asc' ? 'desc' : 'asc')} title={t(dir === 'asc' ? 'sort_asc' : 'sort_desc')}>
              {dir === 'asc' ? <ArrowUpNarrowWide size={15} /> : <ArrowDownWideNarrow size={15} />}</button>
            <Select value={field} onChange={(f) => set(f, SORT_DEFAULT_DIR[f])} title={t('sort')}
              options={SORT_FIELDS.map((f) => ({ value: f, label: t(`sort_${f}`) }))} />
          </div>
        })()}
        {!searchMode && <div className="seg"><button className={layout === 'grid' ? 'active' : ''} onClick={() => setLayoutP('grid')} title={t('layout_grid')}><LayoutGrid size={15} /></button><button className={layout === 'list' ? 'active' : ''} onClick={() => setLayoutP('list')} title={t('layout_list')}><List size={15} /></button></div>}
        {view === 'active' && !home && <button className="primary upload-btn" onClick={() => setUpload(true)} title={t('upload')}><UploadIcon size={16} /> <span>{t('upload')}</span></button>}
        {view === 'trash' && user.role === 'admin' && total > 0 && <button className="danger" onClick={emptyTrash} title={t('empty_trash')}><Trash2 size={15} /> <span className="lbl-phone-hide">{t('empty_trash')}</span></button>}
        </>}
      </div>
      {view === 'rejected' && <div className="filters muted small">{t('rejected_help')}</div>}
      {view === 'trash' && <div className="filters muted small">{t('trash_help')}</div>}
      {showFilters && view === 'active' && <FilterPanel fileTypes={fileTypes} upFilter={upFilter} hasUploads={uploads.tasks.length > 0}
        activeFilters={activeFilters} resetFilters={resetFilters} />}
      </div>
      <div ref={area} className="results" onMouseDown={startBand}>
      {band && <div className="band" style={{ left: band.x, top: band.y, width: band.w, height: band.h }} />}
      {fileOver && (
        <div className={'file-drop' + (fileOver === 'none' ? ' bad' : '')}><div className="file-drop-msg"
          style={dropCenter ? { left: dropCenter.x, top: dropCenter.y } : { visibility: 'hidden' }}>
          {fileOver === 'none'
            ? <span className="icon-text"><Ban size={24} /> {t('drag_not_supported')}</span>
            : <span className="icon-text"><UploadIcon size={28} /> {t('drop_to_upload')} <b>{home ? t('not_in_folders') : heading}</b></span>}
          {fileOver === 'some' && <span className="small file-drop-warn">{t('drag_some_not_supported')}</span>}
          <span className="small muted">{t('upload_limits')}</span>
        </div></div>
      )}
      {upFilter && <div className="filters small">{t('up_filter_on')} <button className="link" onClick={() => setParam('upload', '')}><X size={13} /> {t('clear_selection')}</button></div>}
      {!loading && !stale && docsShown.length === 0 && upVisible.length === 0 && subfolders.length === 0 && <div className="page-pad muted">{t('nothing_found')}</div>}
      {(loading || stale) && searchMode && docsShown.length === 0 && <div className="page-pad muted">{t('loading')}</div>}
      {searchMode ? (
        /* search: one row per document — its card on the left, every place the words occur on the right */
        <div className="hit-rows">
          {docsShown.map((d) => (
            <div key={d.id} className="hit-row">
              {card(d)}
              <div className="hits"><div className="hits-in">
                {(d.hits || []).map((h, i) => <div key={i} className="hit-line" role="link" tabIndex={0} onClick={() => (selecting ? toggle(d.id) : openHit(d, h))}
                  onKeyDown={(e) => { if (e.key === 'Enter') openHit(d, h) }}><span className={'hit-where ' + h.where}>{t('hit_' + h.where)}</span><Snippet text={h.text} lead={narrow ? 18 : undefined} /></div>)}
              </div></div>
            </div>
          ))}
        </div>
      ) : layout === 'grid' ? (
        <div className={'grid' + (dimmed ? ' list-dimmed' : '')}>
          {subfolders.map((f) => <FolderCard key={'f' + f.id} f={f} kids={kidCount.get(f.id) || 0} selected={fSel.has(f.id)} over={dropOver === f.id} acts={folderActs} />)}
          {upVisible.slice(0, UP_SHOWN).map((u) => <UploadCard key={u.id} {...upProps(u)} />)}
          {upMore > 0 && <div className="up-more muted small">{t('up_more').replace('{n}', String(upMore))}</div>}
          {docsShown.map(card)}
        </div>
      ) : (
        <table className={'list docs-list' + (dimmed ? ' list-dimmed' : '')}>
          <thead><tr><th style={{ width: 30 }}><input type="checkbox" checked={sel.size === items.length && items.length > 0} onChange={(e) => setSel(e.target.checked ? new Set(items.map((d) => d.id)) : new Set())} /></th>
            <th>{t('title')}</th><th>{t('folder')}</th>{view === 'active' && <th>{t('tags')}</th>}<th>{t('source')}</th><th>{t('received')}</th><th>{t('status')}</th></tr></thead>
          <tbody>
            {subfolders.map((f) => <FolderRow key={'f' + f.id} f={f} kids={kidCount.get(f.id) || 0} selected={fSel.has(f.id)} over={dropOver === f.id} acts={folderActs} />)}
            {upVisible.slice(0, UP_SHOWN).map((u) => <UploadRow key={u.id} {...upProps(u)} />)}
            {upMore > 0 && <tr><td /><td colSpan={6} className="muted small">{t('up_more').replace('{n}', String(upMore))}</td></tr>}
            {docsShown.map((d) => (
              <DocRow key={d.id} d={d} selected={sel.has(d.id)} view={view} folder={paths.get(d.folder_id) || ''} acts={acts} />
            ))}
          </tbody>
        </table>
      )}
      {!upFilter && !stale && items.length < total && <div ref={moreRef} style={{ textAlign: 'center', padding: 16 }}>
        {showMoreBtn ? <button disabled={loading} onClick={loadMore}>{t('load_more')}</button> : loading && <span className="muted small">{t('loading')}</span>}</div>}
      </div>
      {upload && <UploadModal folderId={folderId} onClose={() => setUpload(false)} />}
    </div>
  )
}

/** A phone-width screen (the layout's own breakpoint), followed as it changes. */
function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => matchMedia('(max-width: 640px)').matches)
  useEffect(() => {
    const mq = matchMedia('(max-width: 640px)')
    const h = () => setNarrow(mq.matches)
    mq.addEventListener('change', h)
    return () => mq.removeEventListener('change', h)
  }, [])
  return narrow
}

/** What counts as a field with its own keys (Ctrl+A, Esc): not a checkbox or radio button. */
export const TEXT_FIELD = 'input:not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable="true"]'

/** Whether a list query (see DocumentsPage's query()) is a search. */
const isSearch = (s: string | null) => !!s && new URLSearchParams(s).has('q')

/** A filter with its name in small type on the box's top border, at the left (instead of "Name: value" inside). */
function Field({ label, wide, children }: { label: string; wide?: boolean; children: React.ReactNode }) {
  return <span className={'flt' + (wide ? ' flt-wide' : '')}><span className="flt-label">{label}</span>{children}</span>
}

/** The File type filter's options: every file type there is among the documents, with counts. Fetched once when the
 *  page loads, so the panel opens with its final width (the select is as wide as its longest option: filled in only
 *  after opening, it widened and the bar jumped); again when the filters open and whenever documents change
 *  (trashed, deleted, arrived), so the counts stay true while the panel is open. */
function useFileTypes(showFilters: boolean, total: number) {
  const [fileTypes, setFileTypes] = useState<{ value: string; label: string; count: number }[]>([])
  const getFileTypes = useCallback(() =>
    api<typeof fileTypes>('/api/documents/suggest?field=file_type&limit=100').then(setFileTypes).catch(() => {}), [])
  useEffect(() => { getFileTypes() }, [getFileTypes])
  useEffect(() => {
    if (!showFilters) return
    getFileTypes()
    window.addEventListener('soroka:reload', getFileTypes)
    return () => window.removeEventListener('soroka:reload', getFileTypes)
  }, [showFilters, total, getFileTypes])
  return fileTypes
}

/** Back from a document (or any page opened from here): the list as it was left, with as many documents loaded
 *  ("Load more") and scrolled to the same place; saved per history entry when the list is left. Also loads the
 *  list whenever its query changes (`fetchList` is new). */
function useListPlace(area: React.RefObject<HTMLDivElement>, items: DocSummary[], itemsRef: React.MutableRefObject<DocSummary[]>,
  fetchList: (offset: number, n: number) => void, key: string, page: number) {
  const place = useRef(listPlaces.get(key))
  const restoreTop = useRef(place.current?.top)
  const firstFetch = useRef(fetchList)
  // layout: a list remembered (useDocList) replaces the one before ahead of the next paint, without a "Loading…" frame
  useLayoutEffect(() => {
    // only for the list as it was opened: a new search or filter starts from the top as before
    const n = fetchList === firstFetch.current ? place.current?.n : undefined
    fetchList(0, Math.min(MAX_LIST, Math.max(page, n || 0)))
  }, [fetchList])
  useLayoutEffect(() => {
    const scroller = area.current?.closest('.content')
    if (restoreTop.current == null || !items.length || !scroller) return
    scroller.scrollTop = restoreTop.current
    restoreTop.current = undefined
  }, [items])
  const locKey = useRef(key)
  locKey.current = key
  useLayoutEffect(() => {  // layout: saved before the document view replaces the list and resets the scroll
    const scroller = area.current?.closest('.content')
    if (!scroller) return
    let top = scroller.scrollTop
    const onScroll = () => { top = scroller.scrollTop }
    scroller.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      scroller.removeEventListener('scroll', onScroll)
      // saved when the list is left (the document view replaces it): its history entry remembers the place
      if (itemsRef.current.length) {
        listPlaces.delete(locKey.current)
        listPlaces.set(locKey.current, { n: itemsRef.current.length, top })
        if (listPlaces.size > 50) listPlaces.delete(listPlaces.keys().next().value!)
      }
    }
  }, [])
}

/** Rubber-band selection: press on empty space and drag; Ctrl/Shift adds to the selection, a plain click clears it. */
function useRubberBand(area: React.RefObject<HTMLDivElement>, sel: Set<number>, upSel: Set<string>, fSel: Set<number>,
  setSel: React.Dispatch<React.SetStateAction<Set<number>>>, setUpSel: React.Dispatch<React.SetStateAction<Set<string>>>,
  setFSel: React.Dispatch<React.SetStateAction<Set<number>>>) {
  const [band, setBand] = useState<{ x: number; y: number; w: number; h: number } | null>(null)
  const startBand = (e: React.MouseEvent) => {
    if (e.button !== 0 || !area.current) return
    if ((e.target as HTMLElement).closest('[data-doc-id], [data-upload-id], [data-folder-id], button, input, a, thead, .dd-pop')) return
    const wrap = area.current
    const r0 = wrap.getBoundingClientRect()
    const sx = e.clientX - r0.left, sy = e.clientY - r0.top
    const additive = e.ctrlKey || e.metaKey || e.shiftKey
    const base = additive ? new Set(sel) : new Set<number>()
    const upBase = additive ? new Set(upSel) : new Set<string>()
    const fBase = additive ? new Set(fSel) : new Set<number>()
    const scroller = wrap.closest('.content') as HTMLElement | null
    // every card's box relative to the list, measured once: scrolling moves the list and its cards together
    const boxes = <K,>(q: string, key: (el: HTMLElement) => K) => Array.from(wrap.querySelectorAll<HTMLElement>(q)).map((el) => {
      const b = el.getBoundingClientRect()
      return { key: key(el), x: b.left - r0.left, y: b.top - r0.top, w: b.width, h: b.height }
    })
    const docBoxes = boxes('[data-doc-id]', (el) => Number(el.dataset.docId))
    const upBoxes = boxes('[data-upload-id]', (el) => el.dataset.uploadId!)
    const fBoxes = boxes('[data-folder-id]', (el) => Number(el.dataset.folderId))
    const hit = <K,>(list: { key: K; x: number; y: number; w: number; h: number }[], from: Set<K>, x: number, y: number, w: number, h: number) => {
      const next = new Set(from)
      for (const b of list) if (b.x < x + w && b.x + b.w > x && b.y < y + h && b.y + b.h > y) next.add(b.key)
      return next
    }
    const same = <K,>(a: Set<K>, b: Set<K>) => a.size === b.size && [...a].every((k) => b.has(k))
    let moved = false, frame = 0, last: MouseEvent | null = null
    e.preventDefault()
    // mouse moves are handled once per frame, with the latest position
    const step = () => {
      frame = 0
      const ev = last!
      const r = wrap.getBoundingClientRect()
      const cx = ev.clientX - r.left, cy = ev.clientY - r.top
      if (!moved && Math.abs(cx - sx) + Math.abs(cy - sy) < 5) return
      moved = true
      const x = Math.min(sx, cx), y = Math.min(sy, cy), w = Math.abs(cx - sx), h = Math.abs(cy - sy)
      setBand({ x, y, w, h })
      const next = hit(docBoxes, base, x, y, w, h), upNext = hit(upBoxes, upBase, x, y, w, h)
      setSel((cur) => (same(cur, next) ? cur : next)) // unchanged selection: the list is not redrawn
      setUpSel((cur) => (same(cur, upNext) ? cur : upNext))
      const fNext = hit(fBoxes, fBase, x, y, w, h)
      setFSel((cur) => (same(cur, fNext) ? cur : fNext))
      if (scroller) {  // auto-scroll near the edges
        const sr = scroller.getBoundingClientRect()
        if (ev.clientY > sr.bottom - 40) scroller.scrollTop += 20
        else if (ev.clientY < sr.top + 100) scroller.scrollTop -= 20
      }
    }
    const move = (ev: MouseEvent) => { last = ev; if (!frame) frame = requestAnimationFrame(step) }
    const up = () => {
      if (frame) { cancelAnimationFrame(frame); step() } // the last move still counts
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      setBand(null)
      if (!moved && !additive) { setSel(new Set()); setUpSel(new Set()); setFSel(new Set()) }
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }
  return { band, startBand }
}

/** Files dragged in from the computer onto the list (`enabled`): what is being dragged as far as the types tell
 *  (fileOver: 'ok' | 'some' | 'none' supported), where the overlay's message goes, the drop handlers. Only files
 *  from outside: documents dragged within the page carry no 'Files'. */
function useFileDrop(area: React.RefObject<HTMLDivElement>, enabled: boolean, onDrop: (items: Item[]) => void) {
  const [fileOver, setFileOver] = useState<false | 'ok' | 'some' | 'none'>(false)
  const dragDepth = useRef(0) // enter/leave fire for every child crossed: count them to know when the pointer left
  // the overlay's message sits at the centre of the part of the overlay that is on screen (the list can be much
  // taller than the window and scrolled anywhere)
  const [dropCenter, setDropCenter] = useState<{ x: number; y: number } | null>(null)
  useLayoutEffect(() => {
    if (!fileOver || !area.current) return setDropCenter(null)
    const r = area.current.getBoundingClientRect()
    const s = (area.current.closest('.content') as HTMLElement | null)?.getBoundingClientRect()
    const top = Math.max(r.top, s?.top ?? 0, 0), bottom = Math.min(r.bottom, s?.bottom ?? innerHeight, innerHeight)
    const left = Math.max(r.left, 0), right = Math.min(r.right, innerWidth)
    setDropCenter({ x: (left + right) / 2, y: (top + bottom) / 2 })
  }, [!!fileOver])
  // a refused drop (unsupported files) or a drag that ended outside leaves no drop event to clear the overlay;
  // mouse moves never happen during a drag, so the first one after it ends does
  useEffect(() => {
    if (!fileOver) return
    const reset = () => { dragDepth.current = 0; setFileOver(false) }
    document.addEventListener('mousemove', reset)
    return () => document.removeEventListener('mousemove', reset)
  }, [fileOver])
  const isFileDrag = (e: React.DragEvent) => enabled && Array.from(e.dataTransfer.types).includes('Files')
  const fileDrop = {
    onDragEnter: (e: React.DragEvent) => { if (!isFileDrag(e)) return; e.preventDefault(); dragDepth.current++; setFileOver(dragVerdict(e.dataTransfer)) },
    onDragOver: (e: React.DragEvent) => {
      if (!isFileDrag(e)) return
      e.preventDefault()
      e.dataTransfer.dropEffect = dragVerdict(e.dataTransfer) === 'none' ? 'none' : 'copy'
    },
    onDragLeave: (e: React.DragEvent) => { if (!isFileDrag(e)) return; if (--dragDepth.current <= 0) { dragDepth.current = 0; setFileOver(false) } },
    onDrop: async (e: React.DragEvent) => {
      if (!isFileDrag(e)) return
      e.preventDefault(); dragDepth.current = 0; setFileOver(false)
      onDrop(await itemsFromDrop(e.dataTransfer))
    },
  }
  return { fileOver, dropCenter, fileDrop }
}

/** The Filters panel (source, file type, status, language, dates, sender, chat); the filters live in the address. */
function FilterPanel({ fileTypes, upFilter, hasUploads, activeFilters, resetFilters }: {
  fileTypes: { value: string; label: string; count: number }[]; upFilter: string; hasUploads: boolean
  activeFilters: number; resetFilters: () => void
}) {
  const { t } = useT()
  const [params, setParams] = useSearchParams()
  const setParam = (k: string, v: string) => { const p = new URLSearchParams(params); v ? p.set(k, v) : p.delete(k); setParams(p) }
  return (
    <div className="filters filter-panel">
      <Field label={t('source')}><Select value={params.get('source') || ''} onChange={(v) => setParam('source', v)}
        options={[{ value: '', label: t('any') }, ...['upload', 'whatsapp', 'telegram', 'email', 'import'].map((x) => ({ value: x, label: t('source_' + x) }))]} /></Field>
      <Field label={t('file_type')}><Select value={params.get('file_type') || ''} onChange={(v) => setParam('file_type', v)}
        options={[{ value: '', label: t('any') }, ...fileTypes.map((x) => ({ value: x.value, label: `${x.label} (${x.count})` })),
          // a type picked earlier (link) that no document has any more stays shown
          ...(params.get('file_type') && !fileTypes.some((x) => x.value === params.get('file_type')) ? [{ value: params.get('file_type')!, label: params.get('file_type')!.toUpperCase() }] : [])]} /></Field>
      {/* one Status filter: document states (review param) and, while files are uploaded from this browser, upload
          states (upload param, shows those uploads only) */}
      <Field label={t('status')}><Select value={upFilter ? 'up:' + upFilter : params.get('review') || ''}
        onChange={(v) => {
          const p = new URLSearchParams(params)
          p.delete('review'); p.delete('upload')
          if (v.startsWith('up:')) p.set('upload', v.slice(3)); else if (v) p.set('review', v)
          setParams(p)
        }}
        options={[{ value: '', label: t('any') }, { value: 'queued', label: t('queued') }, { value: 'processing', label: t('processing') },
          { value: 'needs_review', label: t('needs_review') }, { value: 'check', label: t('st_check') }, { value: 'ok', label: t('st_ok') },
          { value: 'error', label: t('error') },
          ...(hasUploads || upFilter ? [{ value: 'up:uploading', label: t('up_f_uploading') },
            { value: 'up:paused', label: t('st_up_paused') }, { value: 'up:failed', label: t('st_up_failed') }] : [])]} /></Field>
      <Field label={t('language')}><Select value={params.get('language') || ''} onChange={(v) => setParam('language', v)}
        options={[{ value: '', label: t('any') }, { value: 'ru', label: 'RU' }, { value: 'en', label: 'EN' }, { value: 'el', label: 'EL' }, { value: 'mixed', label: t('lang_mixed') }]} /></Field>
      {([['received', 'received'], ['date', 'doc_date']] as const).map(([k, label]) => (
        <Field key={k} label={t(label)}><DateRangeFilter label={t(label)} from={params.get(`${k}_from`) || ''} to={params.get(`${k}_to`) || ''}
          onChange={(f, to) => setParams((p) => { const n = new URLSearchParams(p); f ? n.set(`${k}_from`, f) : n.delete(`${k}_from`); to ? n.set(`${k}_to`, to) : n.delete(`${k}_to`); return n })} /></Field>
      ))}
      {/* pick a sender / chat from the list, or type part of a name: "ant" finds every sender containing it */}
      {(['sender', 'chat'] as const).map((k) => (
        <Field key={k} label={t(k)}><Combo className="text-filter" placeholder={t('any')} value={params.get(k) || ''} onCommit={(v) => setParam(k, v)}
          load={(q) => api(`/api/documents/suggest?field=${k}&q=${encodeURIComponent(q)}`)} /></Field>
      ))}
      {activeFilters > 0 && <button className="link reset-filters" onClick={resetFilters}><X size={14} /> {t('reset_filters')}</button>}
    </div>
  )
}

/** The list's query string (without paging) for what the address asks. */
function listQuery(params: URLSearchParams, view: string): string {
  const p = new URLSearchParams({ view })
  const g = (k: string) => params.get(k) || ''
  if (g('q')) p.set('q', g('q'))
  if (g('folder') === 'none') p.set('unfiled', 'true')
  else if (g('folder') === 'root') { if (!g('q')) p.set('folder_id', '-1') } // Home lists no documents: a folder none is in
  else if (g('folder')) p.set('folder_id', g('folder'))
  if (g('tags')) p.set(g('tag_mode') === 'or' ? 'tags_any' : 'tags_all', g('tags'))
  if (g('tags_not')) p.set('tags_not', g('tags_not'))
  for (const k of ['source', 'file_type', 'review', 'status', 'sender', 'chat', 'received_from', 'received_to', 'date_from', 'date_to', 'sort', 'language'])
    if (g(k)) p.set(k, g(k))
  return p.toString()
}

/** The documents listed for `query()`: fetched in pages, answers that arrive late or answer another query dropped,
 *  an unchanged answer not applied (no redraw). */
function useDocList(query: () => string, toast: (m: string) => void) {
  const [items, setItems] = useState<DocSummary[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const itemsRef = useRef(items)
  itemsRef.current = items
  const loadSeq = useRef(0) // numbers the requests
  const appliedSeq = useRef(0) // the newest answer on screen: an older one arriving later must not replace it
  const curQuery = useRef('') // search-as-you-type: an answer to a query no longer asked is dropped
  const shown = useRef<string | null>(null) // the text of the answer on screen (offset 0)
  const shownQuery = useRef<string | null>(null) // the query the documents on screen were listed for
  // documents whose permanent deletion is under way: gone from the list at once (emptying a large trash takes a while)
  const gone = useRef<Set<number>>(new Set())
  /** offset 0: (re)load the first n documents in place of the list; offset > 0: add the next n ("Load more") */
  /** puts an answer on screen (unless it is the one there already) */
  const show = useCallback((text: string, q: string, offset: number, n: number) => {
    const same = q === shownQuery.current // a refresh of the list on screen (not another folder, filter or search)
    shownQuery.current = q
    // same answer as what is on screen (next letter of the same word, background refresh): leave the list alone
    if (offset === 0) { if (text === shown.current) return; shown.current = text } else shown.current = null
    const r = JSON.parse(text)
    // documents being deleted stay hidden until the deletion is done (the server lists them until it commits)
    const items = r.items.filter((d: DocSummary) => !gone.current.has(d.id))
    setTotal(Math.max(0, r.total - (r.items.length - items.length)))
    setItems((cur) => {
      const next = keepUnchanged(cur, items)
      // a reload of the first n while more are on screen (a "Load more" answered meanwhile, or more than MAX_LIST
      // loaded): the documents after the first n stay. Replaced, the page just loaded disappeared again. Not those
      // of another list: they were added under the new one
      if (offset === 0 && same && r.items.length >= n && cur.length > n) {
        const have = new Set(next.map((d) => d.id))
        return [...next, ...cur.slice(n).filter((d) => !have.has(d.id) && !gone.current.has(d.id))]
      }
      if (offset === 0) return next
      const have = new Set(cur.map((d) => d.id)) // the list may have shifted since: no document twice
      return [...cur, ...next.filter((d) => !have.has(d.id))]
    })
  }, [])
  const fetchList = useCallback((offset: number, n: number) => {
    const seq = ++loadSeq.current
    const q = query()
    curQuery.current = q
    // another list opened (folder, filter, search) that was seen lately: shown at once from what was remembered,
    // and not asked for again when nothing can have changed since
    const cached = offset === 0 && q !== shownQuery.current ? listCache.get(q) : undefined
    if (cached) {
      appliedSeq.current = seq
      show(cached.text, q, 0, n)
      if (cached.version === currentDataVersion() && cached.writes === writeCount() && cached.n >= n) {
        setLoading(false)
        return
      }
    }
    setLoading(true)
    const version = currentDataVersion(), writes = writeCount() // what this answer is up to date with
    // a new search (other text, or into / out of a search): what is on screen answers another question, so it goes
    // and "Loading…" shows until the answer comes. Kept, it flashed: the plain list shown as search results, or the
    // results for "te" (one match) still there while "test" (none) was asked. A refresh of the same query and
    // changes to the plain list keep the documents on screen until the new answer replaces them.
    if (offset === 0 && q !== shownQuery.current && (isSearch(q) || isSearch(shownQuery.current))) {
      shownQuery.current = q
      shown.current = null
      setItems([])
      setTotal(0)
    }
    api(`/api/documents?${q}&offset=${offset}&limit=${n}`, { raw: true }).then((res: Response) => res.text()).then((text) => {
      // an answer to the same query is shown even when newer reloads are on their way: many uploads finishing one
      // after another each ask for a reload, and dropping all but the last kept every saved upload waiting for the
      // last one (each list request outlasted the gap to the next save)
      // "Load more" answers are added whenever they come (also after a newer reload): dropped, the page just loaded
      // vanished and had to be asked for again
      if (offset === 0 && seq >= (listCache.get(q)?.seq ?? 0)) {  // remembered (the newest of most recently used)
        listCache.delete(q)
        listCache.set(q, { text, n, seq, version, writes })
        if (listCache.size > LIST_CACHE_SIZE) listCache.delete(listCache.keys().next().value!)
      }
      if (q !== curQuery.current || (offset === 0 && seq < appliedSeq.current)) return
      if (offset === 0) appliedSeq.current = seq
      show(text, q, offset, n)
    })
      .catch((e) => { if (seq === loadSeq.current) toast(e.detail) }).finally(() => { if (seq === loadSeq.current) setLoading(false) })
  }, [query, show])
  return { items, setItems, total, setTotal, loading, fetchList, itemsRef, shown, shownQuery, gone }
}

/** Scrolling near the end loads the next documents by itself, up to AUTO_MAX on the page; from there on (or when an
 *  automatic load brought nothing new) the Load more button does it, so the page does not grow without end. */
function useAutoLoad(items: DocSummary[], total: number, loading: boolean, loadMore: () => void,
  fetchList: unknown, itemsRef: React.MutableRefObject<DocSummary[]>) {
  const moreRef = useRef<HTMLDivElement>(null)
  const autoAt = useRef(-1) // list length the last automatic load started from: never twice from the same one
  useEffect(() => { autoAt.current = -1 }, [fetchList]) // a new search or filter: a new list
  const moreNow = useRef({ loading, more: loadMore })
  moreNow.current = { loading, more: loadMore }
  const autoOn = items.length < AUTO_MAX && autoAt.current !== items.length
  const showMoreBtn = !autoOn && !(loading && autoAt.current === items.length)
  useEffect(() => {
    const el = moreRef.current, root = el?.closest('.content')
    if (!el || !root || !autoOn) return
    const io = new IntersectionObserver((es) => {
      if (!es.some((e) => e.isIntersecting) || moreNow.current.loading || autoAt.current === itemsRef.current.length) return
      autoAt.current = itemsRef.current.length
      moreNow.current.more()
    }, { root, rootMargin: '0px 0px 800px 0px' }) // starts about a screen before the end is reached
    io.observe(el)
    return () => io.disconnect()
  }, [autoOn, loading, items.length < total])
  return { moreRef, showMoreBtn }
}
