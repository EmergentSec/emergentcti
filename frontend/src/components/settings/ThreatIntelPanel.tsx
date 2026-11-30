import { useState } from 'react'
import {
  keepPreviousData,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type MutationState,
} from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { Link } from 'react-router-dom'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { Select } from '@/components/ui/Select'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import { Pagination } from '@/components/common/Pagination'
import { TlpBadge } from '@/components/common/TlpBadge'
import { useToast } from '@/contexts/ToastContext'
import { invalidateAiSpendQueries } from '@/hooks/useAiUsage'
import {
  fetchThreatIntelFeeds,
  generateThreatIntelReport,
  listThreatIntelItems,
  listThreatIntelSkills,
  type GenerateReportResponse,
  type ThreatIntelItem,
  type ThreatIntelItemPage,
} from '@/api/threatIntel'
import { RESEARCH_MODEL_UNSUPPORTED } from '@/lib/aiCopy'
import { AI_ERROR_MESSAGES, aiErrorFromResponse, aiRequestErrorMessage } from '@/lib/aiErrors'
import { entityDetailPath } from '@/lib/safeAppPath'

const PAGE_SIZE = 50
const OPTION_TITLE_LENGTH = 120
const ITEMS_KEY = ['threat-intel-items'] as const
const GENERATE_KEY = ['threat-intel-generate'] as const

/** `title` only labels the run on screen; just the id is sent. */
type GenerateRun = Pick<ThreatIntelItem, 'id' | 'title'>
type RunState = MutationState<GenerateReportResponse, Error, GenerateRun>

/** Why the item can't be researched on the web, or null. */
function blockedReason(item: ThreatIntelItem): string | null {
  if (item.tlp === 'clear') return null
  if (item.tlp === 'green') return AI_ERROR_MESSAGES.web_research_restricted
  return "This item can't be sent to an AI provider. Only TLP:CLEAR items can be researched."
}

/** The parsed link when it is an absolute http(s) URL. */
function safeLink(link: string | null): URL | null {
  if (!link) return null
  try {
    const url = new URL(link)
    return url.protocol === 'http:' || url.protocol === 'https:' ? url : null
  } catch {
    return null
  }
}

/** True for the API's own error bodies: `{category}`, `{detail}` or a 422 list. */
function hasApiErrorBody(err: unknown): boolean {
  if (aiErrorFromResponse(err)) return true
  const detail: unknown = isAxiosError(err) ? err.response?.data?.detail : undefined
  return Array.isArray(detail) ? typeof detail[0]?.msg === 'string' : typeof detail === 'string' && detail !== ''
}

/** The API client got a 401, then could not refresh: the request itself was refused. */
function isSessionFailure(err: unknown): boolean {
  return isAxiosError(err) && (err.config?.url?.includes('/auth/refresh') ?? false)
}

const SESSION_MESSAGE = 'Your session could not be renewed, so this was not started. Sign in and try again.'

/**
 * Unless the API itself reported the failure, the server may have carried on:
 * the connection dropped, or a proxy answered instead.
 */
function isOutcomeUnknown(err: unknown): boolean {
  return !isSessionFailure(err) && !hasApiErrorBody(err)
}

function fetchErrorMessage(err: unknown): string {
  if (isSessionFailure(err)) return SESSION_MESSAGE
  if (isOutcomeUnknown(err)) {
    return 'No clear result came back. The fetch may still be running and adding items. Refresh the list in a few minutes before fetching again.'
  }
  return aiRequestErrorMessage(err, "Couldn't fetch threat feeds.")
}

function generateErrorMessage(err: unknown, title: string): string {
  if (isOutcomeUnknown(err)) {
    return `No clear result came back for “${title}”. The report may still be being saved. Check Reports before retrying.`
  }
  return `Couldn't generate a report for “${title}”. ${generateFailureReason(err)}`
}

function generateFailureReason(err: unknown): string {
  if (isSessionFailure(err)) return SESSION_MESSAGE
  // The shared copy for these two describes the preview flow and a missing key.
  const error = aiErrorFromResponse(err)
  if (error?.reason === 'research_marking') {
    return 'The research text mentions a sharing marking, so no report was made. Generating again may work.'
  }
  switch (error?.category) {
    case 'sharing_not_approved':
      return 'The feed item changed while the report was being generated. Review the item and try again.'
    case 'not_configured':
      return 'Choose a research model and a writer model above, and save an API key for each provider.'
    default:
      return aiRequestErrorMessage(err, "The server gave no reason. Try again later.")
  }
}

