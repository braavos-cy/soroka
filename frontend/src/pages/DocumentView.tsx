import { Fragment, lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import { errText, procText, useT } from '../i18n'
import { folderPath, useStore } from '../store'
import { FileName, fmtBytes, fmtDate, PageThumb, TagAdder, TagChips, TierBadge } from '../components/Pickers'
import { Menu, pressable, Select, useDialog } from '../components/ui'
import { AlertTriangle, ArchiveRestore, ArrowDown, Info, ArrowLeft, ArrowUp, Check, CheckCheck, Clock, Crop, Download, FolderSearch, Grid3x3, History, Layers2, Loader2, MoreHorizontal, Redo2, RefreshCw, RotateCcw, RotateCw, Trash2, Undo2, ZoomIn, ZoomOut } from 'lucide-react'

// the crop / mesh editors: loaded the first time one is opened
const CropEditor = lazy(() => import('../components/PageEditors').then((m) => ({ default: m.CropEditor })))
const MeshEditor = lazy(() => import('../components/PageEditors').then((m) => ({ default: m.MeshEditor })))

// Pipeline tab: only the steps the user can adjust (consistency is shown inside OCR, it checks the OCR result).
// The automatic, read-only steps are listed in the Info tab.
const TOOL_STAGES = ['acceptance', 'crop', 'orientation', 'dewarp', 'deskew', 'cleanup', 'ocr'] // processing order (recipe.py STAGES)
const INFO_STAGES = ['quality', 'layout', 'outputs']
const TIER_RANK: Record<string, number> = { low: 0, medium: 1, high: 2 }
const worstTier = (...ts: (string | null | undefined)[]) =>
  ts.filter((x): x is string => !!x && x in TIER_RANK).sort((a, b) => TIER_RANK[a] - TIER_RANK[b])[0] ?? null

// what the badge under a page thumbnail shows: a processing state, or the quality tier (reviewed = OK)
const CAT_ORDER = ['high', 'medium', 'low', 'error', 'processing', 'queued', 'stopped', 'excluded', 'rejected', 'none']
function pageCat(p: any, docStatus?: string): string {
  if (docStatus === 'rejected') return 'rejected' // judged as a whole: no OK / check on its pages
  if (['queued', 'processing', 'stopped', 'excluded', 'error'].includes(p.status)) return p.status
  return p.reviewed ? 'high' : p.tier || 'none'
}
const CAT_COLOR: Record<string, string> = { high: 'var(--ok)', medium: 'var(--warn)', low: 'var(--bad)', error: 'var(--bad)', none: 'var(--muted)', rejected: 'var(--muted)' }
const catColor = (k: string) => CAT_COLOR[k] || 'var(--accent)'
const catLabel = (t: (k: string) => string, k: string) => (['high', 'medium', 'low'].includes(k) ? t('tier_' + k) : k === 'none' ? '—' : k === 'rejected' ? t('status_rejected') : t(k))

/** An edit shown on the page image before the page is processed again. rotate: how far the image on screen is turned;
 *  angle: the page's orientation once that is done (what the server was asked for). */
type Preview = { rotate?: number; angle?: number; deskew?: number }

export default function DocumentView() {
  const { id } = useParams()
  const { t } = useT()
  const { user, folders, reload: reloadStore, toast } = useStore()
  const dlg = useDialog()
  const nav = useNavigate()
  const [params] = useSearchParams()
  const q = params.get('q') || ''
  // opened from search results; emptying the search box while here drops ?q= from the address
  const fromSearch = useRef(!!q)
  // where the document lives: its folder in the list, the trash, or the rejected list, with it highlighted
  const showPlace = (opts?: { replace?: boolean }) => doc && nav(doc.trashed_at ? '/trash' : doc.status === 'rejected' ? '/rejected' : doc.folder_id ? `/?folder=${doc.folder_id}` : '/?folder=none', { state: { highlight: doc.id }, ...opts })
  // back to where the document was opened from (list, folder, search, review); opened by direct link -> the list.
  // Opened from a search that has since been cleared: not back to the results, to where the document is.
  const goBack = () => {
    if (fromSearch.current && !q) return showPlace({ replace: true })
    return (window.history.state?.idx ?? 0) > 0 ? nav(-1) : nav('/')
  }
  const [doc, setDoc] = useState<any>(null)
  // opened from a search occurrence: ?page= (1-based), ?tab=, ?focus= (info field or context message)
  const [pageIdx, setPageIdx] = useState(() => Math.max(0, Number(params.get('page') || 1) - 1))
  const [page, setPage] = useState<any>(null)
  const [tab, setTab] = useState<'pipeline' | 'info' | 'text'>(() => (['info', 'text'].includes(params.get('tab') || '') ? params.get('tab') as 'info' | 'text' : 'pipeline'))
  const focus = params.get('focus') || ''
  // the occurrence pressed in the search results: its text and where in it the matched word starts
  const atText = params.get('at') || '', atOff = Number(params.get('ao') || 0)
  const at = useMemo(() => (atText ? { text: atText, off: atOff } : undefined), [atText, atOff])
  const [mode, setMode] = useState<'result' | 'crop' | 'mesh'>('result')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [thFilter, setThFilter] = useState<string | null>(null)
  // filtering by status and the open page left that status (accepted, or re-processed into another one):
  // move on to the first page that still has it. Not while the page is being processed - its status is temporary.
  const curCat = doc?.pages?.[pageIdx] ? pageCat(doc.pages[pageIdx], doc.status) : null
  useEffect(() => {
    if (!thFilter || !doc || !curCat || curCat === thFilter || ['queued', 'processing'].includes(curCat)) return
    const i = doc.pages.findIndex((p: any) => pageCat(p, doc.status) === thFilter)
    if (i >= 0) setPageIdx(i)
  }, [thFilter, curCat, doc])

  // the document and the open page are polled while processing and reloaded on every change anywhere:
  // an answer is dropped when another document / page was opened meanwhile (a late one used to replace it), and an
  // answer exactly like the last one is not applied (no redraw of the whole view, thumbnails included)
  const openDoc = useRef(id)
  openDoc.current = id
  const lastDoc = useRef<string | null>(null)
  // why the document cannot be shown: gone (404), or the first load failed (offline, server down). Only "Loading…"
  // showed, for good, with an English "Not Found" toast
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const loadDoc = useCallback(() => {
    const want = id
    return api(`/api/documents/${want}`, { raw: true }).then((r: Response) => r.text()).then((text) => {
      if (openDoc.current !== want) return
      setLoadErr(null)
      if (text === lastDoc.current) return
      lastDoc.current = text
      setDoc(JSON.parse(text))
    }).catch((e) => {
      if (openDoc.current !== want) return
      if (e.status === 404) { setDoc(null); lastDoc.current = null; setLoadErr('not_found') }
      else setLoadErr(e.detail)  // shown only while there is no document yet; a failed poll is tried again later
    })
  }, [id])
  useEffect(() => { setLoadErr(null); loadDoc() }, [loadDoc])
  // a page number from the address that the document does not have (pages removed since): the last page
  useEffect(() => { if (doc?.pages?.length && pageIdx >= doc.pages.length) setPageIdx(doc.pages.length - 1) }, [doc?.pages?.length, pageIdx])
  // keep the open page's thumbnail in sight (opened at a search occurrence's page, or moved to another page);
  // scrolls only the strip, never the window, and only when the thumbnail is not already fully visible
  const thList = useRef<HTMLDivElement>(null)
  const hasDoc = !!doc
  useEffect(() => {
    const list = thList.current, el = list?.querySelector<HTMLElement>('.th.sel')
    if (!list || !el) return
    const l = list.getBoundingClientRect(), r = el.getBoundingClientRect()
    if (r.top < l.top || r.bottom > l.bottom) list.scrollTop += r.top - l.top - (l.height - r.height) / 2
    if (r.left < l.left || r.right > l.right) list.scrollLeft += r.left - l.left - (l.width - r.width) / 2
  }, [pageIdx, hasDoc, thFilter])
  const pageSummary = doc?.pages?.[pageIdx]
  const openPage = useRef<number | undefined>(undefined)
  openPage.current = pageSummary?.id
  const lastPage = useRef<string | null>(null)
  const loadPage = useCallback(() => {
    const want = pageSummary?.id
    if (want == null) return
    api(`/api/pages/${want}`, { raw: true }).then((r: Response) => r.text()).then((text) => {
      if (openPage.current !== want || text === lastPage.current) return
      lastPage.current = text
      setPage(JSON.parse(text))
    }).catch(() => { /* the next poll / reload tries again */ })
  }, [pageSummary?.id])
  useEffect(() => { setPage(null); lastPage.current = null; setMode('result'); setPreview(null); loadPage() }, [pageSummary?.id])
  // poll while processing
  const busy = page && ['queued', 'processing'].includes(page.status) || doc && ['queued', 'processing'].includes(doc.status)
  useEffect(() => {
    if (!busy) return
    const i = setInterval(() => { if (!document.hidden) { loadPage(); loadDoc() } }, 2500)  // not in a background tab
    return () => clearInterval(i)
  }, [busy, loadPage, loadDoc])
  // the processed image is on screen, turned by `angle`: the preview is over, unless the page was turned further since
  const onShown = useCallback((angle: number) => setPreview((p) => {
    if (p?.angle == null || p.angle === angle) return null
    return { angle: p.angle, rotate: ((p.angle - angle + 540) % 360) - 180 }
  }), [])
  // something changed elsewhere (another tab/user, background processing)
  useEffect(() => {
    const h = () => { loadDoc(); loadPage() }
    window.addEventListener('soroka:reload', h)
    return () => window.removeEventListener('soroka:reload', h)
  }, [loadDoc, loadPage])

  // show the change at once (the server re-indexes the whole text on every change, which takes a moment); on failure reload the real state
  // changes are sent one after another, and the document is read again after the last one: two quick tag edits
  // went side by side (the later could be lost), and the first one's reload put a removed chip back for a moment
  const patchChain = useRef<Promise<unknown>>(Promise.resolve())
  const patchSeq = useRef(0)
  const patch = (body: any) => {
    setDoc((d: any) => d && { ...d, ...(body.tag_ids ? { tags: body.tag_ids } : {}), ...(body.title != null ? { title: body.title } : {}) })
    lastDoc.current = null // what is shown is no longer the last answer: the next one is applied even if unchanged
    const n = ++patchSeq.current, docId = id
    patchChain.current = patchChain.current.then(async () => {
      try { await api(`/api/documents/${docId}`, { method: 'PATCH', body }) } catch (e: any) { toast(e.detail) }
      if (n === patchSeq.current) { loadDoc(); reloadStore() }
    })
  }
  /** Resolves to whether the server took the edit. */
  const edit = async (stage: string, value: any, reset = false): Promise<boolean> => {
    try {
      const r = await api(`/api/pages/${page.id}/edit`, { body: { stage, value, reset } })
      if (r.warnings?.length) toast(t('warnings') + ': ' + r.warnings.join(', '))
      setMode('result'); loadPage(); loadDoc()
      return true
    } catch (e: any) { setPreview(null); toast(e.detail); return false }
  }
  const post = async (url: string, body?: any) => { try { await api(url, { method: 'POST', body }); loadPage(); loadDoc(); reloadStore() } catch (e: any) { toast(e.detail) } }

  if (!doc && loadErr) return (
    <div className="page-error">
      <h3>{loadErr === 'not_found' ? t('doc_not_found') : errText(t, loadErr)}</h3>
      <div className="row">
        {loadErr !== 'not_found' && <button className="primary" onClick={() => loadDoc()}><RefreshCw size={15} /> {t('try_again')}</button>}
        <button onClick={() => nav('/')}><ArrowLeft size={15} /> {t('back_to_documents')}</button>
      </div>
    </div>
  )
  if (!doc) return <div className="page-pad muted">{t('loading')}</div>
  const trashed = !!doc.trashed_at
  // Trash and Rejected are only looked at: compare, info and text, download, restore / rescue, delete for good.
  // No title, tag or page edits there (the server refuses them as well).
  const locked = trashed || doc.status === 'rejected'
  const isAdmin = user.role === 'admin'
  const toTrash = () => {
    // leave at once; the server stops the processing in the background of this page change
    const docId = doc.id
    api('/api/documents/bulk', { body: { ids: [docId], action: 'trash' } })
      .then(() => {
        reloadStore(); window.dispatchEvent(new Event('soroka:reload'))
        toast(t('dropped_to_trash') + ': 1', { label: t('undo'), run: () => {
          api('/api/documents/bulk', { body: { ids: [docId], action: 'restore' } })
            .then(() => { reloadStore(); window.dispatchEvent(new Event('soroka:reload')) }).catch((e) => toast(e.detail))
        } })
      }).catch((e) => toast(e.detail))
    goBack()
  }
  const restore = async () => { try { await api('/api/documents/bulk', { body: { ids: [doc.id], action: 'restore' } }); loadDoc(); reloadStore() } catch (e: any) { toast(e.detail) } }
  const purge = async () => {
    if (!(await dlg.confirm({ title: t('purge') + '?', message: t('confirm_purge'), ok: t('purge'), danger: true }))) return
    api(`/api/documents/${doc.id}`, { method: 'DELETE' })
      .then(() => { reloadStore(); window.dispatchEvent(new Event('soroka:reload')) }).catch((e) => toast(e.detail))
    goBack()
  }
  // rarely used / destructive actions live in the "…" menu
  const more = [
    // never for an infected file: it is not processed again
    ...(!locked && doc.status !== 'infected' ? [{ key: 'reprocess', label: t('reprocess'), icon: <RefreshCw size={14} /> }] : []),
    ...(locked ? [] : [{ key: 'trash', label: t('to_trash'), icon: <Trash2 size={14} />, danger: true }]),
    ...(isAdmin && locked ? [{ key: 'purge', label: t('purge'), icon: <Trash2 size={14} />, danger: true }] : []),
  ]
  const onMore = (k: string) => {
    if (k === 'reprocess') post(`/api/documents/${doc.id}/reprocess`)
    if (k === 'trash') toTrash()
    if (k === 'purge') purge()
  }
  const multi = doc.pages.length > 1
  // the open page's file name (downloads, Alt+drag out of the viewer): the document's, with the page on longer ones
  const pageFileName = multi ? `${doc.file_name} (${t('page').toLowerCase()} ${pageIdx + 1})` : doc.file_name
  // a plain-text file shows its text in the main view: no separate Text tab (a link to it opens Info)
  const plainText = page?.kind === 'text'
  const shownTab = (plainText && tab === 'text') || (locked && tab === 'pipeline') ? 'info' : tab
  const tabs = (locked ? ['info', 'text'] : ['pipeline', 'info', 'text']).filter((k) => !(plainText && k === 'text')) as ('pipeline' | 'info' | 'text')[]
  // page statuses present in this document, in a fixed order, with page counts
  const counts: Record<string, number> = {}
  for (const p of doc.pages) counts[pageCat(p, doc.status)] = (counts[pageCat(p, doc.status)] || 0) + 1
  const cats = CAT_ORDER.filter((k) => counts[k]).map((k) => [k, counts[k]] as const)
  // one status at a time; a status no page has any more falls back to "all"
  const activeCat = thFilter && counts[thFilter] ? thFilter : null
  const pickCat = (k: string | null) => {
    setThFilter(k)
    // the open page is not of this status: go to the first page that is
    if (k && pageCat(doc.pages[pageIdx], doc.status) !== k) setPageIdx(doc.pages.findIndex((p: any) => pageCat(p, doc.status) === k))
  }
  return (
    <div className="doc-view">
      {/* one line: back, show in folders, name (fixed share of the bar), its tags (scroll when they do not fit), actions */}
      <div className="doc-head">
        <div className="dh-row">
          <button className="icon" onClick={goBack} title={t('back')}><ArrowLeft size={18} /></button>
          {!locked && <button className="icon" onClick={() => showPlace()} title={t('show_in_folders') + ': ' + (doc.folder_id ? folderPath(folders, doc.folder_id) : t('no_folder'))}><FolderSearch size={16} /></button>}
          {/* an empty title is not saved: clearing is only to type a new one */}
          {locked ? <TitleShow title={doc.title} /> : <>
            <TitleInput title={doc.title} onSave={(v) => patch({ title: v })} />
            <TagAdder exclude={doc.tags} onAdd={(tid) => patch({ tag_ids: [...doc.tags, tid] })} />
            <TagChips singleLine ids={doc.tags} onRemove={(tid) => patch({ tag_ids: doc.tags.filter((x: number) => x !== tid) })} />
          </>}
          {doc.status === 'rejected' && !trashed && <button className="primary" title={t('rescue')} onClick={() => post(`/api/documents/${doc.id}/rescue`)}><span className="lbl-wide">{t('rescue')}</span><span className="lbl-narrow">{t('rescue_short')}</span></button>}
          {trashed && <button onClick={restore}><ArchiveRestore size={15} /> <span className="lbl-phone-hide">{t('restore')}</span></button>}
          <Menu icon={<Download size={15} />} label={t('download')} align="right" className="dl-btn" title={t('download')}
            items={[...(doc.has_pdf ? [{ key: 'pdf', label: t('processed_pdf') }] : []), { key: 'original', label: t('original') }, { key: 'text', label: t('plain_text') },
              // the page open in the viewer, on its own
              ...(page?.has_image ? [{ key: 'page:image', label: t('this_page_image') + (multi ? ` (${pageIdx + 1})` : '') }] : []),
              ...(page?.has_page_pdf ? [{ key: 'page:pdf', label: t('this_page_pdf') + (multi ? ` (${pageIdx + 1})` : '') }] : [])]}
            onSelect={(k) => {
              if (k.startsWith('page:')) {
                return window.open(`/api/pages/${page.id}/download?kind=${k.slice(5)}&name=${encodeURIComponent(pageFileName)}`, '_blank')
              }
              window.open(`/api/documents/${doc.id}/download?kind=${k}`, '_blank')
            }} />
          {more.length > 0 && <Menu icon={<MoreHorizontal size={16} />} caret={false} align="right" title={t('more_actions')} items={more} onSelect={onMore} />}
        </div>
      </div>
      <div className={'viewer' + (multi ? '' : ' single')}>
        {/* page strip only for documents with several pages */}
        {multi && <div className="thumbs">
          {/* show only pages of one status: "All" or the chosen status again clears it */}
          <div className="th-filter">
            <button className={activeCat ? '' : 'on'} onClick={() => pickCat(null)}>{t('all')} <b>{doc.pages.length}</b></button>
            {cats.map(([k, n]) => (
              <button key={k} className={activeCat === k ? 'on' : ''} style={{ ['--c' as any]: catColor(k) }}
                onClick={() => pickCat(activeCat === k ? null : k)}><span className="dot" />{catLabel(t, k)} <b>{n}</b></button>
            ))}
          </div>
          <div className="th-list" ref={thList}>
            {doc.pages.map((p: any, i: number) => (activeCat && pageCat(p, doc.status) !== activeCat) ? null : (
              <div key={p.id} className={'th' + (i === pageIdx ? ' sel' : '')} onClick={() => setPageIdx(i)} {...pressable(() => setPageIdx(i))} title={`${t('page')} ${i + 1}`}>
                <div className="th-img"><PageThumb pageId={p.id} v={p.thumb_v} status={p.status} /></div>
                <div className="th-foot"><span>{i + 1}</span><TierBadge tier={p.reviewed ? 'high' : p.tier} status={doc.status === 'rejected' ? 'rejected' : p.status} /></div>
              </div>
            ))}
          </div>
        </div>}
        <div className="stage-area">
          {page ? <PageCanvas page={page} fileName={pageFileName} q={q} at={at} mode={mode} original={doc?.status === 'rejected' || (page.status === 'ready' && !page.has_image)} preview={preview} onShown={onShown} edit={(stage: string, v: any, reset?: boolean) => { const done = edit(stage, v, reset); setMode('result'); return done }} onCancelEdit={() => setMode('result')} />
            : <div className="muted stage-msg">{doc.pages.length ? t('loading') : <>{doc.status !== 'error' && <Loader2 size={16} className="spin" />} {doc.status_detail ? procText(t, doc.status_detail) : t('not_ready')}</>}</div>}
        </div>
        <div className="side">
          <div className="tabs">
            {tabs.map((k) => <button key={k} className={shownTab === k ? 'active' : ''} onClick={() => setTab(k)}>{t(k)}</button>)}
          </div>
          {shownTab === 'pipeline' && page && !locked && <PipelinePanel page={page} edit={edit} post={post} setMode={setMode} mode={mode} preview={preview} setPreview={setPreview} />}
          {shownTab === 'info' && <InfoPanel doc={doc} q={q} focus={focus} page={page} pageNo={(doc.pages?.length || 0) > 1 ? pageIdx + 1 : null} />}
          {shownTab === 'text' && page &&<div className="page-pad"><div className="pre">{page.text ? <Marked text={page.text} q={q} scroll at={at} /> : t('no_text')}</div></div>}
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- canvas: result with search hits / crop editor
function norm(s: string) { return s.toLowerCase().replace(/ё/g, 'е') }

// search words as prefixes, a little shortened so that Russian endings match (договор / договора / договору)
function stemsOf(q: string): string[] {
  // OR / ИЛИ / | join words (backend search.py), they are not searched for: every "или" on the page was marked
  const terms = q.split(/\s+/).filter((w) => !w.startsWith('-') && !['OR', 'ИЛИ', '|'].includes(w.toUpperCase())).flatMap((w) => w.split(/[^\p{L}\p{N}]+/u)).map(norm).filter((w) => w.length >= 2)
  return terms.map((w) => (w.length > 5 ? w.slice(0, w.length - 2) : w))
}

/** Where in `text` the search occurrence `at` is (offset of its matched word), or -1. The occurrence comes from the
 *  server with ё -> е and every run of whitespace as one space, so the text is compared in that form. */
function findOccurrence(text: string, at?: { text: string; off: number }): number {
  if (!at?.text) return -1
  let flat = ''
  const raw: number[] = [] // position in `flat` -> position in `text`
  let space = true // also drops leading whitespace
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (/\s/.test(ch)) { if (!space) { flat += ' '; raw.push(i); space = true } continue }
    flat += ch === 'ё' ? 'е' : ch === 'Ё' ? 'Е' : ch
    raw.push(i)
    space = false
  }
  const pos = flat.indexOf(at.text)
  return pos < 0 ? -1 : raw[pos + at.off] ?? -1
}

/** Text with the search words marked. `scroll` brings one into view: the occurrence `at` (the line pressed in the
 *  search results) when it is in this text, otherwise the first match. */
function Marked({ text, q, scroll, at }: { text: string; q: string; scroll?: boolean; at?: { text: string; off: number } }) {
  const ref = useRef<HTMLSpanElement>(null)
  const stems = useMemo(() => stemsOf(q), [q])
  const target = useMemo(() => findOccurrence(text, at), [text, at?.text, at?.off])
  useEffect(() => {
    if (scroll) (ref.current?.querySelector('mark.cur') || ref.current?.querySelector('mark'))?.scrollIntoView({ block: 'center' })
  }, [text, q, scroll, target])
  if (!stems.length && target < 0) return <>{text}</>
  // split keeps the words (odd indexes) and what is between them
  const parts = text.split(/([\p{L}\p{N}]+)/u)
  let pos = 0
  return <span ref={ref}>{parts.map((p, i) => {
    const start = pos
    pos += p.length
    if (!(i % 2)) return p
    const cur = target >= start && target < pos
    return cur || stems.some((s) => norm(p).startsWith(s)) ? <mark key={i} className={cur ? 'cur' : undefined}>{p}</mark> : p
  })}</span>
}

/** The name field: a fixed share of the header bar, the name shortened in the middle ("long-na…me-tail.pdf").
 *  While editing, the field opens over the rest of the bar to its right end (the other controls are dimmed),
 *  and goes back to its small size afterwards. Saved on blur or Enter, Esc puts the old name back; an emptied
 *  name is not saved. */
/** The name, not editable (Trash, Rejected): laid out like TitleInput, with the room the tags would take. */
function TitleShow({ title }: { title: string }) {
  return (
    <span className="title-box ro" title={title}>
      <span className="title-sizer" aria-hidden>{title || ' '}</span>
      <FileName name={title} tail={8} className="title-show" />
    </span>
  )
}

function TitleInput({ title, onSave }: { title: string; onSave: (v: string) => void }) {
  const [v, setV] = useState(title)
  const [width, setWidth] = useState<number | null>(null)
  const box = useRef<HTMLSpanElement>(null)
  useEffect(() => setV(title), [title])
  const save = () => { setWidth(null); const x = v.trim(); if (!x) setV(title); else if (x !== title) onSave(x) }
  const open = () => {
    const b = box.current, row = b?.closest('.dh-row') as HTMLElement | null
    if (!b || !row) return
    const pad = parseFloat(getComputedStyle(row).paddingRight) || 0
    setWidth(row.getBoundingClientRect().right - pad - b.getBoundingClientRect().left)
  }
  return (
    <span ref={box} className={'title-box' + (width ? ' editing' : '')}>
      <input className="title-input" value={v} title={title} onChange={(e) => setV(e.target.value)} onFocus={open} onBlur={save}
        style={width ? { width } : undefined}
        onKeyDown={(e) => {
          if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
          if (e.key === 'Escape') { e.preventDefault(); setV(title); requestAnimationFrame(() => (e.target as HTMLInputElement).blur()) }
        }} />
      {/* invisible copy of the name: makes the box as wide as the name (up to its 20% cap) */}
      <span className="title-sizer" aria-hidden>{v || title || ' '}</span>
      {/* shown over the field while not editing: the field's own text can only be cut at the end */}
      {!width && <FileName name={v || title} tail={8} className="title-show" />}
    </span>
  )
}

/** The OCR words laid invisibly over the page image at their places, so the text can be selected by dragging over
 *  the image and copied (or dragged out). Each word is stretched to the width of its box; copying rebuilds the lines
 *  and paragraphs from the OCR, not from where the browser thinks the absolutely placed words break. */
function TextLayer({ structure }: { structure: { width: number; height: number; words: any[] } }) {
  const ref = useRef<HTMLDivElement>(null)
  const W = structure.width, H = structure.height
  const words = useMemo(() => structure.words.filter((w: any) => w.text && w.box?.[2] > 0 && w.box?.[3] > 0), [structure])
  // fit every word to its box width: font metrics differ from the scanned type
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const fit = () => {
      const sx = el.getBoundingClientRect().width / W
      const spans = Array.from(el.querySelectorAll<HTMLElement>('span'))
      // all writes, then all reads, then all writes: one layout pass instead of one per word
      spans.forEach((s) => { s.style.transform = '' })
      const natural = spans.map((s) => s.getBoundingClientRect().width)
      spans.forEach((s, i) => { if (natural[i]) s.style.transform = `scaleX(${(Number(s.dataset.w) * sx) / natural[i]})` })
    }
    fit()
    const ro = new ResizeObserver(fit)
    ro.observe(el)
    return () => ro.disconnect()
  }, [words, W])
  const spansOf = () => Array.from(ref.current?.querySelectorAll<HTMLElement>('span') || [])
  // words, in page order, joined as the OCR laid them out: spaces in a line, line breaks, blank lines between paragraphs
  const join = (parts: { s: HTMLElement; txt: string }[]) => {
    let out = '', last: string[] | null = null
    for (const { s, txt } of parts) {
      const key = [s.dataset.b!, s.dataset.p!, s.dataset.l!]
      if (last) out += key[0] !== last[0] || key[1] !== last[1] ? '\n\n' : key[2] !== last[2] ? '\n' : ' '
      out += txt
      last = key
    }
    return out
  }
  // the words the drag selection touches (the first and last may be selected only in part)
  const selectedParts = () => {
    const sel = window.getSelection()
    if (!sel || !sel.rangeCount || sel.isCollapsed) return []
    const r = sel.getRangeAt(0)
    return spansOf().filter((s) => sel.containsNode(s, true)).map((s) => {
      let txt = s.textContent || ''
      if (s.contains(r.endContainer)) txt = txt.slice(0, r.endOffset)
      if (s.contains(r.startContainer)) txt = txt.slice(r.startOffset)
      return { s, txt }
    }).filter((p) => p.txt)
  }

  // Ctrl/Cmd+click picks words one by one (the browser keeps only one selection range, so these are kept here)
  const [picked, setPicked] = useState<Set<number>>(new Set())
  useEffect(() => setPicked(new Set()), [words])
  const onMouseDown = (e: React.MouseEvent) => {
    if (!(e.ctrlKey || e.metaKey) || e.button !== 0) { if (e.button === 0 && picked.size) setPicked(new Set()); return }
    const span = (e.target as HTMLElement).closest<HTMLElement>('.text-layer span')
    if (!span) return
    e.preventDefault() // no new drag selection; the click only adds / removes the word
    const all = spansOf()
    const next = new Set(picked)
    // what was drag-selected so far joins the picked words
    selectedParts().forEach((p) => next.add(all.indexOf(p.s)))
    window.getSelection()?.removeAllRanges()
    const i = all.indexOf(span)
    next.has(i) ? next.delete(i) : next.add(i)
    setPicked(next)
  }
  // copying picked words: there is no browser selection then, so the copy event comes to the document, not here
  useEffect(() => {
    if (!picked.size) return
    const all = spansOf()
    const onCopy = (e: ClipboardEvent) => {
      if (!window.getSelection()?.isCollapsed) return // something else is selected (here or anywhere): that is copied
      e.clipboardData?.setData('text/plain', join([...picked].sort((a, b) => a - b).map((i) => ({ s: all[i], txt: all[i].textContent || '' }))))
      e.preventDefault()
    }
    // Esc first drops the picked words (marked handled, so the same press does not also end a search)
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { e.preventDefault(); setPicked(new Set()) } }
    // a press anywhere else on the screen drops the picked words, like it drops a selection
    const onDown = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setPicked(new Set()) }
    document.addEventListener('copy', onCopy)
    document.addEventListener('keydown', onKey)
    document.addEventListener('mousedown', onDown)
    return () => { document.removeEventListener('copy', onCopy); document.removeEventListener('keydown', onKey); document.removeEventListener('mousedown', onDown) }
  }, [picked])
  const onCopy = (e: React.ClipboardEvent) => {
    const parts = selectedParts()
    if (!parts.length) return
    e.clipboardData.setData('text/plain', join(parts))
    e.preventDefault()
  }
  return (
    <div ref={ref} className="text-layer" onCopy={onCopy} onMouseDown={onMouseDown}>
      {words.map((w: any, i: number) => (
        <span key={i} className={picked.has(i) ? 'picked' : undefined} data-w={w.box[2]} data-b={w.block} data-p={w.par} data-l={w.line}
          style={{ left: `${(w.box[0] / W) * 100}%`, top: `${(w.box[1] / H) * 100}%`, fontSize: `${(w.box[3] / H) * 100}cqh` }}>{w.text}</span>
      ))}
    </div>
  )
}

