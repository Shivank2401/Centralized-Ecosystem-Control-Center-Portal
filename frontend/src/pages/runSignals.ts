export type ChecklistFlag = {
  name: string
  yes: boolean
  detail: string
}

export type ChecklistBlock = {
  client: string
  geo: string
  kind: string
  box: string
  flags: ChecklistFlag[]
  alerts: string[]
  errors: string[]
}

export type RunSignals = {
  checklists: ChecklistBlock[]
  alerts: string[]
  errors: string[]
}

export type GeoActivity = {
  geo: string
  status: 'queued' | 'running' | 'done' | 'skipped'
  step: string
}

export type GeoOutputItem = {
  kind: 'local' | 'azure'
  text: string
}

export type GeoOutput = {
  geo: string
  items: GeoOutputItem[]
}

export type RunActivity = {
  currentStep: string
  geos: GeoActivity[]
  outputs: GeoOutput[]
}

const BEGIN = '>>> CHECKLIST BEGIN'
const END = '>>> CHECKLIST END'

function headerValue(header: string, key: string) {
  return new RegExp(`${key}=(\\S+)`).exec(header)?.[1] ?? ''
}

function isErrorLine(line: string) {
  return (
    /^Traceback \(most recent call last\):/.test(line) ||
    /^ERROR\b/.test(line) ||
    /^Error:/.test(line) ||
    /^Exception:/.test(line) ||
    /^Pipeline failed\b/.test(line) ||
    /\bERROR:/.test(line)
  )
}

function isAlertLine(line: string) {
  return /\[WARN\]|\bWARN:|\bALERT\b/.test(line)
}

export function parseRunSignals(text: string): RunSignals {
  const lines = text.split(/\r?\n/)
  const consumed = new Set<number>()
  const checklists: ChecklistBlock[] = []
  const alerts: string[] = []
  const errors: string[] = []

  for (let i = 0; i < lines.length; i += 1) {
    if (!lines[i].startsWith(BEGIN)) continue
    const header = lines[i]
    const start = i
    const body: string[] = []
    i += 1
    while (i < lines.length && !lines[i].startsWith(END)) {
      body.push(lines[i])
      i += 1
    }
    for (let k = start; k <= i && k < lines.length; k += 1) consumed.add(k)

    const client = headerValue(header, 'client')
    const geo = headerValue(header, 'geo')
    const kind = headerValue(header, 'kind')
    const flags: ChecklistFlag[] = []
    const boxLines: string[] = []
    const blockAlerts: string[] = []
    const blockErrors: string[] = []

    for (const raw of body) {
      const line = raw.trim()
      if (!line) continue
      if (line.startsWith('FLAG ')) {
        const detail = line.slice(5).trim()
        const name = detail.split(/\s+/)[0] ?? detail
        const yes = detail.split(/\s+/)[1] === 'YES'
        flags.push({ name, yes, detail })
        if (yes) blockAlerts.push(`${client}/${geo}  ${detail}`)
      } else if (line.startsWith('ERROR ')) {
        blockErrors.push(`${client}/${geo}  ${line.slice(6).trim()}`)
      } else if (line.startsWith('ALERT ')) {
        blockAlerts.push(`${client}/${geo}  ${line.slice(6).trim()}`)
      } else {
        boxLines.push(raw)
      }
    }

    checklists.push({
      client,
      geo,
      kind,
      box: boxLines.join('\n'),
      flags,
      alerts: blockAlerts,
      errors: blockErrors,
    })
    alerts.push(...blockAlerts)
    errors.push(...blockErrors)
  }

  lines.forEach((raw, index) => {
    if (consumed.has(index)) return
    const line = raw.trim()
    if (!line) return
    if (isErrorLine(line)) errors.push(line)
    else if (isAlertLine(line)) alerts.push(line)
  })

  return { checklists, alerts, errors }
}

