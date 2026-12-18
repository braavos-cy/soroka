import { useEffect, useRef, useState } from 'react'
import { api, setReauthHandler } from '../api'
import { errText, useT } from '../i18n'
import { TextInput } from './ui'

export function ReauthModal() {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const [pw, setPw] = useState('')
  const [code, setCode] = useState('')
  const [err, setErr] = useState('')
  const resolver = useRef<((ok: boolean) => void) | null>(null)
  // requests that need a re-authentication while the dialog is open wait for the same answer (a second one used to
  // replace the first one's resolver, and the first request never finished)
  const pending = useRef<Promise<boolean> | null>(null)
  useEffect(() => {
    setReauthHandler(() => pending.current ??= new Promise<boolean>((res) => { resolver.current = res; setOpen(true); setErr('') }))
  }, [])
  const finish = (ok: boolean) => { setOpen(false); setPw(''); setCode(''); pending.current = null; resolver.current?.(ok); resolver.current = null }
  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    try { await api('/api/auth/reauth', { body: { password: pw, code } }); finish(true) } catch (e: any) { setErr(errText(t, e.detail)) }
  }
  if (!open) return null
  return (
    <Modal onClose={() => finish(false)}>
      <form onSubmit={submit} className="col">
        <h2>{t('reauth_title')}</h2>
        <div className="muted">{t('reauth_text')}</div>
        <label>{t('password')}</label>
        <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoFocus autoComplete="current-password" />
        <label>{t('totp_code')}</label>
        <TextInput value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" />
        {err && <div className="err">{err}</div>}
        <div className="row"><span className="spacer" /><button type="button" onClick={() => finish(false)}>{t('cancel')}</button><button className="primary">{t('confirm')}</button></div>
      </form>
    </Modal>
  )
}

// the dialogs open now, the last opened last: Esc closes only that one. Each one closed on the same Esc, so a delete
// confirmation took the Tag manager under it along (and an upload dialog with its own question)
const openModals: object[] = []

export function Modal({ children, onClose, wide, small }: { children: React.ReactNode; onClose: () => void; wide?: boolean; small?: boolean }) {
  const close = useRef(onClose)
  close.current = onClose
  useEffect(() => {
    const me = {}
    openModals.push(me)
    const h = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || openModals[openModals.length - 1] !== me) return
      e.preventDefault()
      close.current()
    }
    window.addEventListener('keydown', h)
    return () => { window.removeEventListener('keydown', h); openModals.splice(openModals.indexOf(me), 1) }
  }, [])
  return (
    <div className="modal-bg" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={'modal' + (wide ? ' wide' : '') + (small ? ' small' : '')} role="dialog" aria-modal="true">{children}</div>
    </div>
  )
}

/** QR code as a vector image: sharp at any size (a bitmap scaled to a non-integer module size scans badly),
 *  with the 4-module quiet zone scanners expect; never wider than its container. */
export function QR({ value, size = 220, level = 'M' }: { value: string; size?: number; level?: 'L' | 'M' | 'Q' | 'H' }) {
  const [src, setSrc] = useState('')
  useEffect(() => {
    let live = true
    // the QR library is only needed while 2FA is being set up: loaded then
    import('qrcode').then(({ default: QRCode }) => QRCode.toString(value, { type: 'svg', margin: 4, errorCorrectionLevel: level })
      .then((svg: string) => { if (live) setSrc('data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg)) })
      .catch(() => { if (live) setSrc('') })).catch(() => { if (live) setSrc('') })
    return () => { live = false }
  }, [value, level])
  return src ? <div className="qr" style={{ width: size }}><img src={src} alt="QR" /></div> : null
}