/** original: show the page only as it came in (rejected documents: the photo as a whole is what was judged, not a
 *  crop of it) */
/** Whether Alt (Option on a Mac) is held. With it held, the page image takes the pointer instead of the text layer
 *  over it, so the page can be dragged into another tab or app (a WhatsApp Web chat, a mail, the desktop): the
 *  browser hands over the full-size picture when an image is dragged. Without Alt, dragging selects text as before. */
function useAltHeld(): boolean {
  const [on, setOn] = useState(false)
  useEffect(() => {
    const key = (down: boolean) => (e: KeyboardEvent) => {
      if (e.key !== 'Alt') return
      e.preventDefault() // Alt on its own would move the focus to the browser's menu on Windows
      setOn(down)
    }
    const kd = key(true), ku = key(false)
    const move = (e: PointerEvent) => setOn(e.altKey) // also right when Alt was pressed in another window
    const off = () => setOn(false)
    document.addEventListener('keydown', kd)
    document.addEventListener('keyup', ku)
    document.addEventListener('pointermove', move, { passive: true })
    window.addEventListener('blur', off)
    return () => {
      document.removeEventListener('keydown', kd)
      document.removeEventListener('keyup', ku)
      document.removeEventListener('pointermove', move)
      window.removeEventListener('blur', off)
    }
  }, [])
  return on
}

