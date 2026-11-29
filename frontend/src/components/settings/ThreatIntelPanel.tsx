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
} from '@/api/threatIntel'
import { aiErrorFromResponse, aiRequestErrorMessage } from '@/lib/aiErrors'
import { entityDetailPath } from '@/lib/safeAppPath'

const PAGE_SIZE = 50
const OPTION_TITLE_LENGTH = 120
const ITEMS_KEY = ['threat-intel-items'] as const
const GENERATE_KEY = ['threat-intel-generate'] as const

/** `title` only labels the run on screen; just the id is sent. */
type GenerateRun = Pick<ThreatIntelItem, 'id' | 'title'>
type RunState = MutationState<GenerateReportResponse, Error, GenerateRun>

function isShareable(item: ThreatIntelItem): boolean {
  return item.tlp === 'clear' || item.tlp === 'green'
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

/**
 * True when the server may have carried on: no response arrived, or a proxy
 * answered for it (no body in either of the API's error shapes).
 */
function isOutcomeUnknown(err: unknown): boolean {
  if (!isAxiosError(err)) return false
  if (!err.response) return true
  const { status, data } = err.response
  return [502, 503, 504].includes(status) && !aiErrorFromResponse(err) && !data?.detail
}

function generateErrorMessage(err: unknown): string {
  // The shared copy for these two describes the preview flow and a missing key.
  switch (aiErrorFromResponse(err)?.category) {
    case 'sharing_not_approved':
      return 'The feed item changed while the report was being generated. Review the item and try again.'
    case 'not_configured':
      return 'Choose a research model and a writer model above, and save an API key for each provider.'
    default:
      return aiRequestErrorMessage(err, "The server gave no reason. Try again later.")
  }
}

export function ThreatIntelPanel() {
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
    onError: (err) => toast(aiRequestErrorMessage(err, "Couldn't fetch threat feeds."), 'error'),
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
    onError: (err) =>
      toast(
        isOutcomeUnknown(err)
          ? 'The report may still be being saved. Check Reports before retrying.'
          : `Couldn't generate the report. ${generateErrorMessage(err)}`,
        'error',
      ),
    // A failed run may still have been billed.
    onSettled: () => invalidateAiSpendQueries(queryClient),
  })

  // Read from the cache, not `generate`, so a run survives leaving this tab.
  const runs = useMutationState({
    filters: { mutationKey: GENERATE_KEY },
    select: (mutation) =>
      mutation.state as RunState,
  })
  const run = runs[runs.length - 1] as RunState | undefined
  const isGenerating = runs.some((r) => r.status === 'pending')

  const items = stored.data?.items ?? []
  const total = stored.data?.total ?? 0
  const selected = items.find((item) => item.id === selectedId)
  const blocked = selected !== undefined && !isShareable(selected)

  const handleGenerate = () => {
    if (!selected || blocked) return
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

        <Button onClick={() => fetchFeeds.mutate()} disabled={fetchFeeds.isPending}>
          {fetchFeeds.isPending ? 'Fetching…' : 'Fetch feeds'}
        </Button>

        {fetchFeeds.isError && (
          <p role="alert" className="text-sm text-destructive">
            {aiRequestErrorMessage(fetchFeeds.error, "Couldn't fetch threat feeds.")}
          </p>
        )}

        {fetchFeeds.data && (
          <p className="text-sm text-foreground">
            Last fetch: <span className="font-medium">{fetchFeeds.data.total_items}</span> items
            {fetchFeeds.data.timestamp ? ` · ${fetchFeeds.data.timestamp}` : ''}
          </p>
        )}

        {stored.isLoading ? (
          <LoadingSpinner />
        ) : stored.isError ? (
          <p role="alert" className="text-sm text-destructive">
            {aiRequestErrorMessage(stored.error, "Couldn't load feed items.")}
          </p>
        ) : total === 0 ? (
          <p className="text-sm text-muted-foreground">No feed items stored yet. Fetch feeds to add some.</p>
        ) : (
          <div className="space-y-3">
            <Select
              id="threat-intel-item"
              label="Feed item"
              placeholder="Select an item for a deep-dive"
              value={selected ? selectedId : ''}
              onChange={(e) => setSelectedId(e.target.value)}
              options={items.map((item) => ({ value: item.id, label: optionLabel(item) }))}
            />
            {total > PAGE_SIZE && (
              <Pagination
                page={page}
                pages={Math.ceil(total / PAGE_SIZE)}
                total={total}
                onPageChange={changePage}
              />
            )}
            {selected && <ItemDetails item={selected} />}
            {blocked && (
              <p id="threat-intel-blocked" className="text-sm text-destructive">
                This item can't be sent to an AI provider. Only TLP:CLEAR and TLP:GREEN items can be sent.
              </p>
            )}
          </div>
        )}

        <div className="space-y-2">
          <p id="threat-intel-destination" className="text-sm text-muted-foreground">
            Clicking Generate sends this feed item to the configured research model, and the result to the
            writer model.
          </p>
          <Button
            variant="outline"
            aria-describedby={blocked ? 'threat-intel-destination threat-intel-blocked' : 'threat-intel-destination'}
            disabled={!selected || blocked || isGenerating}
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
      {/* Always present so screen readers announce the change of text. */}
      <div role="status" className="break-words text-sm">
        {run?.status === 'pending' && (
          <p className="text-muted-foreground">
            Generating a report for “{title}”. This can take several minutes.
          </p>
        )}
        {run?.status === 'success' && run.data && (
          <p className="text-success-ink">
            Report saved:{' '}
            <Link to={entityDetailPath('/reports', run.data.report_id) ?? '/reports'} className={linkClass}>
              {run.data.title}
            </Link>
          </p>
        )}
      </div>
      {run?.status === 'error' && (
        <div role="alert" className="break-words text-sm text-destructive">
          {isOutcomeUnknown(run.error) ? (
            <p>
              The connection ended before the result for “{title}” arrived. The report may still be being saved. Check{' '}
              <Link to="/reports" className={linkClass}>
                Reports
              </Link>{' '}
              before retrying.
            </p>
          ) : (
            <p>
              Couldn't generate a report for “{title}”. {generateErrorMessage(run.error)}
            </p>
          )}
        </div>
      )}
    </>
  )
}