function geoFromName(path: string) {
  const name = path.split(/[/\\]/).pop() ?? path
  const match = /^([A-Za-z]{2})_/.exec(name)
  return match ? match[1].toUpperCase() : ''
}

export function parseRunActivity(text: string): RunActivity {
  const geos = new Map<string, GeoActivity>()
  const outputs = new Map<string, GeoOutputItem[]>()
  let currentStep = ''

  const touch = (code: string, patch: Partial<GeoActivity>) => {
    const geo = code.trim().toUpperCase()
    if (!/^[A-Z]{2}$/.test(geo)) return
    const prev = geos.get(geo) ?? { geo, status: 'queued' as const, step: '' }
    geos.set(geo, { ...prev, ...patch, geo })
  }

  const addOutput = (code: string, kind: GeoOutputItem['kind'], label: string) => {
    const geo = (code || geoFromName(label) || '—').toUpperCase()
    const text = label.trim()
    if (!text) return
    const items = outputs.get(geo) ?? []
    if (!items.some((item) => item.kind === kind && item.text === text)) {
      items.push({ kind, text })
    }
    outputs.set(geo, items)
  }

  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    if (!line || line.startsWith('>>> CHECKLIST')) continue

    const stepGeo = /^>>> STEP:\s*\[([A-Za-z]{2})\]\s*(.*)$/.exec(line)
    const stepAny = /^>>> STEP:\s*(.*)$/.exec(line)
    if (stepAny) currentStep = stepAny[1].trim()
    if (stepGeo) {
      touch(stepGeo[1], { status: 'running', step: stepGeo[2].trim() || currentStep })
    }

    const started = /^Shipping Queue - \w+\/([A-Za-z]{2}) - START$/i.exec(line)
    if (started) touch(started[1], { status: 'running', step: 'started' })

    const finishedGeo = /^Shipping Queue - \w+\/([A-Za-z]{2}) - DONE$/i.exec(line)
    if (finishedGeo) touch(finishedGeo[1], { status: 'done', step: 'done' })

    const countries = /^Countries:\s*(.+)$/.exec(line)
    if (countries) {
      for (const code of countries[1].split(/[,\s]+/)) touch(code, {})
    }

    const skipped = /skipped:\s*([A-Za-z]{2}(?:\s*,\s*[A-Za-z]{2})*)/i.exec(line)
    if (skipped) {
      for (const code of skipped[1].split(/\s*,\s*/)) {
        touch(code, { status: 'skipped', step: 'skipped' })
      }
    }

    const saved = /^\[save\]\s+Local\s+(CSV|parquet)\s+\([^)]*\):\s*(.+)$/i.exec(line)
    if (saved) addOutput(geoFromName(saved[2]), 'local', saved[2].trim())

    const uploaded = /^\[upload\]\s+\w+\s+->\s*(.+)$/i.exec(line)
    if (uploaded) addOutput(geoFromName(uploaded[1]), 'azure', uploaded[1].trim())

    const azureOk = /^\[ok\]\s+\S+\s+->\s*(.+)$/i.exec(line)
    if (azureOk) addOutput(geoFromName(azureOk[1]), 'azure', azureOk[1].trim())

    const finishedPath = /^Finished:\s*(.+)$/.exec(line)
    if (finishedPath) addOutput(geoFromName(finishedPath[1]), 'local', finishedPath[1].trim())

    const rows = /^\[([A-Za-z]{2})\]\s+[\d,]+\s+rows\s+->\s+(.+)$/.exec(line)
    if (rows) {
      for (const part of rows[2].split(',')) addOutput(rows[1], 'local', part.trim())
    }
  }

  for (const geo of outputs.keys()) {
    if (geo !== '—' && !geos.has(geo)) touch(geo, { status: 'done', step: 'output written' })
  }

  return {
    currentStep,
    geos: [...geos.values()],
    outputs: [...outputs.entries()].map(([geo, items]) => ({ geo, items })),
  }
}