function PageCanvas({ page, fileName, q, at, mode, preview, onShown, edit, onCancelEdit, original }: { page: any; fileName: string; q: string; at?: { text: string; off: number }; mode: string; preview: Preview | null; onShown: (angle: number) => void; edit: (stage: string, v: any, reset?: boolean) => Promise<boolean>; onCancelEdit: () => void; original?: boolean }) {
  const { t } = useT()
  const [structure, setStructure] = useState<any>(null)
  const [holding, setComparing] = useState(false)
  const comparing = holding || (!!original && !!page.original_url)
  // the original is fetched once Compare is about to be used (pointer over it, pressed, focused), not with every
  // page shown: hidden but loaded, it was most of what a phone downloaded per page (4.2 of 5 MB for a photo)
  const [wantOriginal, setWantOriginal] = useState(false)
  useEffect(() => setWantOriginal(false), [page.id])
  const loadOriginal = () => setWantOriginal(true)
  const altHeld = useAltHeld()
  const zoom = usePageZoom(page.id)
  const shownImg = useRef<HTMLImageElement | null>(null)
  const imgRef = useCallback((el: HTMLImageElement | null) => { shownImg.current = el; zoom.img(el) }, [zoom.img])
  // the image on screen: a newly processed one replaces it only once it is loaded, together with the end of the
  // preview (ended before, the old image turned back for a moment)
  // with the file name: what the browser names the file when the page is dragged out (Alt+drag), else "render-….jpg"
  const pageImg: string | null = page.has_image ? `${page.render_url}&name=${encodeURIComponent(fileName)}` : null
  const [shownUrl, setShownUrl] = useState(pageImg)
  // a crop just applied: the page cropped here at once (an approximation, see cropPreview), shown until the page has
  // been processed again, as a turn is. cropWait: still waiting for that (a preview drawn after it is thrown away)
  const [cropShot, setCropShotState] = useState<string | null>(null)
  const cropWait = useRef(false)
  const setCropShot = useCallback((url: string | null) => setCropShotState((old) => { if (old && old !== url) URL.revokeObjectURL(old); return url }), [])
  useEffect(() => { cropWait.current = false; setCropShot(null) }, [page.id])
  const applyCrop = (v: any) => {
    cropWait.current = true
    const forPage = page.id
    import('../components/PageEditors').then((m) => m.cropPreview(page.original_url, v, page.recipe?.orientation?.angle || 0)).then((url) => {
      if (url && cropWait.current && forPage === page.id) setCropShot(url); else if (url) URL.revokeObjectURL(url)
    }, () => {})
    edit('crop', v).then((ok) => { if (!ok) { cropWait.current = false; setCropShot(null) } })
  }
  const src = cropShot ?? shownUrl ?? pageImg
  useEffect(() => {
    if (['queued', 'processing'].includes(page.status)) return
    const show = () => { setShownUrl(pageImg); onShown(page.recipe?.orientation?.angle || 0); cropWait.current = false; setCropShot(null) }
    if (!pageImg || !shownUrl || pageImg === shownUrl) return show()
    let off = false
    const next = new Image()
    next.src = pageImg
    const done = () => { if (!off) show() }
    next.decode().then(done, done)
    return () => { off = true }
  }, [page.id, page.status, page.updated_at, pageImg])
  useEffect(() => {
    setStructure(null)
    // the OCR words: for the selectable text layer, and with a search for marking the matches
    if (page.status === 'ready') api(`/api/pages/${page.id}/structure`).then(setStructure).catch(() => {})
  }, [page.id, page.updated_at])
  const hits = useMemo(() => {
    if (!structure || !q) return []
    const stems = stemsOf(q)
    // an OCR word may carry punctuation or be several search words in one ("IMG_1234.jpg"): try every piece of it
    return structure.words.filter((w: any) => norm(w.text).split(/[^\p{L}\p{N}]+/u).some((x) => x && stems.some((s) => x.startsWith(s))))
  }, [structure, q])

  if (page.status === 'error') return <div className="card err" style={{ maxWidth: 600 }}><b>{t('page_error')}</b><pre className="small" style={{ whiteSpace: 'pre-wrap' }}>{procText(t, page.error || '')}</pre></div>
  if (mode === 'crop' && page.original_url) return <Suspense fallback={null}><CropEditor page={page} onApply={applyCrop} onCancel={onCancelEdit} /></Suspense>
  if (mode === 'mesh' && page.flatten_source_url) return <Suspense fallback={null}><MeshEditor page={page} onApply={(mesh) => edit('dewarp', { mesh })}
    onReset={() => edit('dewarp', { mesh: null })} onCancel={onCancelEdit} /></Suspense>
  // a plain-text file: its text as it is, no page image
  if (page.kind === 'text' && page.status === 'ready') return (
    <div className="canvas-col"><div className="plain-text pre">{page.text ? <Marked text={page.text} q={q} scroll at={at} /> : t('no_text')}</div></div>
  )
  if (!page.has_image && page.status !== 'ready') return <div className="muted stage-msg">
    {page.status === 'queued' ? <><Clock size={16} /> {t('page_queued')}</> : <><Loader2 size={16} className="spin" /> {t('not_ready')}</>}</div>
  // a quarter turn previewed: the page takes the place and the size its processed image will have (.pagewrap), and
  // the image on screen is turned and scaled into it, so nothing moves when the new one replaces it
  const im = shownImg.current
  let tf = preview && !comparing && !cropShot ? `rotate(${(preview.rotate || 0) - (preview.deskew || 0)}deg)` : undefined
  let place: React.CSSProperties = {}, turned: React.CSSProperties = {}
  if (tf && Math.abs(preview?.rotate || 0) % 180 === 90 && im?.naturalWidth && im.offsetWidth) {
    const w = im.offsetWidth, h = im.offsetHeight
    const room = im.closest('.canvas-col')?.clientWidth || Infinity, tall = parseFloat(getComputedStyle(im).maxHeight) || Infinity
    const s = zoom.scale ?? Math.min(1, room / im.naturalHeight, tall / im.naturalWidth)
    const W = im.naturalHeight * s, H = im.naturalWidth * s
    place = { width: W, height: H, maxWidth: 'none' }
    turned = { width: w, maxWidth: 'none', left: (W - w) / 2, marginBottom: H - h } // the margin: no more to scroll (zoomed) than there will be
    tf = `translateY(${(H - h) / 2}px) ${tf} scale(${W / h})`
  }
  // hold "Original" to see the unmodified page in place of the result
  const hold = (on: boolean) => (e: React.PointerEvent) => { e.preventDefault(); setComparing(on) }
  return (
    <div className="canvas-col">
    <div ref={zoom.box} className={'zoom-box' + (zoom.scale ? ' zoomed' : '')} onDoubleClick={zoom.onDoubleClick}>
    <div className="pagewrap" style={place}>
    {/* a new element for a new image: its turn (or none) is there at once, not animated from the old image's */}
    <div key={src} className={'imgwrap' + (altHeld ? ' alt-drag' : '')} style={{ ...turned, transform: tf, transition: 'transform .15s' }}>
      {/* once fetched, both images stay loaded, so switching back and forth is instant */}
      <img ref={imgRef} key={'r' + page.id} src={src ?? undefined} decoding="sync" alt="" onLoad={zoom.measure} style={{ ...zoom.imgStyle, ...(comparing ? { display: 'none' } : {}) }} />
      {page.original_url && (wantOriginal || comparing) && <img key={'o' + page.id} src={page.original_url} alt="" style={{ ...zoom.imgStyle, ...(comparing ? {} : { display: 'none' }) }} />}
      {!comparing && src === pageImg && structure && hits.length > 0 && (
        <svg viewBox={`0 0 ${structure.width} ${structure.height}`} preserveAspectRatio="none">
          {hits.map((w: any, i: number) => <rect key={i} className="hl" x={w.box[0] - 2} y={w.box[1] - 2} width={w.box[2] + 4} height={w.box[3] + 4} rx={3} />)}
        </svg>
      )}
      {!comparing && src === pageImg && structure?.words?.length > 0 && structure.width > 0 && <TextLayer structure={structure} />}
    </div>
      {/* outside the turned part: stays upright in the corner */}
      {page.status === 'processing' && <div className="canvas-busy"><Loader2 size={14} className="spin" /> {t('processing')}</div>}
      {page.status === 'queued' && <div className="canvas-busy"><Clock size={14} /> {t('page_queued')}</div>}
      {['stopped', 'excluded'].includes(page.status) && <div className="canvas-busy">{t(page.status)}</div>}
    </div>
    </div>
      <div className="canvas-tools">
      <div className="seg zoom-ctl">
        <button title={t('zoom_out')} disabled={!zoom.scale} onClick={() => zoom.step(-1)}><ZoomOut size={15} /></button>
        <button className="zoom-pct" title={zoom.scale ? t('zoom_fit') : t('zoom_100')} onClick={zoom.toggle}>{zoom.scale ? `${Math.round(zoom.scale * 100)}%` : t('zoom_fit_short')}</button>
        <button title={t('zoom_in')} disabled={(zoom.scale ?? 0) >= ZOOM_MAX} onClick={() => zoom.step(1)}><ZoomIn size={15} /></button>
      </div>
      {page.original_url && !original && (
        <button className={'compare-btn' + (comparing ? ' active' : '')} title={t('compare_hint')}
          onPointerEnter={loadOriginal} onFocus={loadOriginal}
          onPointerDown={(e) => { e.currentTarget.setPointerCapture?.(e.pointerId); hold(true)(e) }} onPointerUp={hold(false)}
          onPointerCancel={hold(false)} onLostPointerCapture={() => setComparing(false)} onContextMenu={(e) => e.preventDefault()}
          onKeyDown={(e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); setComparing(true) } }}
          onKeyUp={() => setComparing(false)} onBlur={() => setComparing(false)}>
          <Layers2 size={15} /> {t('compare')}
        </button>
      )}
      </div>
    </div>
  )
}