export function ThreatIntelPanel({ researchWebSearch }: { researchWebSearch: boolean | null }) {
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const [selectedId, setSelectedId] = useState('')

  const skills = useQuery({
    queryKey: ['threat-intel-skills'],
    queryFn: listThreatIntelSkills,
  })

  const stored = useQuery({
    queryKey: [...ITEMS_KEY, page],
    queryFn: () => listThreatIntelItems(page, PAGE_SIZE),
    placeholderData: keepPreviousData,
  })

  const changePage = (next: number) => {
    setPage(next)
    setSelectedId('')
  }

  const fetchFeeds = useMutation({
    mutationFn: fetchThreatIntelFeeds,
    onSuccess: (data) => {
      changePage(1)
      toast(`Fetched ${data.total_items} feed item${data.total_items === 1 ? '' : 's'}`, 'success')
    },
    // The toast announces errors; the text on screen is not a live region.
    onError: (err) => toast(fetchErrorMessage(err), 'error'),
    // Also after a failure: items can be stored before a later step fails.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ITEMS_KEY }),
  })

  const generate = useMutation({
    mutationKey: GENERATE_KEY,
    mutationFn: (run: GenerateRun) => generateThreatIntelReport(run.id),
    // Each click authorizes one send now. Never pause offline and send later.
    networkMode: 'always',
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['reports'] })
      toast(`Report saved: ${data.title}`, 'success')
    },
    onError: (err, run) => toast(generateErrorMessage(err, run.title), 'error'),
    // A failed run may still have been billed.
    onSettled: () => invalidateAiSpendQueries(queryClient),
  })

  // Read from the cache, not `generate`, so a run survives leaving this tab.
  const runs = useMutationState({
    filters: { mutationKey: GENERATE_KEY },
    select: (mutation) => mutation.state as RunState,
  })
  const run = runs[runs.length - 1] as RunState | undefined
  const isGenerating = runs.some((r) => r.status === 'pending')

  const items = stored.data?.items ?? []
  // A page that failed to load has no data: keep the pager from the others.
  const total =
    stored.data?.total ??
    queryClient
      .getQueriesData<ThreatIntelItemPage>({ queryKey: ITEMS_KEY })
      .reduce((max, [, data]) => Math.max(max, data?.total ?? 0), 0)
  const pages = Math.max(page, Math.ceil(total / PAGE_SIZE))
  const selected = items.find((item) => item.id === selectedId)
  const blocked = selected ? blockedReason(selected) : null
  const unsupported = researchWebSearch === false

  const handleGenerate = () => {
    if (!selected || blocked || unsupported) return
    // The disabled state renders too late to stop a second click in the same tick.
    if (queryClient.isMutating({ mutationKey: GENERATE_KEY }) > 0) return
    generate.mutate({ id: selected.id, title: selected.title })
  }

  return (
    <Card>
      <section aria-labelledby="threat-intel-title" className="space-y-4 p-5">
        <div>
          <h3 id="threat-intel-title" className="text-base font-semibold text-foreground">
            Threat intel pipeline
          </h3>
          <p className="mt-1 text-sm text-muted-foreground">
            Fetch open-source feeds, then run the research model and writer model to produce a report.
            Configure research and writer models above first.
          </p>
        </div>

        {skills.isLoading ? (
          <LoadingSpinner />
        ) : skills.data ? (
          <p className="text-sm text-muted-foreground">
            Skills loaded: {skills.data.map((s) => s.title).join(' · ')}
          </p>
        ) : null}

        <div className="flex flex-wrap gap-2">
          <Button onClick={() => fetchFeeds.mutate()} disabled={fetchFeeds.isPending}>
            {fetchFeeds.isPending ? 'Fetching…' : 'Fetch feeds'}
          </Button>
          <Button variant="outline" onClick={() => stored.refetch()} disabled={stored.isFetching}>
            Refresh list
          </Button>
        </div>

        {fetchFeeds.isError && (
          <p className="text-sm text-destructive">{fetchErrorMessage(fetchFeeds.error)}</p>
        )}

        {fetchFeeds.data && (
          <p className="text-sm text-foreground">
            Last fetch: <span className="font-medium">{fetchFeeds.data.total_items}</span> items
            {fetchFeeds.data.timestamp ? ` · ${fetchFeeds.data.timestamp}` : ''}
          </p>
        )}

        {stored.isError && (
          <p role="alert" className="text-sm text-destructive">
            {aiRequestErrorMessage(stored.error, "Couldn't load feed items.")}
          </p>
        )}

        {stored.isLoading && <LoadingSpinner />}
        {stored.isSuccess && items.length === 0 && (
          <p className="text-sm text-muted-foreground">
            {total === 0 ? 'No feed items stored yet. Fetch feeds to add some.' : 'No feed items on this page.'}
          </p>
        )}
        {/* Shown exactly when an item could be selected, also after a failed refetch. */}
        {items.length > 0 && (
          <Select
            id="threat-intel-item"
            label="Feed item"
            placeholder="Select an item for a deep-dive"
            aria-describedby="threat-intel-blocked"
            value={selected ? selectedId : ''}
            onChange={(e) => setSelectedId(e.target.value)}
            options={items.map((item) => ({ value: item.id, label: optionLabel(item) }))}
          />
        )}
        {pages > 1 && <Pagination page={page} pages={pages} total={total} onPageChange={changePage} />}
        {selected && <ItemDetails item={selected} />}
        {/* Always mounted: a live region must exist before its text changes. */}
        <p id="threat-intel-blocked" role="status" className="text-sm text-destructive">
          {blocked}
        </p>

        <div className="space-y-2">
          <p id="threat-intel-destination" className="text-sm text-muted-foreground">
            Clicking Generate sends this feed item to the configured research model, which searches the web:
            queries it derives from the item reach the provider's search service, and websites it opens see the
            request. The result and its sources go to the writer model, which has no web access. Research costs
            are reserved as an allowance, not a limit: the size of search results is not known in advance.
          </p>
          {unsupported && <p className="text-sm text-destructive">{RESEARCH_MODEL_UNSUPPORTED}</p>}
          <Button
            variant="outline"
            aria-describedby="threat-intel-destination"
            disabled={!selected || blocked !== null || unsupported || isGenerating}
            onClick={handleGenerate}
          >
            {isGenerating ? 'Generating…' : 'Generate report'}
          </Button>
        </div>

        <RunStatus run={run} />
      </section>
    </Card>
  )
}

