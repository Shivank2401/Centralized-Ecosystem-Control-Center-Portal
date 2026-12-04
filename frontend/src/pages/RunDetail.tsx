import { Link, useNavigate } from 'react-router-dom'
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { AlertTriangle, Ban, CheckCircle2, Circle, Loader2, OctagonAlert } from 'lucide-react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRun } from '@/hooks/useApi'
import { useRunLiveLogs } from '@/hooks/useRunLiveLogs'
import { api, ApiError } from '@/services/api'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { EmptyState, ErrorState, Spinner } from '@/components/ui/ErrorState'
import { Modal } from '@/components/ui/Modal'
import { Panel, PanelHeader } from '@/components/ui/Panel'
import { useToast } from '@/components/ui/Toast'
import { cn } from '@/utils/cn'
import type { PipelineRunStatus } from '@/types'
import { parseRunActivity, parseRunSignals, type ChecklistBlock, type GeoActivity } from '@/pages/runSignals'

function statusTone(status: PipelineRunStatus): 'ok' | 'warn' | 'danger' | 'accent' | 'neutral' {
  if (status === 'SUCCESS') return 'ok'
  if (status === 'FAILED') return 'danger'
  if (status === 'CANCELLED') return 'warn'
  if (status === 'RUNNING') return 'accent'
  return 'neutral'
}