const ZOOM_MAX = 4 // 400% of the page image's own pixels
const ZOOM_STEPS = [0.5, 0.75, 1, 1.5, 2, 3, 4]

/** Zoom of the page image (an A4 page was shown at about a third of its size: small print could not be read).
 *  scale: page pixels per image pixel, null = fit to the space (the default for every page). Buttons, Ctrl+wheel and
 *  pinch on a touch screen zoom, around the pointer / the fingers; a double click or the % button switches between
 *  fit and 100%. Zoomed, the page scrolls in its own box (one finger or the wheel moves it). The text layer, the
 *  search marks and the editors' overlays are laid over the image in its own proportions, so they follow. */
function usePageZoom(pageId: number) {
  const [scale, setScale] = useState<number | null>(null)
  // the elements as state: they are replaced when the view switches to an editor and back, and the listeners and
  // the size observer must follow
  const [boxEl, setBoxEl] = useState<HTMLDivElement | null>(null)
  const [imgEl, setImgEl] = useState<HTMLImageElement | null>(null)
  const box = useRef<HTMLDivElement | null>(null), img = useRef<HTMLImageElement | null>(null)
  box.current = boxEl; img.current = imgEl
  const fit = useRef(1) // the scale "fit" amounts to, measured while fitted
  const anchor = useRef<{ x: number; y: number; cx: number; cy: number } | null>(null) // keep this point in place
  const cur = useRef(scale)
  cur.current = scale
  useEffect(() => setScale(null), [pageId])
  const measure = useCallback(() => {
    const el = img.current
    if (el?.naturalWidth && cur.current === null && el.clientWidth) fit.current = el.clientWidth / el.naturalWidth
  }, [])
  useEffect(() => {
    if (!imgEl) return
    const ro = new ResizeObserver(measure)
    ro.observe(imgEl)
    return () => ro.disconnect()
  }, [measure, imgEl])
  /** zoom to `s` keeping the point at (cx, cy) of the box (default: its centre) where it is */
  const zoomTo = useCallback((s: number, cx?: number, cy?: number) => {
    const b = box.current, el = img.current
    if (!b || !el?.naturalWidth) return
    const now = cur.current ?? fit.current
    const next = Math.min(ZOOM_MAX, s)
    const r = b.getBoundingClientRect()
    const px = cx ?? r.width / 2, py = cy ?? r.height / 2
    // the point under (px, py) in image pixels, before the change
    const ir = el.getBoundingClientRect()
    anchor.current = { x: (r.left + px - ir.left) / now, y: (r.top + py - ir.top) / now, cx: px, cy: py }
    setScale(next <= fit.current * 1.02 ? null : next)
  }, [])
  useLayoutEffect(() => {
    const a = anchor.current, b = box.current, el = img.current
    anchor.current = null
    if (!a || !b || !el) return
    const s = scale ?? fit.current
    const r = b.getBoundingClientRect(), ir = el.getBoundingClientRect()
    // where that point is now, relative to the box: scrolled back under the pointer
    b.scrollLeft += ir.left + a.x * s - (r.left + a.cx)
    b.scrollTop += ir.top + a.y * s - (r.top + a.cy)
  }, [scale])
  const step = (dir: 1 | -1) => {
    const now = cur.current ?? fit.current
    const next = dir > 0 ? ZOOM_STEPS.find((z) => z > now * 1.01) ?? ZOOM_MAX : [...ZOOM_STEPS].reverse().find((z) => z < now * 0.99) ?? fit.current
    zoomTo(Math.max(next, dir < 0 ? 0 : fit.current))
  }
  const toggle = () => zoomTo(cur.current === null ? Math.max(1, fit.current * 2) : fit.current)
  const onDoubleClick = (e: React.MouseEvent) => {
    if ((e.target as HTMLElement).closest('.text-layer span, button')) return // a word: double click selects it
    const r = box.current!.getBoundingClientRect()
    zoomTo(cur.current === null ? Math.max(1, fit.current * 2) : fit.current, e.clientX - r.left, e.clientY - r.top)
  }
  // Ctrl+wheel (and a trackpad pinch, which the browser sends as one) and two-finger pinch: listeners that may cancel
  // the browser's own zoom of the whole page
  useEffect(() => {
    const b = boxEl
    if (!b) return
    const wheel = (e: WheelEvent) => {
      if (!e.ctrlKey) return
      e.preventDefault()
      const r = b.getBoundingClientRect()
      zoomTo((cur.current ?? fit.current) * Math.exp(-e.deltaY / 300), e.clientX - r.left, e.clientY - r.top)
    }
    let pinch: { d: number; s: number } | null = null
    const dist = (t: TouchList) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY)
    const start = (e: TouchEvent) => { if (e.touches.length === 2) pinch = { d: dist(e.touches), s: cur.current ?? fit.current } }
    const move = (e: TouchEvent) => {
      if (!pinch || e.touches.length !== 2) return
      e.preventDefault()
      const r = b.getBoundingClientRect()
      const mx = (e.touches[0].clientX + e.touches[1].clientX) / 2 - r.left, my = (e.touches[0].clientY + e.touches[1].clientY) / 2 - r.top
      zoomTo(pinch.s * dist(e.touches) / pinch.d, mx, my)
    }
    const end = (e: TouchEvent) => { if (e.touches.length < 2) pinch = null }
    b.addEventListener('wheel', wheel, { passive: false })
    b.addEventListener('touchstart', start, { passive: true })
    b.addEventListener('touchmove', move, { passive: false })
    b.addEventListener('touchend', end)
    b.addEventListener('touchcancel', end)
    return () => {
      b.removeEventListener('wheel', wheel); b.removeEventListener('touchstart', start); b.removeEventListener('touchmove', move)
      b.removeEventListener('touchend', end); b.removeEventListener('touchcancel', end)
    }
  }, [zoomTo, boxEl])
  const natural = imgEl?.naturalWidth || 0
  const imgStyle: React.CSSProperties = scale && natural ? { width: Math.round(natural * scale), maxWidth: 'none', maxHeight: 'none' } : {}
  return { scale, box: setBoxEl, img: setImgEl, measure, step, toggle, onDoubleClick, imgStyle }
}

