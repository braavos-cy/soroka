// Files received from WhatsApp are written here (a directory in the session volume) before they are sent to the
// core, and deleted once the core has taken them (2xx) or refused them for good (409: chat not registered, type not
// supported, ...). A core that cannot be reached (every deploy restarts it) or answers 5xx is tried again, soon at
// first, then every 10 minutes; what is left when the connector stops is sent after its next start. Files used to
// be dropped on the first error, and nobody noticed.
// Only the core is ever contacted from here: nothing is sent to any chat.
import fs from 'node:fs'
import path from 'node:path'

export const BACKOFF_MS = [2000, 5000, 15000, 60000, 180000, 600000]

// a refusal that sending again would not change. Not 401 (the token is being changed), 408 and 429.
export function isFinal(status) {
  return status >= 400 && status < 500 && ![401, 408, 429].includes(status)
}

export class Spool {
  // send(entry, buf) -> core's answer, throws an Error with .status (none: not reached);
  // done(entry, answer) is called once the core has taken a file
  constructor(dir, { send, done = () => {}, log }) {
    this.dir = dir
    this.send = send
    this.done = done
    this.log = log
    this.retry = new Map() // name -> { attempts, nextAt }
    this.sending = new Set()
    this.busy = false
    this.seq = 0
    fs.mkdirSync(dir, { recursive: true })
  }

  file(name, ext) { return path.join(this.dir, name + ext) }

  // the file first, then its entry (renamed into place: an entry is never half written)
  add(entry, buf) {
    const name = `${Date.now()}-${String(this.seq++ % 10000).padStart(4, '0')}` // nothing from the message in names
    fs.writeFileSync(this.file(name, '.bin'), buf)
    fs.writeFileSync(this.file(name, '.json.tmp'), JSON.stringify(entry))
    fs.renameSync(this.file(name, '.json.tmp'), this.file(name, '.json'))
    return name
  }

  pending() {
    return fs.readdirSync(this.dir).filter(f => f.endsWith('.json')).map(f => f.slice(0, -5)).sort()
  }

  // at start-up: pieces left by a stop between writing a file and its entry, or between deleting them
  cleanup() {
    for (const f of fs.readdirSync(this.dir)) {
      const orphanBin = f.endsWith('.bin') && !fs.existsSync(this.file(f.slice(0, -4), '.json'))
      if (orphanBin || f.endsWith('.json.tmp')) fs.rmSync(this.file(f, ''), { force: true })
    }
  }

  remove(name) {
    this.retry.delete(name)
    fs.rmSync(this.file(name, '.json'), { force: true })
    fs.rmSync(this.file(name, '.bin'), { force: true })
  }

  // every file whose time has come, one at a time (oldest first)
  async pump() {
    if (this.busy) return
    this.busy = true
    try {
      for (const name of this.pending()) {
        const r = this.retry.get(name)
        if (!r || r.nextAt <= Date.now()) await this.deliver(name)
      }
    } catch (e) {
      this.log.error({ err: e.message }, 'spool: reading the waiting files failed')
    } finally { this.busy = false }
  }

  async deliver(name) {
    if (this.sending.has(name)) return
    this.sending.add(name)
    try {
      let entry, buf
      try {
        entry = JSON.parse(fs.readFileSync(this.file(name, '.json'), 'utf8'))
        buf = fs.readFileSync(this.file(name, '.bin'))
      } catch (e) {
        this.log.error({ err: e.message, name }, 'spooled file unreadable: dropped')
        return this.remove(name)
      }
      let answer
      try {
        answer = await this.send(entry, buf)
      } catch (e) {
        if (isFinal(e.status)) {
          this.log.info({ chat: entry.meta?.chat_name, reason: e.message }, 'ingest skipped by core')
          return this.remove(name)
        }
        const attempts = (this.retry.get(name)?.attempts || 0) + 1
        const wait = BACKOFF_MS[Math.min(attempts - 1, BACKOFF_MS.length - 1)]
        this.retry.set(name, { attempts, nextAt: Date.now() + wait })
        this.log[attempts >= BACKOFF_MS.length ? 'error' : 'warn'](
          { err: e.message, file: entry.filename, attempts, retry_in_s: wait / 1000 }, 'ingest failed: kept, tried again')
        return
      }
      this.remove(name)
      try { this.done(entry, answer) } catch (e) { this.log.warn({ err: e.message }, 'after ingest') }
    } finally { this.sending.delete(name) }
  }
}
