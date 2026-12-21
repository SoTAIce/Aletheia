// Small text helpers shared by the views; the wording follows app/api/static/app.js.

export function newId(prefix: string): string {
  return prefix + crypto.randomUUID()
}

export function timeText(iso: string | null | undefined, withDate = true): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString('zh-CN', withDate
    ? { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }
    : { hour: '2-digit', minute: '2-digit' })
}

export function dayGroup(iso: string, now = new Date()): string {
  const d = new Date(iso)
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const days = Math.round((start(now) - start(d)) / 86_400_000)
  return days <= 0 ? '今天' : days === 1 ? '昨天' : days < 7 ? '最近 7 天' : '更早'
}

export function firstLine(text: string | null | undefined, max = 60): string {
  return String(text ?? '').split('\n')[0].slice(0, max)
}

export function number(n: number | null | undefined): string {
  return (n || 0).toLocaleString('zh-CN')
}

export function secondsText(s: unknown): string {
  return typeof s !== 'number' ? '—' : `${s < 1 ? s.toFixed(2) : s.toFixed(1)} 秒`
}

export function formatBytes(size: unknown): string {
  const n = typeof size === 'number' && size >= 0 ? size : 0
  if (n < 1024) return `${n} B`
  if (n < 1_048_576) return `${Math.max(1, Math.round(n / 1024))} KB`
  return `${(n / 1_048_576).toFixed(1)} MB`
}

export function dirName(path: string | null | undefined): string {
  const parts = String(path ?? '').split(/[\\/]/).filter(Boolean)
  return parts.length ? parts[parts.length - 1] : String(path ?? '')
}

/** The first rows of a CSV file, for a preview table. */
export function parseCsvPreview(text: string, maxRows = 20): string[][] {
  const rows: string[][] = []
  let row: string[] = []
  let field = ''
  let inQuotes = false
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') { field += '"'; i += 1 } else inQuotes = false
      } else field += ch
    } else if (ch === '"') inQuotes = true
    else if (ch === ',') { row.push(field); field = '' }
    else if (ch === '\r' || ch === '\n') {
      if (ch === '\r' && text[i + 1] === '\n') i += 1
      row.push(field)
      field = ''
      if (row.some((cell) => cell !== '')) rows.push(row)
      row = []
      if (rows.length >= maxRows) return rows
    } else field += ch
  }
  if (field !== '' || row.length) {
    row.push(field)
    if (row.some((cell) => cell !== '')) rows.push(row)
  }
  return rows.slice(0, maxRows)
}