// ---------------------------------------------------------------- pipeline panel
function PipelinePanel({ page, edit, post, setMode, mode, preview, setPreview }: any) {
  const { t } = useT()
  const [open, setOpen] = useState<string | null>(null)
  const st = page.stages_detail || {}
  const rec = page.recipe
  const isImage = page.kind === 'image'
  const hist = page.history || []
  const curIdx = hist.findIndex((h: any) => h.current)
  const steps = historySteps(hist)
  const curStep = steps.findIndex((g) => curIdx >= g.from && curIdx <= g.to)
  const goto = (i: number) => post(`/api/pages/${page.id}/recipe/goto`, { version: hist[i].version })
  // one user action is one step: the edit and the automatic re-run it caused (see historySteps). Undo goes to the end
  // of the step before, redo to the end of this step (a step stopped half-way) or of the next one
  const undoTo = curStep > 0 ? steps[curStep - 1].to : -1
  const redoTo = curStep < 0 ? -1 : curIdx < steps[curStep].to ? steps[curStep].to : curStep < steps.length - 1 ? steps[curStep + 1].to : -1
  const busy = ['queued', 'processing'].includes(page.status)
  const listedWorst = worstTier(...TOOL_STAGES.map((s) => (st[s]?.status === 'skipped' ? null : st[s]?.tier)), st.consistency?.tier) ?? 'high'
  const hiddenWhy = !page.reviewed && page.tier in TIER_RANK && TIER_RANK[page.tier] < TIER_RANK[listedWorst]
    ? INFO_STAGES.filter((s) => st[s]?.tier === page.tier).flatMap((s) => {
      const why = stageWhy(t, s, st[s])
      return why.length ? why.map((w) => `${t('stage_' + s)}: ${w}`) : [`${t('stage_' + s)}: ${t('tier_' + page.tier)}`]
    }) : []
  // a plain-text file goes through none of the steps: say so instead of listing them all as skipped
  if (page.kind === 'text') {
    const enc = st.ocr?.info?.encoding
    return <div className="page-pad"><Why skip lines={[t('plain_text_note') + (enc ? ` ${t('encoding')}: ${enc.toUpperCase()}.` : '')]} /></div>
  }
  return (
    <div>
      <div className="row pipe-head">
        <TierBadge tier={page.reviewed ? 'high' : page.tier} status={page.status} />
        {page.reviewed && <span className="small muted icon-text"><Check size={13} /> {t('reviewed')}</span>}
        <span className="spacer" />
        <button title={t('undo')} disabled={busy || undoTo < 0} onClick={() => goto(undoTo)}><Undo2 size={15} /></button>
        <button title={t('redo')} disabled={busy || redoTo < 0} onClick={() => goto(redoTo)}><Redo2 size={15} /></button>
        {isImage && <button title={t('reset_auto')} disabled={busy} onClick={() => post(`/api/pages/${page.id}/reset`)}><RotateCcw size={15} /> {t('auto')}</button>}
        {!page.reviewed && <button title={t('mark_reviewed')} disabled={busy} onClick={() => post(`/api/pages/${page.id}/review`, { action: 'accept' })}><CheckCheck size={15} /> {t('accept')}</button>}
      </div>
      {/* the page is marked by a step that has no row here (photo quality, layout): its reason under the badge, it was
          only in the Info tab while every step below showed a tick */}
      {hiddenWhy.length > 0 && <div className="page-pad hidden-why"><Why lines={hiddenWhy} /></div>}
      {TOOL_STAGES.map((s) => {
        const d = st[s] || {}
        const manual = rec?.[s]?.manual
        // OCR carries the consistency check: its header shows the worse of the two
        const cons = s === 'ocr' && st.consistency?.status === 'done' ? st.consistency : null
        return (
          <div className="stage" key={s}>
            <div className="stage-h" onClick={() => setOpen(open === s ? null : s)} {...pressable(() => setOpen(open === s ? null : s))} aria-expanded={open === s}>
              <span className="n">{t('stage_' + s)}</span>
              {manual && <span className="chip">{t('manual')}</span>}
              <StageBadge skipped={d.status === 'skipped'} tier={worstTier(d.tier, cons?.tier)} />
            </div>
            {open === s && (
              <div className="stage-b">
                <Why lines={[...stageWhy(t, s, d), ...(cons ? stageWhy(t, 'consistency', cons) : [])]} />
                <Why skip lines={skipWhy(t, s, d, !!manual, st.crop?.info?.page_mask?.reason === 'scan')} />
                {isImage && <StageEditor stage={s} page={page} rec={rec} edit={edit} setMode={setMode} mode={mode} preview={preview} setPreview={setPreview} />}
                {cons && <div className="row small"><span className="muted">{t('stage_consistency')}</span><StageBadge tier={cons.tier} /></div>}
                <TechDetails method={d.method} info={d.info} more={cons ? [{ method: cons.method, info: cons.info }] : []} />
                {manual && <button className="link" style={{ alignSelf: 'flex-start' }} onClick={() => edit(s, null, true)}>{t('reset_auto')}</button>}
              </div>
            )}
          </div>
        )
      })}
      <div className="page-pad">
        <h3>{t('history')}</h3>
        {steps.map((g, i) => ({ g, i })).reverse().map(({ g, i }) => {
          const cur = i === curStep
          return (
            <div key={hist[g.from].id} className="small row" style={{ padding: '2px 0' }}>
              <span style={{ fontWeight: cur ? 700 : 400 }}>{historyLabel(t, hist[g.from].note, i)}</span><span className="spacer" />
              <span className="muted">{fmtDate(hist[g.from].created_at, true)}</span>
              {/* the current step keeps an invisible restore button, so all timestamps line up */}
              <button className="link" style={cur ? { visibility: 'hidden' } : undefined} disabled={cur} tabIndex={cur ? -1 : undefined} aria-hidden={cur || undefined}
                onClick={() => goto(g.to)} title={t('restore')}><History size={14} /></button>
            </div>
          )
        })}
      </div>
    </div>
  )
}

