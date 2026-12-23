import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api'
import { plural, useT } from '../i18n'
import { useStore } from '../store'
import { FileName, fmtDate, TierBadge } from '../components/Pickers'
import { pressable, useDialog } from '../components/ui'
import { AlertTriangle, Check, FileX, PenSquare } from 'lucide-react'
import { cropLabel, cropOptions } from '../components/cropOptions'
import { stageWhy } from '../components/stageWhy'

type Item = { page_id: number; document_id: number; title: string; tier: string; page_no: number; received_at: string; flagged: { stage: string; tier: string; method: string }[]; thumb_v: string | null }
const LIMIT = 100 // pages asked for at once (the server's default); "100+" when there are more

export default function ReviewPage() {
  const { t, lang } = useT()
  const { reload, toast } = useStore()
  const nav = useNavigate()
  const dlg = useDialog()
  const [items, setItems] = useState<Item[]>([])
  const [idx, setIdx] = useState(0)
  const [medium, setMedium] = useState(false)
  const [detail, setDetail] = useState<any>(null)
  // the crop option clicked: only highlighted; Accept applies it
  const [picked, setPicked] = useState<string | null>(null)
  const load = useCallback(() => api<Item[]>(`/api/review?include_medium=${medium}&limit=${LIMIT}`).then((r) => { setItems(r); setIdx((i) => Math.min(i, Math.max(0, r.length - 1))) }).catch((e) => toast(e.detail)), [medium])
  useEffect(() => { load() }, [load])
  useEffect(() => { window.addEventListener('soroka:reload', load); return () => window.removeEventListener('soroka:reload', load) }, [load])
  const cur = items[idx]
  useEffect(() => { setDetail(null); setPicked(null); if (cur) api(`/api/pages/${cur.page_id}`).then(setDetail).catch((e) => toast(e.detail)) }, [cur?.page_id])

  const opts = detail ? cropOptions(detail.stages_detail, detail.width, detail.height) : []
  // why the page is here: the reason of every step marked on it
  const why = cur && detail ? cur.flagged.flatMap((f) => stageWhy(t, f.stage, detail.stages_detail?.[f.stage]).map((l) => `${t('stage_' + f.stage)}: ${l}`)) : []
  const act = useCallback(async (kind: 'accept' | 'non_document' | 'open') => {
    if (!cur) return
    if (kind === 'open') return nav(`/doc/${cur.document_id}?page=${cur.page_no || 1}`)  // the page under review
    // one press sent the page (a one-page document: the document) to Rejected, deleted there by itself after some days
    if (kind === 'non_document' && !(await dlg.confirm({ title: t('non_document_q'), message: t('non_document_msg'), ok: t('not_document'), danger: true }))) return
    try {
      const crop = picked ? opts.find((o) => o.key === picked) : undefined
      if (kind === 'accept' && crop) await api(`/api/pages/${cur.page_id}/edit`, { body: { stage: 'crop', value: { quad: crop.quad } } })
      else if (kind === 'accept') await api(`/api/pages/${cur.page_id}/review`, { body: { action: 'accept' } })
      if (kind === 'non_document') await api(`/api/pages/${cur.page_id}/edit`, { body: { stage: 'acceptance', value: { value: 'non_document' } } })
      setItems((xs) => xs.filter((x) => x.page_id !== cur.page_id))
      if (kind === 'non_document') toast(t('marked_non_document'))
      reload()
    } catch (e: any) { toast(e.detail) }
  }, [cur, picked, detail])
  return (
    <div className="review-page">
      <div className="toolbar">
        <h2 style={{ margin: 0 }}>{t('review_queue')}</h2>
        <span className="muted">{items.length >= LIMIT ? plural(t, lang, items.length, 'pl_pages').replace(' ', '+ ') : plural(t, lang, items.length, 'pl_pages')}</span>
        <span className="spacer" />
        <label className="inline"><input type="checkbox" checked={medium} onChange={(e) => setMedium(e.target.checked)} />{t('include_medium')}</label>
      </div>
      {items.length === 0 && <div className="page-pad muted">{t('queue_empty')}</div>}
      {items.length > 0 && <div className="review-grid">
        <div className="review-list">
          {items.map((it, i) => (
            <div key={it.page_id} className={'item' + (i === idx ? ' sel' : '')} onClick={() => setIdx(i)} {...pressable(() => setIdx(i))}>
              {/* versioned like every other thumbnail: a page edited and back in the queue showed its old picture (cached a day) */}
              <img loading="lazy" src={`/api/pages/${it.page_id}/image?variant=thumb&v=${it.thumb_v || ''}`} alt="" />
              <div className="col" style={{ gap: 4, minWidth: 0 }}>
                <FileName name={it.title} className="strong" />
                <span className="small muted">{t('page')} {it.page_no} · {fmtDate(it.received_at)}</span>
                <span className="row" style={{ gap: 4 }}>{it.flagged.map((f) => <span key={f.stage} className="chip">{t('stage_' + f.stage)} <TierBadge tier={f.tier} /></span>)}</span>
              </div>
            </div>
          ))}
        </div>
        {cur && detail && (
          <div className="card col review-card">
            <div className="row review-nav">
              <FileName name={cur.title} className="strong" />
            </div>
            <div className="row review-actions">
              <button className="primary" onClick={() => act('accept')}><Check size={15} /> {t('accept')}</button>
              <button onClick={() => act('open')}><PenSquare size={15} /> {t('open_editor')}</button>
              <button className="danger" onClick={() => act('non_document')}><FileX size={15} /> {t('not_document')}</button>
            </div>
            {why.length > 0 && <div className="stage-why">{why.map((l) => <div key={l} className="icon-text"><AlertTriangle size={14} /><span>{l}</span></div>)}</div>}
            {opts.length > 1 && detail.original_url ? (
              <>
                <div className="small muted">{t('candidates')} — {t('stage_crop')}</div>
                <div style={{ display: 'grid', gridTemplateColumns: `repeat(${Math.min(3, opts.length)}, 1fr)`, gap: 8 }}>
                  {opts.slice(0, 3).map((c) => (
                    <div key={c.key} className={'col crop-pick' + (picked === c.key ? ' sel' : '')} onClick={() => setPicked(picked === c.key ? null : c.key)} {...pressable(() => setPicked(picked === c.key ? null : c.key))}>
                      <div className="imgwrap"><img src={detail.original_url} alt="" style={{ maxHeight: 360 }} />
                        <svg viewBox={`0 0 ${detail.width} ${detail.height}`} preserveAspectRatio="none">
                          <polygon points={c.quad.map((p: number[]) => p.join(',')).join(' ')} fill="rgba(47,111,237,.15)" stroke="#2f6fed" strokeWidth={detail.width / 150} />
                        </svg></div>
                      <span className="small">{cropLabel(c, t)}</span>
                    </div>
                  ))}
                </div>
              </>
            ) : null}
            <div className="small muted">{t('view_result')}</div>
            <div className="imgwrap" style={{ alignSelf: 'flex-start' }}><img src={detail.render_url} alt="" style={{ maxHeight: 520 }} /></div>
          </div>
        )}
      </div>}
    </div>
  )
}
