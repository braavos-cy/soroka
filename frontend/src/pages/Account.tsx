import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { LogOut, Settings } from 'lucide-react'
import { api } from '../api'
import { useT } from '../i18n'
import { useStore } from '../store'
import { ChangePassword, RecoveryCodes, TotpSetup } from './Login'
import { Modal } from '../components/Reauth'
import { TextInput, useDialog } from '../components/ui'
import { fmtDate } from '../components/Pickers'

export default function AccountPage() {
  const { t, lang, setLang } = useT()
  const { user, toast, updateUser } = useStore()
  const dlg = useDialog()
  const [sessions, setSessions] = useState<any[]>([])
  const [devices, setDevices] = useState<any[]>([])
  const [tokens, setTokens] = useState<any[]>([])
  const [newToken, setNewToken] = useState<string | null>(null)
  const [codes, setCodes] = useState<string[] | null>(null)
  const [setup, setSetup] = useState<any>(null)
  const [code, setCode] = useState('')
  const load = () => {
    api('/api/auth/sessions').then(setSessions).catch((e) => toast(e.detail))
    api('/api/auth/devices').then(setDevices).catch((e) => toast(e.detail))
    api('/api/auth/tokens').then(setTokens).catch((e) => toast(e.detail))
  }
  const revoke = async (url: string) => { try { await api(url, { method: 'DELETE' }); load() } catch (e: any) { toast(e.detail) } }
  useEffect(() => { load() }, [])
  const createToken = async () => {
    const name = await dlg.prompt({ title: t('create_token'), label: t('name'), placeholder: t('token_name_hint'), ok: t('create_token') })
    if (!name) return
    try {
      const r = await api('/api/auth/tokens', { body: { name, scopes: ['ingest'] } })
      setNewToken(r.token); load()
    } catch (e: any) { toast(e.detail) }
  }
  // new codes make the old ones (printed, saved) stop working: asked first
  const newCodes = async () => {
    if (!(await dlg.confirm({ title: t('regenerate_codes_q'), message: t('regenerate_codes_msg'), ok: t('regenerate_codes'), danger: true }))) return
    try { setCodes((await api('/api/auth/recovery-codes', { method: 'POST' })).recovery_codes) } catch (e: any) { toast(e.detail) }
  }
  const revokeToken = async (tk: any) => {
    if (!(await dlg.confirm({ title: t('revoke_token_q').replace('{name}', tk.name), message: t('revoke_token_msg'), ok: t('revoke'), danger: true }))) return
    revoke(`/api/auth/tokens/${tk.id}`)
  }
  const startSetup = async () => { try { setSetup(await api('/api/auth/totp/setup', { method: 'POST' })) } catch (e: any) { toast(e.detail) } }
  const finishSetup = async () => { try { const r = await api('/api/auth/totp/enable', { body: { code } }); setSetup(null); setCode(''); setCodes(r.recovery_codes); load() } catch (e: any) { toast(e.detail) } }
  // sessions card spans both rows; keep it at least as tall as the first row (language / 2FA)
  const row1 = useRef<HTMLDivElement>(null)
  const [row1H, setRow1H] = useState(0)
  useEffect(() => {
    const el = row1.current
    if (!el) return
    const ro = new ResizeObserver(() => setRow1H(el.getBoundingClientRect().height))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return (
    <div className="page-pad">
      <div className="account-head">
        <div className="acc-who">
          <h1>{user.name || user.email}</h1>
          <div className="muted">{user.name ? user.email + ' · ' : ''}{t('role_' + user.role)}</div>
        </div>
        {/* on phones the admin section is not in the tab bar */}
        {user.role === 'admin' && <Link to="/admin" className="btn-like acc-admin"><Settings size={15} /> {t('admin')}</Link>}
        <button onClick={async () => { await api('/api/auth/logout', { method: 'POST' }).catch(() => {}); location.assign('/') }}><LogOut size={15} /> {t('logout')}</button>
      </div>
      <div className="account-grid">
          <div className="card col acc-lang" ref={row1}>
            <h3>{t('preferences')}</h3>
            <label>{t('language')}</label>
            <div className="seg" style={{ alignSelf: 'flex-start' }}><button className={lang === 'ru' ? 'active' : ''} onClick={() => setLang('ru')}>Русский</button><button className={lang === 'en' ? 'active' : ''} onClick={() => setLang('en')}>English</button></div>
            <label className="inline toggle-row">
              <input type="checkbox" className="switch" checked={!!user.include_subfolders}
                onChange={async (e) => { const v = e.target.checked; updateUser({ include_subfolders: v }); try { await api('/api/auth/prefs', { body: { include_subfolders: v } }) } catch (err: any) { updateUser({ include_subfolders: !v }); toast(err.detail) } }} />
              <span>{t('pref_include_subfolders')}<span className="small muted block">{t('pref_include_subfolders_hint')}</span></span>
            </label>
          </div>
          <div className="card col acc-pw">
            <ChangePassword email={user.email} onDone={() => toast(t('saved'))} />
          </div>
          <div className="card col acc-2fa">
            <h3>{t('two_factor')}: {user.totp_enabled ? t('enabled') : t('two_factor_off')}</h3>
            <div className="row">
              <button onClick={startSetup}>{t('reconfigure_2fa')}</button>
              <button onClick={newCodes}>{t('regenerate_codes')}</button>
            </div>
          </div>
          <div className="card acc-tokens">
            <div className="row"><h3 style={{ margin: 0 }}>{t('api_tokens')}</h3><span className="spacer" /><button onClick={createToken}>{t('create_token')}</button></div>
            {newToken && <div className="col" style={{ margin: '10px 0' }}><span className="small">{t('token_once')}</span><code style={{ wordBreak: 'break-all' }}>{newToken}</code></div>}
            <table className="list"><tbody>
              {tokens.map((tk) => (
                <tr key={tk.id} style={{ opacity: tk.revoked_at ? 0.4 : 1 }}><td>{tk.name}<div className="small muted">{tk.prefix}… · {tk.scopes.join(',')} · {fmtDate(tk.last_used_at, true)}</div></td>
                  <td>{!tk.revoked_at && <button className="link" onClick={() => revokeToken(tk)}>{t('revoke')}</button>}</td></tr>
              ))}
            </tbody></table>
          </div>
          <div className="card acc-sessions" style={{ minHeight: row1H || undefined }}>
            <h3>{t('sessions')}</h3>
            <table className="list"><tbody>
              {sessions.map((s) => (
                <tr key={s.id}><td className="small" title={s.user_agent}>{s.family && !s.family.startsWith('other') ? s.family : (s.user_agent || '—').slice(0, 60)}
                  <div className="muted">{[s.ip, fmtDate(s.last_seen_at, true)].filter(Boolean).join(' · ')}</div></td>
                  <td>{s.current ? <span className="chip">{t('current')}</span> : <button className="link" onClick={() => revoke(`/api/auth/sessions/${s.id}`)}>{t('revoke')}</button>}</td></tr>
              ))}
            </tbody></table>
            {user.totp_enabled && <>
            <div className="row" style={{ marginTop: 16 }}><h3 style={{ margin: 0 }}>{t('trusted_devices')}</h3><span className="spacer" />
              {devices.length > 0 && <button className="link" onClick={() => revoke('/api/auth/devices')}>{t('forget_all')}</button>}</div>
            <div className="small muted">{devices.length ? t('trusted_devices_hint') : t('no_trusted_devices')}</div>
            <table className="list"><tbody>
              {devices.map((d) => (
                <tr key={d.id}><td className="small" title={d.user_agent}>{d.family}{d.current && <> <span className="chip">{t('current')}</span></>}
                  <div className="muted">{[d.ip, fmtDate(d.last_login_at, true), `${t('trusted_until')} ${fmtDate(d.trusted_until)}`].filter(Boolean).join(' · ')}</div></td>
                  <td><button className="link" onClick={() => revoke(`/api/auth/devices/${d.id}`)}>{t('forget')}</button></td></tr>
              ))}
            </tbody></table>
            </>}
          </div>
      </div>
      {setup && (
        <Modal onClose={() => setSetup(null)}>
          <h2>{t('setup_2fa')}</h2>
          <TotpSetup setup={setup} />
          <label>{t('totp_code')}</label>
          <TextInput value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" />
          <div className="row" style={{ marginTop: 12 }}><span className="spacer" /><button className="primary" onClick={finishSetup}>{t('verify')}</button></div>
        </Modal>
      )}
      {codes && <Modal onClose={() => setCodes(null)}><RecoveryCodes codes={codes} onDone={() => setCodes(null)} /></Modal>}
    </div>
  )
}