/** The page's recipe versions as the user's steps. An edit (or a reset) is followed by the automatic re-run of the
 *  stages after it, which stores its result as an "auto" version: the two are one step. Undo going back one version
 *  landed on the edit itself, so a rotation could never be undone. A run of its own (processed again) is a step. */
function historySteps(hist: { note: string }[]): { from: number; to: number }[] {
  const out: { from: number; to: number }[] = []
  hist.forEach((h, i) => {
    if (i > 0 && h.note === 'auto' && hist[i - 1].note !== 'auto') out[out.length - 1].to = i
    else out.push({ from: i, to: i })
  })
  return out
}

function historyLabel(t: (k: string) => string, note: string, i: number): string {
  const [kind, stage] = note.split(':')
  if (kind === 'edit' || kind === 'reset') return t('hist_' + kind) + ': ' + t('stage_' + stage)
  const own = t('hist_' + kind)
  return own !== 'hist_' + kind ? own : i === 0 ? t('hist_initial') : note
}

/** How a step decided (its method and the numbers it went by), for whoever wants to dig: closed by default. Names
 *  like docclass_v1_ocr and model_prob in the middle of the Russian page meant nothing to the family. */
function TechDetails({ method, info, more = [] }: { method?: string; info: any; more?: { method?: string; info: any }[] }) {
  const { t } = useT()
  const parts = [{ method, info }, ...more].filter((x) => x.method || hasSignals(x.info))
  if (!parts.length) return null
  return (
    <details className="tech small">
      <summary className="muted">{t('tech_details')}</summary>
      {parts.map((x, i) => <Fragment key={i}>{x.method && <div className="muted">{x.method}</div>}<Signals info={x.info} /></Fragment>)}
    </details>
  )
}

const signalEntries = (info: any) => Object.entries(info || {}).filter(([k, v]) => k !== 'candidates' && k !== 'scores' && k !== 'passes' && (typeof v !== 'object' || v === null || Array.isArray(v)))
const hasSignals = (info: any) => signalEntries(info).length > 0

function Signals({ info }: { info: any }) {
  if (!info) return null
  const entries = signalEntries(info)
  if (!entries.length) return null
  return (
    <div className="kv">
      {entries.map(([k, v]) => [<span key={k + 'k'}>{k}</span>, <span key={k + 'v'}>{Array.isArray(v) ? v.join(', ') : String(v)}</span>])}
    </div>
  )
}