function optionLabel(item: ThreatIntelItem): string {
  const title =
    item.title.length > OPTION_TITLE_LENGTH ? `${item.title.slice(0, OPTION_TITLE_LENGTH)}…` : item.title
  return item.severity ? `${title} [${item.severity}]` : title
}

/** Feed text is untrusted: plain text nodes only, and http(s) links only. */
function ItemDetails({ item }: { item: ThreatIntelItem }) {
  const link = safeLink(item.link)
  return (
    <div className="space-y-2 rounded-lg border border-border bg-surface2 p-4 text-sm">
      <p className="break-words font-medium text-foreground">{item.title}</p>
      <div className="flex flex-wrap items-center gap-2 text-muted-foreground">
        <TlpBadge tlp={item.tlp} />
        <Badge variant="secondary">{item.item_type}</Badge>
        {item.severity && <Badge variant="outline">{item.severity}</Badge>}
        <span className="break-words">{item.source_name}</span>
        {item.cve_id && <span>{item.cve_id}</span>}
        {item.cvss_score !== null && <span>CVSS {item.cvss_score}</span>}
        {item.published && <span>{item.published}</span>}
      </div>
      {item.description && (
        <p className="max-h-48 overflow-y-auto whitespace-pre-wrap break-words text-muted-foreground">
          {item.description}
        </p>
      )}
      {link && (
        <a
          href={link.href}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-block break-all font-medium text-primary hover:underline"
        >
          Open source on {link.hostname}
        </a>
      )}
    </div>
  )
}

function RunStatus({ run }: { run: RunState | undefined }) {
  const title = run?.variables?.title ?? 'the selected item'
  const linkClass = 'font-medium underline'
  return (
    <>
      {/* Always present so screen readers announce the pending text. Toasts announce the outcome. */}
      <div role="status" className="break-words text-sm">
        {run?.status === 'pending' && (
          <p className="text-muted-foreground">
            Generating a report for “{title}”. This can take several minutes.
          </p>
        )}
      </div>
      {run?.status === 'success' && run.data && (
        <p className="break-words text-sm text-success-ink">
          Report saved:{' '}
          <Link to={entityDetailPath('/reports', run.data.report_id) ?? '/reports'} className={linkClass}>
            {run.data.title}
          </Link>
        </p>
      )}
      {run?.status === 'error' && (
        <div className="break-words text-sm text-destructive">
          <p>{generateErrorMessage(run.error, title)}</p>
          {isOutcomeUnknown(run.error) && (
            <Link to="/reports" className={linkClass}>
              Reports
            </Link>
          )}
        </div>
      )}
    </>
  )
}