export function RunDetailPage({ runId }: { runId: string }) {
  const run = useRun(runId)
  const live = useRunLiveLogs(runId)
  const toast = useToast()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const logRef = useRef<HTMLPreElement>(null)
  const stickToBottom = useRef(true)
  const [outputsOpen, setOutputsOpen] = useState(false)

  const rerun = useMutation({
    mutationFn: async () => {
      const record = run.data
      if (!record) throw new Error('Run is not loaded')
      const currentStatus = live.status ?? record.status
      const liveNow = currentStatus === 'RUNNING' || currentStatus === 'QUEUED'
      const currentReport = live.currentReport ?? record.current_report
      const reports = liveNow && currentReport ? [currentReport] : record.reports
      if (!reports.length) throw new Error('No script selected to re-run')
      if (liveNow) await api.cancelRun(runId)
      return api.createRun({
        clients: record.client,
        geos: record.geographies,
        reports,
      })
    },
    onSuccess: (next) => {
      toast.push({
        kind: 'success',
        title: 'Re-run started',
        description: `Run #${next.run_id}`,
      })
      void queryClient.invalidateQueries({ queryKey: ['runs'] })
      navigate(`/pipeline/runs/${next.run_id}`)
    },
    onError: (err) => {
      const busy = err instanceof ApiError && err.code === 'PIPELINE_BUSY'
      toast.push({
        kind: 'error',
        title: busy ? 'Pipeline busy' : 'Re-run failed',
        description: err instanceof Error ? err.message : undefined,
      })
    },
  })

  const cancel = useMutation({
    mutationFn: () => api.cancelRun(runId),
    onSuccess: () => {
      toast.push({ kind: 'info', title: 'Cancel requested' })
      void queryClient.invalidateQueries({ queryKey: ['runs'] })
    },
    onError: (err) => {
      toast.push({
        kind: 'error',
        title: 'Cancel failed',
        description: err instanceof Error ? err.message : undefined,
      })
    },
  })

  const logText = live.text || (run.data?.logs.join('\n') ?? '') || 'Waiting for output…'
  const signals = useMemo(() => parseRunSignals(logText), [logText])
  const activity = useMemo(() => parseRunActivity(logText), [logText])

  useEffect(() => {
    const el = logRef.current
    if (!el || !stickToBottom.current) return
    el.scrollTop = el.scrollHeight
  }, [logText])

  if (run.isLoading) return <Spinner label="Loading run…" />
  if (run.error) {
    return (
      <ErrorState
        title="Unable to load run"
        message={run.error instanceof Error ? run.error.message : undefined}
        onRetry={() => void run.refetch()}
      />
    )
  }

  const data = run.data
  if (!data) return <EmptyState title="Run not found" />

  const status = live.status ?? data.status
  const progress = live.status ? live.progress : data.progress
  const current = live.currentReport ?? data.current_report
  const completed = live.completed.length ? live.completed : data.completed_reports
  const interrupted =
    !current && status !== 'SUCCESS' && status !== 'RUNNING' && status !== 'QUEUED'
      ? data.failed_report || data.reports.find((report) => !completed.includes(report)) || null
      : null
  const runningReport = current || interrupted
  const pending = data.reports.filter((report) => !completed.includes(report) && report !== runningReport)
  const canCancel = status === 'QUEUED' || status === 'RUNNING'
  const errorLines = data.error
    ? [data.error, ...signals.errors.filter((line) => line !== data.error)]
    : signals.errors
  const settled = status === 'SUCCESS' || status === 'FAILED' || status === 'CANCELLED'
  const geos = activity.geos.map((geo) =>
    settled && geo.status === 'running' ? { ...geo, status: 'done' as const } : geo,
  )
  const reportName = runningReport || completed[completed.length - 1] || data.reports[0] || ''

  return (
    <div className="mx-auto flex w-full max-w-[1440px] flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <div className="min-w-[220px] shrink-0">
          {reportName ? (
            <p className="text-sm font-semibold text-[var(--fg)]">{reportName}</p>
          ) : null}
          <p className="mt-0.5 font-mono text-xs text-[var(--fg-muted)]">Run #{data.run_id}</p>
          <h2 className="mt-1 text-xl font-semibold">
            {data.client.join(', ')} · {data.geographies.join(', ')}
          </h2>
          <div className="mt-2 flex flex-wrap gap-2">
            <Badge tone={statusTone(status)}>{status}</Badge>
            {live.connected ? <Badge tone="accent">live</Badge> : null}
          </div>
        </div>
        <ProgressPanel
          progress={progress}
          completed={completed}
          current={runningReport ?? null}
          pending={pending}
          reports={data.reports}
          live={status === 'RUNNING'}
          compact
        />
        <div className="flex shrink-0 flex-col gap-2">
          {canCancel ? (
            <Button
              variant="danger"
              disabled={cancel.isPending}
              onClick={() => {
                if (window.confirm('Cancel this pipeline run?')) cancel.mutate()
              }}
            >
              <Ban className="h-4 w-4" />
              Cancel Run
            </Button>
          ) : null}
          <Link to="/pipeline/history" className={tintedActionClass}>
            History
          </Link>
          <button type="button" className={tintedActionClass} onClick={() => setOutputsOpen(true)}>
            Output
          </button>
          <Button
            variant="primary"
            disabled={rerun.isPending || !run.data}
            onClick={() => {
              const script =
                (status === 'RUNNING' || status === 'QUEUED') && runningReport
                  ? runningReport
                  : data.reports.join(', ')
              const note =
                status === 'RUNNING' || status === 'QUEUED'
                  ? ' The current run will be cancelled first.'
                  : ''
              if (window.confirm(`Re-run ${script}?${note}`)) rerun.mutate()
            }}
          >
            {rerun.isPending ? 'Starting…' : 'Re-run'}
          </Button>
        </div>
      </div>
      <Modal
        open={outputsOpen}
        onClose={() => setOutputsOpen(false)}
        title="Outputs"
        description="Where this run stored files, by geography."
        size="lg"
      >
        {activity.outputs.length === 0 ? (
          <p className="text-sm text-[var(--fg-muted)]">No files saved for this run yet.</p>
        ) : (
          <div className="space-y-3">
            {activity.outputs.map((group) => (
              <div key={group.geo} className="rounded-md border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
                <p className="font-mono text-xs font-semibold uppercase tracking-wide text-[var(--fg)]">
                  {group.geo}
                </p>
                <ul className="mt-1 space-y-1">
                  {group.items.map((item) => (
                    <li
                      key={`${item.kind}-${item.text}`}
                      className="break-all font-mono text-[11px] leading-relaxed text-[var(--fg)]"
                    >
                      <span className="text-[var(--fg-muted)]">
                        {item.kind === 'azure' ? 'Azure' : 'Local'} ·{' '}
                      </span>
                      {item.text}
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
        )}
      </Modal>

      <div className="grid min-h-[520px] min-w-0 items-stretch gap-4 xl:h-[calc(100vh-210px)] xl:grid-cols-[minmax(0,1.12fr)_minmax(0,0.88fr)] xl:grid-rows-[minmax(0,1fr)]">
        <Panel className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden">
          <PanelHeader title="Live logs" description={`stdout · ${data.run_id}`} />
          <pre
            ref={logRef}
            onScroll={() => {
              const el = logRef.current
              if (!el) return
              const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight
              stickToBottom.current = distanceFromBottom < 80
            }}
            className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words bg-[#0b0f14] p-4 font-mono text-xs leading-relaxed text-teal-100"
          >
            {logText}
          </pre>
        </Panel>

        <div className="grid h-full min-h-0 grid-cols-1 gap-3 sm:grid-cols-2 sm:grid-rows-2">
          <SignalPanel
            title="Checklist"
            count={signals.checklists.length}
            tone="accent"
            hold={!settled}
            empty="No checklist to view"
          >
            {signals.checklists.map((block, index) => (
              <ChecklistCard key={`${block.client}-${block.geo}-${index}`} block={block} />
            ))}
          </SignalPanel>

          <SignalPanel
            title="Geos"
            count={geos.length}
            tone="accent"
            empty="No geographies yet."
          >
            {geos.map((geo) => (
              <GeoStepRow key={geo.geo} geo={geo} />
            ))}
          </SignalPanel>

          <SignalPanel
            title="Alerts"
            count={signals.alerts.length}
            tone="warn"
            empty="No alerts yet."
          >
            {signals.alerts.map((line, index) => (
              <SignalRow key={`alert-${index}`} tone="warn" text={line} />
            ))}
          </SignalPanel>

          <SignalPanel
            title="Errors"
            count={errorLines.length}
            tone="danger"
            hold={!settled}
            empty="No Error Found"
          >
            {errorLines.map((line, index) => (
              <SignalRow key={`error-${index}`} tone="danger" text={line} />
            ))}
          </SignalPanel>
        </div>
      </div>
    </div>
  )
}

const tintedActionClass =
  'inline-flex items-center justify-center gap-2 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3.5 py-2 text-sm font-medium text-[var(--fg)] transition hover:border-[var(--accent)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]'

const CIPHER = 'ABCDEFGHJKLMNPQRSTUVWXYZ0123456789#@$%&'

function scramble(text: string) {
  return text
    .split('')
    .map((char) =>
      char === ' ' ? ' ' : CIPHER[Math.floor(Math.random() * CIPHER.length)],
    )
    .join('')
}

function CipherFill() {
  const sample = Array.from({ length: 18 }, () => 'XXXXXXXX').join(' ')
  const count = 36
  const [lines, setLines] = useState(() => Array.from({ length: count }, () => scramble(sample)))
  useEffect(() => {
    const id = window.setInterval(() => {
      setLines(Array.from({ length: count }, () => scramble(sample)))
    }, 150)
    return () => window.clearInterval(id)
  }, [])
  const stream = [...lines, ...lines]
  return (
    <div className="relative h-full overflow-hidden" aria-hidden>
      <div className="portal-cipher-rise space-y-1">
        {stream.map((line, index) => (
          <p
            key={index}
            className="overflow-hidden whitespace-nowrap font-mono text-[11px] leading-tight text-[var(--fg)]"
          >
            {line}
          </p>
        ))}
      </div>
    </div>
  )
}

function SignalPanel({
  title,
  count,
  tone,
  empty,
  children,
  className,
  hold = false,
}: {
  title: string
  count: number
  tone: 'warn' | 'danger' | 'accent'
  empty: string
  children: ReactNode
  className?: string
  hold?: boolean
}) {
  const iconClass =
    tone === 'danger'
      ? 'text-red-800 dark:text-red-200'
      : tone === 'warn'
        ? 'text-amber-800 dark:text-amber-200'
        : 'text-[var(--accent)]'
  const icon =
    tone === 'danger' ? (
      <OctagonAlert className={cn('h-3.5 w-3.5', iconClass)} />
    ) : tone === 'warn' ? (
      <AlertTriangle className={cn('h-3.5 w-3.5', iconClass)} />
    ) : (
      <CheckCircle2 className={cn('h-3.5 w-3.5', iconClass)} />
    )
  const countClass =
    tone === 'danger'
      ? 'bg-red-100 text-red-950 dark:bg-red-400/15 dark:text-red-100'
      : tone === 'warn'
        ? 'bg-amber-100 text-amber-950 dark:bg-amber-400/15 dark:text-amber-100'
        : 'bg-[var(--accent-soft)] text-[var(--fg)]'
  return (
    <Panel className={cn('relative flex h-full min-h-[220px] min-w-0 flex-col overflow-hidden', className)}>
      <PanelHeader
        title={title}
        action={
          <span className="flex items-center gap-2">
            <span className={cn('rounded-full px-2 py-0.5 font-mono text-[11px]', countClass)}>
              {hold ? '…' : count}
            </span>
            {icon}
          </span>
        }
      />
      <div className={cn('relative min-h-0 flex-1', hold ? 'overflow-hidden' : 'space-y-2 overflow-auto p-3')}>
        {hold ? (
          <div className="absolute inset-0 overflow-hidden p-3">
            <CipherFill />
          </div>
        ) : count === 0 ? (
          <p className="text-sm font-bold text-[var(--fg)]">{empty}</p>
        ) : (
          children
        )}
      </div>
    </Panel>
  )
}

function SignalRow({ tone, text }: { tone: 'warn' | 'danger'; text: string }) {
  return (
    <p
      className={cn(
        'rounded-md border px-3 py-2 font-mono text-[11px] leading-relaxed',
        tone === 'warn' &&
          'border-amber-800/25 bg-amber-50 text-amber-950 dark:border-amber-200/25 dark:bg-amber-950/70 dark:text-amber-50',
        tone === 'danger' &&
          'border-red-800/25 bg-red-50 text-red-950 dark:border-red-200/25 dark:bg-red-950/70 dark:text-red-50',
      )}
    >
      {text}
    </p>
  )
}

function ChecklistCard({ block }: { block: ChecklistBlock }) {
  const changed = block.flags.some((flag) => flag.name === 'overall_change' && flag.yes)
  const errored = block.errors.length > 0
  return (
    <div
      className={cn(
        'rounded-md border p-3',
        errored &&
          'border-red-800/25 bg-red-50 text-red-950 dark:border-red-200/25 dark:bg-red-950/70 dark:text-red-50',
        !errored &&
          changed &&
          'border-amber-800/25 bg-amber-50 text-amber-950 dark:border-amber-200/25 dark:bg-amber-950/70 dark:text-amber-50',
        !errored && !changed && 'border-[var(--border)] bg-[var(--bg)] text-[var(--fg)]',
      )}
    >
      <p className="mb-2 text-xs font-semibold">
        {block.client || 'Run'} {block.geo ? `· ${block.geo}` : ''}
      </p>
      <pre className="overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed">
        {block.box || 'Checklist recorded.'}
      </pre>
    </div>
  )
}

function GeoStepRow({ geo }: { geo: GeoActivity }) {
  const tone =
    geo.status === 'done'
      ? 'text-emerald-800 dark:text-emerald-200'
      : geo.status === 'skipped'
        ? 'text-amber-800 dark:text-amber-200'
        : geo.status === 'running'
          ? 'text-[var(--accent)]'
          : 'text-[var(--fg-muted)]'
  return (
    <div className="rounded-md border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-xs font-semibold text-[var(--fg)]">{geo.geo}</span>
        <span className={cn('font-mono text-[10px] uppercase tracking-wide', tone)}>{geo.status}</span>
      </div>
    </div>
  )
}

function ProgressRoute({
  reports,
  current,
  completed,
  live,
}: {
  reports: string[]
  current: string | null
  completed: string[]
  live: boolean
}) {
  const nodes = reports.length ? reports : ['Run']
  return (
    <div className="relative mt-1">
      <svg viewBox="0 0 100 8" className="h-2 w-full" preserveAspectRatio="none" aria-hidden>
        <line x1="2" y1="4" x2="98" y2="4" stroke="var(--border)" strokeWidth="1.2" />
        {live ? (
          <line
            x1="2"
            y1="4"
            x2="98"
            y2="4"
            stroke="var(--accent)"
            strokeWidth="1.4"
            className="portal-route-flow"
          />
        ) : null}
      </svg>
      <div className="mt-1 flex items-start justify-between gap-1">
        {nodes.map((name) => {
          const done = completed.includes(name)
          const active = name === current
          return (
            <div key={name} className="flex min-w-0 flex-1 flex-col items-center">
              <span
                className={cn(
                  'relative flex h-3.5 w-3.5 items-center justify-center rounded-full border',
                  done || active
                    ? 'border-[var(--accent)] bg-[var(--accent)]'
                    : 'border-[var(--border)] bg-[var(--bg-elevated)]',
                )}
              >
                {active && live ? (
                  <span className="portal-route-ping absolute inset-0 rounded-full border border-[var(--accent)]" />
                ) : null}
              </span>
              <span className="mt-0.5 w-full truncate text-center font-mono text-[9px] text-[var(--fg-muted)]">
                {name}
              </span>
            </div>
          )
        })}
      </div>
    </div>
  )
}

function ProgressPanel({
  progress,
  completed,
  current,
  pending,
  reports = [],
  compact = false,
  live = false,
}: {
  progress: number
  completed: string[]
  current: string | null
  pending: string[]
  reports?: string[]
  compact?: boolean
  live?: boolean
}) {
  const pct = Math.min(100, Math.max(0, progress))
  return (
    <Panel className={cn('min-w-[280px] flex-1', !compact && 'flex h-full min-h-0 flex-col overflow-hidden')}>
      {compact ? (
        <div className="flex items-center gap-4 px-4 py-3">
          <div className="w-28 shrink-0">
            <p className="text-sm font-semibold text-[var(--fg)]">Overall progress</p>
            <p className="mt-0.5 font-mono text-lg text-[var(--fg)]">{Math.round(pct)}%</p>
          </div>
          <div className="min-w-0 flex-1 space-y-2">
            <ProgressRoute reports={reports} current={current} completed={completed} live={live} />
            <div className="grid grid-cols-3 gap-2 text-[11px] text-[var(--fg)]">
              <ProgressList label="Running" reports={current ? [current] : []} icon={live ? 'running' : 'pending'} />
              <ProgressList label="Pending" reports={pending} icon="pending" />
              <ProgressList label="Completed" reports={completed} icon="done" />
            </div>
          </div>
        </div>
      ) : (
        <PanelHeader title="Overall progress" description={`${Math.round(pct)}%`} />
      )}
      {compact ? null : (
      <div className="min-h-0 flex-1 space-y-3 overflow-auto p-3 text-sm text-[var(--fg)]">
        <div className="h-2 overflow-hidden rounded-full bg-[var(--border)]">
          <div
            className="h-full rounded-full bg-[var(--accent)] transition-all"
            style={{ width: `${pct}%` }}
          />
        </div>
        <div>
          <p className="font-mono text-[11px] uppercase tracking-wide text-[var(--fg-muted)]">
            Completed
          </p>
          <ul className="mt-1.5 space-y-1">
            {completed.length === 0 ? (
              <li className="text-[var(--fg-muted)]">—</li>
            ) : (
              completed.map((report) => (
                <li key={report} className="flex items-center gap-2">
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-800 dark:text-emerald-200" />
                  <span className="break-all">{report}</span>
                </li>
              ))
            )}
          </ul>
        </div>
        <div>
          <p className="font-mono text-[11px] uppercase tracking-wide text-[var(--fg-muted)]">
            Running
          </p>
          <p className="mt-1.5 flex items-center gap-2">
            {current ? (
              <>
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--accent)]" />
                <span className="break-all">{current}</span>
              </>
            ) : (
              <span className="text-[var(--fg-muted)]">—</span>
            )}
          </p>
        </div>
        <div>
          <p className="font-mono text-[11px] uppercase tracking-wide text-[var(--fg-muted)]">
            Pending
          </p>
          <ul className="mt-1.5 space-y-1">
            {pending.length === 0 ? (
              <li className="text-[var(--fg-muted)]">—</li>
            ) : (
              pending.map((report) => (
                <li key={report} className="flex items-center gap-2 text-[var(--fg-muted)]">
                  <Circle className="h-3.5 w-3.5 shrink-0" />
                  <span className="break-all">{report}</span>
                </li>
              ))
            )}
          </ul>
        </div>
      </div>
      )}
    </Panel>
  )
}

function ProgressList({
  label,
  reports,
  icon,
}: {
  label: string
  reports: string[]
  icon: 'done' | 'running' | 'pending'
}) {
  return (
    <div className="min-w-0">
      <p className="font-mono uppercase tracking-wide text-[var(--fg-muted)]">{label}</p>
      {reports.length === 0 ? (
        <p className="mt-1 text-[var(--fg-muted)]">—</p>
      ) : (
        <ul className="mt-1 space-y-0.5">
          {reports.map((report) => (
            <li key={report} className="flex items-center gap-1">
              {icon === 'done' ? (
                <CheckCircle2 className="h-3 w-3 shrink-0 text-emerald-800 dark:text-emerald-200" />
              ) : icon === 'running' ? (
                <Loader2 className="h-3 w-3 shrink-0 animate-spin text-[var(--accent)]" />
              ) : (
                <Circle className="h-3 w-3 shrink-0 text-[var(--fg-muted)]" />
              )}
              <span className="truncate">{report}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export function formatDuration(seconds?: number | null) {
  if (seconds == null) return '—'
  if (seconds < 60) return `${seconds.toFixed(1)}s`
  const m = Math.floor(seconds / 60)
  const s = Math.round(seconds % 60)
  return `${m}m ${s}s`
}

export function isApiBusyError(err: unknown) {
  return err instanceof ApiError && err.code === 'PIPELINE_BUSY'
}