function StageEditor({ stage, page, rec, edit, setMode, mode, preview, setPreview }: any) {
  const { t } = useT()
  const [deskew, setDeskew] = useState<number>(rec.deskew.angle)
  const [cl, setCl] = useState({ mode: rec.cleanup.mode || 'gray', strength: rec.cleanup.strength ?? 1 })
  const [ocrLangs, setOcrLangs] = useState<string>(rec.ocr.langs || 'rus+eng')
  useEffect(() => {
    setDeskew(rec.deskew.angle); setCl({ mode: rec.cleanup.mode || 'gray', strength: rec.cleanup.strength ?? 1 }); setOcrLangs(rec.ocr.langs || 'rus+eng')
  }, [page.recipe_version])
  const { toast } = useStore()
  const [finding, setFinding] = useState(false)
  // no outline yet (a scan, or none was sure enough): MobileSAM is run on the page now (temporary, to try it out)
  const findOutline = async () => {
    setFinding(true)
    try {
      const r = await api(`/api/pages/${page.id}/outline`, { method: 'POST' })
      await edit('crop', { polygon: r.polygon })
    } catch (e: any) { toast(e.detail) } finally { setFinding(false) }
  }
  // the angle asked for last: a second press may come before the page read again tells the first one's
  const angle = (preview as Preview | null)?.angle ?? (rec.orientation.angle || 0)
  // the page shown turns at once (a preview); the page is processed again meanwhile and its new image replaces it
  const rotate = (by: number) => {
    const to = (angle + by + 360) % 360
    setPreview((p: Preview | null) => ({ ...p, rotate: (p?.rotate || 0) + by, angle: to }))
    edit('orientation', { angle: to })
  }
  switch (stage) {
    case 'acceptance':
      return (
        <div className="row">
          <button className={rec.acceptance.value === 'document' ? 'active' : ''} onClick={() => edit('acceptance', { value: 'document' })}>{t('is_document')}</button>
          <button className={rec.acceptance.value === 'non_document' ? 'active' : ''} onClick={() => edit('acceptance', { value: 'non_document' })}>{t('not_document')}</button>
        </div>
      )
    case 'crop': {
      const cm = rec.crop.mode === 'none' ? 'none' : rec.crop.mode === 'mask' ? 'mask' : 'quad'
      const hasOutline = !!rec.crop.polygon
      return (
        <div className="col" style={{ gap: 8 }}>
          <div className="seg wrap">
            <button className={cm === 'quad' ? 'active' : ''} onClick={() => cm !== 'quad' && edit('crop', { mode: 'quad' })}>{t('crop_corners')}</button>
            <button className={cm === 'mask' ? 'active' : ''} disabled={finding} title={hasOutline ? undefined : t('find_outline_hint')}
              onClick={() => { if (!hasOutline) findOutline(); else if (cm !== 'mask') edit('crop', { mode: 'mask' }) }}>{t(finding ? 'finding_outline' : 'crop_outline')}</button>
            <button className={cm === 'none' ? 'active' : ''} onClick={() => cm !== 'none' && edit('crop', { mode: 'none' })}>{t('crop_none')}</button>
          </div>
          <div className="row"><button className={mode === 'crop' ? 'active' : ''} onClick={() => setMode(mode === 'crop' ? 'result' : 'crop')}><Crop size={15} /> {t('edit_crop')}</button></div>
        </div>
      )
    }
    case 'orientation':
      return (
        <div className="row">
          <button onClick={() => rotate(-90)}><RotateCcw size={15} /> 90°</button>
          <button onClick={() => rotate(90)}><RotateCw size={15} /> 90°</button>
          <button onClick={() => rotate(180)}>180°</button>
          <span className="small muted">{angle}°</span>
        </div>
      )
    case 'dewarp': {
      const dw = rec.dewarp
      const m = dw.model || 'none'
      // choosing a model drops a hand-edited mesh (the new model proposes its own)
      const setModel = (v: string) => edit('dewarp', { model: v === 'none' ? null : v, mesh: null })
      return (
        <div className="col" style={{ gap: 8 }}>
          <div className="row"><span className="small muted" style={{ minWidth: 90 }}>{t('flatten_model')}</span>
            <div className="seg wrap">
              {['none', 'low', 'high'].map((v) => <button key={v} className={m === v && !(v === 'none' && dw.mesh_edited) ? 'active' : ''} onClick={() => (m !== v || dw.mesh_edited) && setModel(v)}>{t('flatten_' + v)}</button>)}
            </div></div>
          <div className="row"><span className="small muted" style={{ minWidth: 90 }} title={t('shading_hint')}>{t('shading')}</span>
            <div className="seg">
              <button className={dw.shading ? 'active' : ''} title={t('shading_hint')} onClick={() => !dw.shading && edit('dewarp', { shading: true })}>{t('shading_on')}</button>
              <button className={!dw.shading ? 'active' : ''} onClick={() => dw.shading && edit('dewarp', { shading: false })}>{t('shading_off')}</button>
            </div></div>
          <div className="row">
            <button className={mode === 'mesh' ? 'active' : ''} onClick={() => setMode(mode === 'mesh' ? 'result' : 'mesh')}><Grid3x3 size={15} /> {t('edit_mesh')}</button>
            {dw.mesh_edited && <span className="small muted">{t('mesh_state_edited')}</span>}
          </div>
        </div>
      )
    }
    case 'deskew':
      return (
        <div className="col">
          <div className="row"><input type="range" min={-10} max={10} step={0.1} value={deskew} style={{ flex: 1 }}
            onChange={(e) => { const v = Number(e.target.value); setDeskew(v); setPreview((p: Preview | null) => ({ ...p, deskew: v - rec.deskew.angle })) }} />
            <span className="small" style={{ width: 44 }}>{deskew.toFixed(1)}°</span></div>
          <div className="row"><button onClick={() => { setDeskew(rec.deskew.angle); setPreview((p: Preview | null) => (p?.angle != null ? { ...p, deskew: 0 } : null)) }}>{t('cancel')}</button><button className="primary" onClick={() => edit('deskew', { angle: deskew })}>{t('apply')}</button></div>
        </div>
      )
    case 'cleanup':
      return (
        <div className="col">
          <div className="seg">
            {(['color', 'gray', 'bw'] as const).map((m) => <button key={m} className={cl.mode === m ? 'active' : ''} onClick={() => setCl({ ...cl, mode: m })}>{t(m + '_mode')}</button>)}
          </div>
          <div className="row"><span className="small muted">{t('strength')}</span>
            <input type="range" min={0} max={1} step={0.05} value={cl.strength} style={{ flex: 1 }} onChange={(e) => setCl({ ...cl, strength: Number(e.target.value) })} />
            <span className="small" style={{ width: 44 }}>{Math.round(cl.strength * 100)}%</span></div>
          <button className="primary" style={{ alignSelf: 'flex-start' }} onClick={() => edit('cleanup', cl)}>{t('apply')}</button>
        </div>
      )
    case 'ocr':
      return (
        <div className="row">
          <Select value={ocrLangs} onChange={setOcrLangs} options={[{ value: 'rus+eng', label: 'RU + EN' }, { value: 'rus', label: 'RU' }, { value: 'eng', label: 'EN' },
            { value: 'ell+eng', label: 'EL + EN' }, { value: 'ell', label: 'EL' }, { value: 'rus+ell+eng', label: 'RU + EL + EN' }]} />
          <button onClick={() => edit('ocr', { langs: ocrLangs })}><RefreshCw size={15} /> {t('rerun')}</button>
        </div>
      )
    default:
      return null
  }
}

// ---------------------------------------------------------------- info panel: source metadata & context
// where the document itself sits among its context messages: earlier ones above, later ones below
function CtxHere() {
  const { t } = useT()
  return <div className="ctx-here"><span className="icon-text"><ArrowUp size={11} />{t('ctx_before')}</span><span>{t('ctx_this_doc')}</span><span className="icon-text">{t('ctx_after')}<ArrowDown size={11} /></span></div>
}

/** Why a step got "check" / "needs review", in plain words (keys why_*; {n} filled in). Empty when it is OK or
 *  was skipped. Mirrors how the backend pipeline (pipeline/runner.py, cv.py) assigns the tiers. */
function stageWhy(t: (k: string) => string, s: string, d: any): string[] {
  if (!d || d.status !== 'done' || !d.tier || d.tier === 'high') return []
  const i = d.info || {}
  const w = (k: string, n?: number | string) => t('why_' + k).replace('{n}', String(n ?? ''))
  const pct = (x: any) => Math.round(Number(x) * 100)
  switch (s) {
    case 'quality':
      return (i.flags || []).map((f: string) => w(f, Math.min(i.width || 0, i.height || 0)))
    case 'acceptance':
      // the document classifier (pipeline/docclass.py); OCR text only settles the cases it is unsure of
      if (d.method === 'docclass_v1' || d.method === 'docclass_v1_ocr') {
        if (d.tier === 'medium' && i.real_words != null) return [w('accept_by_text', i.real_words)]
        return [w('accept_model_unsure', pct(i.model_prob ?? 0))]
      }
      if (d.method === 'heuristic_v2_ocr') {
        if (d.tier === 'medium') return [w('accept_by_look', i.real_words)]
        return [i.real_words <= 2 ? w('accept_unreadable') : w('accept_few_words', i.real_words)]
      }
      return [w('accept_unsure')]
    case 'crop':
      if (i.reason === 'no_text_in_first_choice') return [w('crop_retry')]
      // a high score that still isn't "OK" means another outline came close
      return [i.score >= 0.75 ? w('crop_ambiguous') : w('crop_unclear')]
    case 'dewarp':
      return [w('dewarp_curved')]
    case 'orientation':
      if (i.reopened) return [w('orient_reopened')]
      // the orientation models (pipeline/docorient.py): low only when they contradict each other
      if (d.method === 'docorient_v1') return [i.conflict ? w('orient_models_disagree') : w('orient_unsure')]
      if (d.method === 'tesseract_osd') return [i.agree === false ? w('orient_disagree') : w('orient_weak')]
      if (d.method === 'ocr_4_rotations') {
        if ((i.best_score ?? 1) < 0.05) return [w('orient_no_text')]
        return [d.tier === 'medium' ? w('orient_guess') : w('orient_close')]
      }
      return []
    case 'deskew':
      return [i.reason === 'empty' ? w('deskew_empty') : w('deskew_weak')]
    case 'ocr':
      if (!i.n_words) return [w('ocr_none')]
      // low confidence, but the document classifier is sure (runner.py DOC_SURE): not sent to review
      if (i.doc_sure && i.mean_conf < 60) return [w('ocr_doc_sure', Math.round(i.mean_conf))]
      return [d.tier === 'low' ? w('ocr_low', Math.round(i.mean_conf)) : w('ocr_medium', Math.round(i.mean_conf))]
    case 'consistency':
      return [i.reopened_orientation ? w('cons_reopened') : w('cons_garbled', pct(i.valid_ratio))]
    default:
      return []
  }
}

/** Why a step was skipped (keys skip_*); `manual` = the step's recipe was set by hand. */
/** `scan`: the page is a scan (the crop step found the page fills the frame). */
function skipWhy(t: (k: string) => string, s: string, d: any, manual: boolean, scan = false): string[] {
  // a page whose text came from the file: OCR read only its pictures (says so, so the checkmark is not taken for
  // the whole page having been recognised)
  if (s === 'ocr' && d?.status === 'done' && d.method === 'pdf_text_layer+image_ocr') {
    const i = d.info || {}
    return [i.images_with_text ? t('ocr_from_file_pics').replace('{m}', String(i.images)).replace('{n}', String(i.images_with_text))
      : t('ocr_from_file_no_pic_text').replace('{n}', String(i.images))]
  }
  if (!d || d.status !== 'skipped') return []
  const i = d.info || {}
  if (i.reason === 'born_digital_page') return [t('skip_born_digital')]
  if (i.reason === 'text_from_file') return [t(i.images_read_already ? 'skip_scan_text_layer' : 'skip_text_from_file')]
  if (i.reason === 'plain_text_file') return [t('skip_plain_text')]
  if (s === 'layout' && i.reason === 'phase2') return [t('skip_layout_pdf')]
  if (s === 'dewarp') {
    // the curvature is still measured when flattening is off. Not heeded on a scan: a scanned page is flat, and
    // handwriting across a form's dotted lines read as curved lines
    const curved = !scan && d.tier && d.tier !== 'high'
    if (manual) return curved ? [t('skip_dewarp_manual'), t('skip_dewarp_curved')] : [t('skip_dewarp_manual')]
    if (scan) return [t('skip_dewarp_scan')]
    return [t(curved ? 'skip_dewarp_auto_curved' : 'skip_dewarp_auto')]
  }
  return []
}

function Why({ lines, skip }: { lines: string[]; skip?: boolean }) {
  if (!lines.length) return null
  return <div className={'stage-why' + (skip ? ' skip' : '')}>{lines.map((l, n) => <div key={n} className="icon-text">
    {skip && n === 0 ? <Info size={14} /> : <AlertTriangle size={14} />}<span>{l}</span></div>)}</div>
}

/** A pipeline step's result: "skipped" and "OK" are quiet (grey text / double check), only problems get a coloured badge. */
function StageBadge({ tier, skipped }: { tier?: string | null; skipped?: boolean }) {
  const { t } = useT()
  if (skipped) return <span className="small muted">{t('skipped')}</span>
  if (tier === 'high') return <span className="small muted icon-text" title={t('tier_high')}><CheckCheck size={14} /></span>
  return <TierBadge tier={tier || null} />
}

/** The automatic, read-only pipeline steps of the current page (what they found, no controls). */
function AutoStages({ page, pageNo }: { page: any; pageNo: number | null }) {
  const { t } = useT()
  const [open, setOpen] = useState<string | null>(null)
  const st = page?.stages_detail || {}
  if (!page) return null
  return (
    <div>
      <label>{t('auto_steps')}{pageNo ? ` · ${t('page').toLowerCase()} ${pageNo}` : ''}</label>
      {INFO_STAGES.map((s) => {
        const d = st[s] || {}
        return (
          <div className="stage" key={s}>
            <div className="stage-h" onClick={() => setOpen(open === s ? null : s)} {...pressable(() => setOpen(open === s ? null : s))} aria-expanded={open === s}>
              <span className="n">{t('stage_' + s)}</span>
              <StageBadge skipped={d.status === 'skipped'} tier={d.tier} />
            </div>
            {open === s && (
              <div className="stage-b">
                <Why lines={stageWhy(t, s, d)} />
                <Why skip lines={skipWhy(t, s, d, false, st.crop?.info?.page_mask?.reason === 'scan')} />
                <TechDetails method={d.method} info={d.info} />
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}

/** "ru,en" -> "русский, английский" */
function langNames(t: (k: string) => string, codes: string): string {
  return codes.split(/[,+ ]+/).filter(Boolean).map((c) => { const n = t('langname_' + c); return n === 'langname_' + c ? c : n }).join(', ')
}

function InfoPanel({ doc, q = '', focus = '', page, pageNo = null }: { doc: any; q?: string; focus?: string; page?: any; pageNo?: number | null }) {
  const { t } = useT()
  const ev = doc.event
  // the field or message a search occurrence pointed to: marked and scrolled into view
  const box = useRef<HTMLDivElement>(null)
  useEffect(() => { box.current?.querySelector('.focus')?.scrollIntoView({ block: 'center' }) }, [focus, doc.id])
  const fc = (k: string) => (focus === k ? ' focus' : '')
  return (
    <div className="page-pad col" ref={box}>
      <div className="kv">
        <span>{t('source')}</span><span>{t('source_' + doc.source)}</span>
        <span>{t('uploaded')}</span><span>{fmtDate(doc.received_at, true)}</span>
        <span>{t('modified')}</span><span>{fmtDate(doc.updated_at, true)}</span>
        <span>{t('status')}</span><span>{t(doc.status === 'rejected' ? 'status_rejected' : doc.status)}{doc.status_detail && doc.status !== 'ready' && <span className="muted small"> · {procText(t, doc.status_detail)}</span>}</span>
        {doc.language && <><span>{t('languages')}</span><span>{langNames(t, doc.language)}</span></>}
        {doc.rejected && <><span>{t('expires')}</span><span>{fmtDate(doc.rejected.expires_at, true)} ({t('reject_' + doc.rejected.reason)})</span></>}
        {ev?.chat_name && <><span>{t('chat')}</span><span className={fc('chat')}><Marked text={ev.chat_name} q={q} /></span></>}
        {(ev?.sender_name || ev?.sender_phone || ev?.sender_email) && <><span>{t('sender')}</span><span className={fc('sender')}><Marked text={[ev.sender_name, ev.sender_phone, ev.sender_username, ev.sender_email].filter(Boolean).join(' · ')} q={q} /></span></>}
        {ev?.sent_at && <><span>{t('sent_at')}</span><span>{fmtDate(ev.sent_at, true)}</span></>}
        {ev?.forwarded && <><span>{t('forwarded')}</span><span><Check size={13} /></span></>}
        {ev?.forced && <><span>{t('forced')}</span><span>{ev.force_reason}</span></>}
        {ev?.extra?.subject && <><span>{t('email_subject')}</span><span>{ev.extra.subject}</span></>}
        {ev?.extra?.from && <><span>{t('email_from')}</span><span>{ev.extra.from}</span></>}
        {ev?.extra?.import_path && <><span>{t('import_path')}</span><span>{ev.extra.import_path}</span></>}
      </div>
      {ev?.caption && <div><label>{t('caption')}</label><div className={'ctx-msg' + fc('caption')}><Marked text={ev.caption} q={q} /></div></div>}
      {ev?.reply_to?.text && <div><label>{t('reply_to')}</label><div className={'ctx-msg' + fc('reply')}><Marked text={ev.reply_to.text} q={q} /></div></div>}
      {ev?.context?.length > 0 && (
        <div className="col" style={{ gap: 4 }}>
          <label>{t('context')}</label>
          {/* focus refers to the message's place in the stored list, so keep it through the sort by time */}
          {/* a quiet divider shows where the document itself was sent: messages before it above, after it below */}
          {ev.context.map((c: any, i: number) => ({ c, i })).sort((a: any, b: any) => (a.c.time || '').localeCompare(b.c.time || '')).map(({ c, i }: any, n: number, all: any[]) => (
            <Fragment key={i}>
              {c.position === 'after' && all[n - 1]?.c.position !== 'after' && <CtxHere />}
              <div className={'ctx-msg' + fc('context:' + i)}>
                <div className="who"><Marked text={String(c.sender_name || c.sender || '')} q={q} /> · {fmtDate(c.time, true)}</div><Marked text={String(c.text || '')} q={q} />
              </div>
            </Fragment>
          ))}
          {ev.context.every((c: any) => c.position !== 'after') && <CtxHere />}
        </div>
      )}
      {ev?.extra?.body && <div><label>{t('email_body')}</label><div className="pre">{ev.extra.body}</div></div>}
      <div>
        <label>{t('files_label')}</label>
        {doc.files.map((f: any) => (
          <div key={f.id} className="small row">
            <a href={`/api/files/${f.id}`}>{f.filename}</a><span className="muted">{fmtBytes(f.size, t)}</span>
            {f.has_rendition && <a href={`/api/files/${f.id}?rendition=true&inline=true`} target="_blank">PDF</a>}
          </div>
        ))}
      </div>
      {doc.versions.length > 1 && <div><label>{t('versions')}</label>{doc.versions.map((v: any) => <div key={v.id} className="small">v{v.number} · {v.pages} {t('pages').toLowerCase()} {v.note && v.note !== 'ingest' ? ` · ${v.note}` : ''} {v.current && <Check size={12} />}</div>)}</div>}
      {page?.kind !== 'text' && <AutoStages page={page} pageNo={pageNo} />}
    </div>
  )
}
