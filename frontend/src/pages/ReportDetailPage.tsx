import { useRef, useState, useEffect } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  ArrowLeft,
  DownloadSimple,
  LinkSimple,
  Paperclip,
  PencilSimple,
  Robot,
  Trash,
  UploadSimple,
  X,
  MagnifyingGlass,
} from '@phosphor-icons/react'
import {
  useReport,
  useUpdateReport,
  useDeleteReport,
  useUploadReportAttachment,
  useRemoveReportAttachment,
  useLinkReportObservable,
  useUnlinkReportObservable,
  useExtractReportIndicators,
  useSetReportTags,
} from '@/hooks/useReports'
import { useObservables } from '@/hooks/useObservables'
import { downloadReportAttachment } from '@/api/reports'
import { useAuth } from '@/contexts/AuthContext'
import { useToast } from '@/contexts/ToastContext'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import { EmptyState } from '@/components/common/EmptyState'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Dialog } from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import {
  ReportContent,
  ReportSummary,
  formatProvenance,
  isSafeHttpUrl,
} from '@/components/reports/ReportContent'
import { ReportForm } from '@/components/reports/ReportForm'
import { TlpBadge } from '@/components/common/TlpBadge'
import { TagChips } from '@/components/common/TagChips'
import { TagEditor } from '@/components/common/TagEditor'
import { IndicatorImportReview } from '@/components/reports/IndicatorImportReview'
import { formatDate, typeLabels } from '@/lib/utils'
import { apiErrorMessage } from '@/lib/apiError'
import { entityDetailPath } from '@/lib/safeAppPath'
import type { AiKev, KevResult, ReportCreate } from '@/types/report'
import type { ExtractionPreview } from '@/types/reportIocExtraction'

const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

const KEV_CATALOG_URL = 'https://www.cisa.gov/known-exploited-vulnerabilities-catalog'

function kevLine(result: KevResult): string {
  if (result.status === 'not_checked') return `${result.cve}: not checked`
  if (result.status === 'not_listed') return `${result.cve}: not listed`
  const details = [
    result.date_added && `added ${result.date_added}`,
    result.due_date && `due ${result.due_date}`,
    result.ransomware && `ransomware use ${result.ransomware.toLowerCase()}`,
  ].filter(Boolean)
  return [`${result.cve}: listed`, ...details].join(', ')
}

/** Looked up by the server when the report was generated, never taken from the report's text. */
function AiKevStatus({ kev }: { kev: AiKev }) {
  return (
    <div role="group" aria-labelledby="ai-kev-title" className="mt-3">
      <p id="ai-kev-title" className="text-xs text-muted-foreground">
        CISA KEV
      </p>
      {kev.status === 'no_cve' ? (
        <p className="text-sm">No CVE in this item</p>
      ) : (
        <>
          <ul className="mt-1 space-y-1 text-sm">
            {kev.results.map((result) => (
              <li key={result.cve} className={result.status === 'listed' ? 'font-medium text-destructive' : undefined}>
                {kevLine(result)}
              </li>
            ))}
            {kev.omitted > 0 && <li>{`${kev.omitted} more CVEs not checked`}</li>}
          </ul>
          <p className="mt-1 text-xs text-muted-foreground">
            <a
              href={KEV_CATALOG_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="text-primary underline-offset-2 hover:underline"
            >
              {kev.catalog_version ? `KEV catalog ${kev.catalog_version}` : 'KEV catalog'}
            </a>
            {kev.date_released && `, released ${kev.date_released.slice(0, 10)}`}
            {kev.fetched_at && `, downloaded ${formatDate(kev.fetched_at)}`}
            . Checked by this application; the report text may differ.
          </p>
        </>
      )}
    </div>
  )
}

/** Recorded by the server from the research tools' results, never from the report's text. */
function AiSources({ sources }: { sources: string[] }) {
  return (
    <div className="mt-3">
      <p id="ai-sources-title" className="text-xs text-muted-foreground">
        Sources retrieved during research
      </p>
      {sources.length === 0 ? (
        <p className="text-sm">No page was opened or cited</p>
      ) : (
        <ul aria-labelledby="ai-sources-title" className="mt-1 space-y-1 text-sm">
          {sources.map((url) => (
            <li key={url} className="break-all">
              {isSafeHttpUrl(url) ? (
                <a
                  href={url}
                  target="_blank"
                  rel="noopener noreferrer nofollow"
                  className="text-primary underline-offset-2 hover:underline"
                >
                  {url}
                </a>
              ) : (
                url
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export default function ReportDetailPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const { isAdmin } = useAuth()
  const { toast } = useToast()
  const fileInputRef = useRef<HTMLInputElement>(null)

  const { data: report, isLoading, error } = useReport(id ?? null)
  const updateReport = useUpdateReport()
  const deleteReport = useDeleteReport()
  const uploadAttachment = useUploadReportAttachment()
  const removeAttachment = useRemoveReportAttachment()
  const linkObservable = useLinkReportObservable()
  const unlinkObservable = useUnlinkReportObservable()
  const extractIndicators = useExtractReportIndicators()
  const setReportTagsMutation = useSetReportTags()

  const [tagDraft, setTagDraft] = useState<string[]>([])

  const [showEdit, setShowEdit] = useState(false)
  const [showDelete, setShowDelete] = useState(false)
  const [showRemoveAttachment, setShowRemoveAttachment] = useState(false)
  const [linkQuery, setLinkQuery] = useState('')
  const [showLinkSearch, setShowLinkSearch] = useState(false)
  const [importPreview, setImportPreview] = useState<ExtractionPreview | null>(null)
  const [showImportReview, setShowImportReview] = useState(false)

  useEffect(() => {
    if (report) setTagDraft(report.tags ?? [])
  }, [report?.id, report?.tags])

  const linkSearchActive = showLinkSearch && linkQuery.trim().length > 0
  const { data: searchResults } = useObservables(
    { q: linkQuery.trim(), page: 1, size: 5 },
    { enabled: linkSearchActive },
  )

  const handleDownload = async () => {
    if (!report) return
    try {
      const blob = await downloadReportAttachment(report.id)
      const filename = report.attachment?.original_filename ?? 'attachment'
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = filename
      a.rel = 'noopener noreferrer'
      document.body.appendChild(a)
      a.click()
      a.remove()
      setTimeout(() => URL.revokeObjectURL(url), 0)
    } catch (err) {
      toast(apiErrorMessage(err, 'Failed to download attachment'), 'error')
    }
  }

  const handleUpload = (file: File | undefined) => {
    if (!report || !file) return
    if (file.size > MAX_ATTACHMENT_BYTES) {
      toast('File must be 20 MiB or smaller', 'error')
      if (fileInputRef.current) fileInputRef.current.value = ''
      return
    }
    uploadAttachment.mutate(
      { id: report.id, file },
      {
        onSuccess: () => toast('Attachment uploaded', 'success'),
        onError: (err) => toast(apiErrorMessage(err, 'Upload failed'), 'error'),
      },
    )
    if (fileInputRef.current) fileInputRef.current.value = ''
  }

  const handleRemoveAttachment = () => {
    if (!report) return
    removeAttachment.mutate(report.id, {
      onSuccess: () => {
        toast('Attachment removed', 'success')
        setShowRemoveAttachment(false)
      },
      onError: (err) =>
        toast(apiErrorMessage(err, 'Failed to remove attachment'), 'error'),
    })
  }

  const handleEdit = (payload: ReportCreate) => {
    if (!report) return
    updateReport.mutate(
      { id: report.id, data: payload },
      {
        onSuccess: () => {
          toast('Report updated', 'success')
          setShowEdit(false)
        },
        onError: (err) => toast(apiErrorMessage(err, 'Failed to update report'), 'error'),
      },
    )
  }

  const handleDelete = () => {
    if (!report) return
    deleteReport.mutate(report.id, {
      onSuccess: () => {
        toast('Report deleted', 'success')
        navigate('/reports')
      },
      onError: (err) => toast(apiErrorMessage(err, 'Failed to delete report'), 'error'),
    })
  }

  const handleLink = (observableId: string) => {
    if (!report) return
    linkObservable.mutate(
      { reportId: report.id, observableId },
      {
        onSuccess: () => {
          toast('Observable linked', 'success')
          setLinkQuery('')
          setShowLinkSearch(false)
        },
        onError: (err) => toast(apiErrorMessage(err, 'Failed to link observable'), 'error'),
      },
    )
  }

  const handleUnlink = (observableId: string) => {
    if (!report) return
    unlinkObservable.mutate(
      { reportId: report.id, observableId },
      {
        onSuccess: () => toast('Observable unlinked', 'success'),
        onError: (err) => toast(apiErrorMessage(err, 'Failed to unlink observable'), 'error'),
      },
    )
  }

  const handleExtractIndicators = () => {
    if (!report) return
    extractIndicators.mutate(report.id, {
      onSuccess: (preview) => {
        setImportPreview(preview)
        setShowImportReview(true)
      },
      onError: (err) => toast(apiErrorMessage(err, 'Failed to extract indicators'), 'error'),
    })
  }

  const closeImportReview = () => {
    setShowImportReview(false)
    setImportPreview(null)
  }

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-24">
        <LoadingSpinner size="lg" />
      </div>
    )
  }

  if (error || !report) {
    return (
      <EmptyState
        className="[&_h3]:text-destructive"
        title="Failed to load report"
        description={error instanceof Error ? error.message : 'Report not found'}
      />
    )
  }

  const safeSourceUrl = isSafeHttpUrl(report.source_url) ? report.source_url : null

  return (
    <div className="space-y-4">
      <Link
        to="/reports"
        className="inline-flex items-center gap-1.5 text-sm text-muted-foreground transition-colors hover:text-foreground"
      >
        <ArrowLeft size={14} />
        Reports
      </Link>

      <Card>
        <CardContent className="space-y-4 p-5">
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0 flex-1">
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <Badge variant="outline" className="capitalize">
                  {report.origin}
                </Badge>
                {report.is_ai_generated && (
                  <Badge variant="secondary">
                    <Robot size={12} aria-hidden="true" />
                    AI-generated
                  </Badge>
                )}
                <TlpBadge tlp={report.tlp} />
              </div>
              <h2 className="text-xl font-semibold leading-tight">{report.title}</h2>
              {report.summary && (
                <ReportSummary summary={report.summary} markdown={report.is_ai_generated} />
              )}
              <div className="mt-3">
                <TagChips tags={report.tags ?? []} emptyLabel="No tags" />
              </div>
            </div>
            {isAdmin && (
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={extractIndicators.isPending}
                  onClick={handleExtractIndicators}
                >
                  <MagnifyingGlass size={14} />
                  {extractIndicators.isPending ? 'Extracting…' : 'Extract indicators'}
                </Button>
                <Button variant="outline" size="sm" onClick={() => setShowEdit(true)}>
                  <PencilSimple size={14} />
                  Edit
                </Button>
                <Button variant="destructive" size="sm" onClick={() => setShowDelete(true)}>
                  <Trash size={14} />
                  Delete
                </Button>
              </div>
            )}
          </div>

          <div className="grid gap-3 rounded-lg border border-border bg-surface2 p-4 sm:grid-cols-2">
            <div>
              <p className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Source / author
              </p>
              <p className="mt-1 text-sm">{report.source_name ?? '—'}</p>
            </div>
            <div>
              <p className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Published
              </p>
              <p className="mt-1 font-mono text-sm">{formatDate(report.published_at)}</p>
            </div>
            <div>
              <p className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Created
              </p>
              <p className="mt-1 font-mono text-sm">{formatDate(report.created_at)}</p>
              {report.created_by && (
                <p className="text-xs text-muted-foreground">by {report.created_by}</p>
              )}
            </div>
            <div>
              <p className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Updated
              </p>
              <p className="mt-1 font-mono text-sm">{formatDate(report.updated_at)}</p>
            </div>
            {safeSourceUrl && (
              <div className="sm:col-span-2">
                <p className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                  Source URL
                </p>
                <a
                  href={safeSourceUrl}
                  target="_blank"
                  rel="noopener noreferrer nofollow"
                  className="mt-1 inline-block break-all text-sm text-primary underline-offset-2 hover:underline"
                >
                  {safeSourceUrl}
                </a>
              </div>
            )}
          </div>

          {report.is_ai_generated && (
            <div className="rounded-lg border border-border bg-surface2 p-4">
              <p className="mb-3 text-xs font-medium uppercase tracking-wide text-muted-foreground">
                AI provenance
              </p>
              <dl className="grid gap-2 sm:grid-cols-3">
                <div>
                  <dt className="text-xs text-muted-foreground">Provider</dt>
                  <dd className="text-sm">{formatProvenance(report.ai_provider)}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Model</dt>
                  <dd className="text-sm">{formatProvenance(report.ai_model)}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Generated at</dt>
                  <dd className="text-sm">
                    {report.ai_generated_at ? formatDate(report.ai_generated_at) : 'Unknown'}
                  </dd>
                </div>
              </dl>
              {report.ai_kev && <AiKevStatus kev={report.ai_kev} />}
              {report.ai_sources && <AiSources sources={report.ai_sources} />}
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="p-5">
        <h3 className="mb-3 text-sm font-semibold">Content</h3>
        <ReportContent content={report.content} contentFormat={report.content_format} />
      </Card>

      <Card className="p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Attachment</h3>
          {isAdmin && (
            <div className="flex flex-wrap gap-2">
              <input
                ref={fileInputRef}
                type="file"
                className="sr-only"
                accept=".pdf,.md,.markdown,.txt"
                onChange={(e) => handleUpload(e.target.files?.[0])}
              />
              <Button
                variant="outline"
                size="sm"
                disabled={uploadAttachment.isPending}
                onClick={() => fileInputRef.current?.click()}
              >
                <UploadSimple size={14} />
                {report.attachment ? 'Replace' : 'Upload'}
              </Button>
              {report.attachment && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={removeAttachment.isPending}
                  onClick={() => setShowRemoveAttachment(true)}
                >
                  <X size={14} />
                  Remove
                </Button>
              )}
            </div>
          )}
        </div>
        {report.attachment ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <TlpBadge tlp={report.tlp} />
              <p className="text-xs text-muted-foreground">
                RED attachments can&apos;t be downloaded with API keys.
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-3 rounded-lg border border-border bg-surface2 p-4">
            <Paperclip size={18} className="text-muted-foreground" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <p className="truncate font-medium">{report.attachment.original_filename}</p>
              <p className="text-xs text-muted-foreground">
                {formatBytes(report.attachment.size_bytes)} · {report.attachment.content_type}
              </p>
            </div>
            <Button variant="brand" size="sm" onClick={handleDownload}>
              <DownloadSimple size={14} />
              Download
            </Button>
          </div>
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">No attachment.</p>
        )}
      </Card>

      {isAdmin && (
        <Card className="p-5">
          <h3 className="mb-3 text-sm font-semibold">Tags</h3>
          <TagEditor
            tags={tagDraft}
            onChange={setTagDraft}
            onSave={() => {
              if (!report) return
              setReportTagsMutation.mutate(
                { reportId: report.id, tags: tagDraft },
                {
                  onSuccess: () => toast('Tags updated', 'success'),
                  onError: (err) =>
                    toast(apiErrorMessage(err, 'Failed to update tags'), 'error'),
                },
              )
            }}
            isSaving={setReportTagsMutation.isPending}
          />
        </Card>
      )}

      <Card className="p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Linked observables</h3>
          {isAdmin && (
            <Button variant="outline" size="sm" onClick={() => setShowLinkSearch((v) => !v)}>
              <LinkSimple size={14} />
              Link observable
            </Button>
          )}
        </div>

        {isAdmin && showLinkSearch && (
          <div className="mb-4 space-y-2 rounded-lg border border-border bg-surface2 p-4">
            <Input
              label="Search observables"
              value={linkQuery}
              onChange={(e) => setLinkQuery(e.target.value)}
              placeholder="Search by value…"
            />
            {searchResults?.items.map((obs) => {
              const linked = report.observables.some((o) => o.id === obs.id)
              return (
                <div
                  key={obs.id}
                  className="flex items-center justify-between gap-2 rounded-md border border-border bg-background px-3 py-2"
                >
                  <span className="min-w-0 truncate font-mono text-sm">{obs.value}</span>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={linked || linkObservable.isPending}
                    onClick={() => handleLink(obs.id)}
                  >
                    {linked ? 'Linked' : 'Link'}
                  </Button>
                </div>
              )
            })}
          </div>
        )}

        {report.observables.length === 0 ? (
          <p className="text-sm text-muted-foreground">No linked observables.</p>
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {report.observables.map((obs) => (
              <li key={obs.id} className="flex flex-wrap items-center gap-2 px-3 py-2.5">
                <Link
                  to={entityDetailPath('/observables', obs.id) ?? '/observables'}
                  className="min-w-0 flex-1 font-mono text-sm hover:text-primary"
                >
                  {obs.value}
                </Link>
                <span className="text-xs text-muted-foreground">
                  {typeLabels[obs.type] ?? obs.type} · {obs.confidence_score}
                </span>
                {isAdmin && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-8 w-8 px-0"
                    aria-label={`Unlink ${obs.value}`}
                    onClick={() => handleUnlink(obs.id)}
                  >
                    <X size={14} />
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Dialog open={showEdit} onClose={() => setShowEdit(false)} title="Edit report">
        <ReportForm
          initial={report}
          onSubmit={handleEdit}
          onCancel={() => setShowEdit(false)}
          isLoading={updateReport.isPending}
          isAdmin={isAdmin}
        />
      </Dialog>

      <Dialog
        open={showRemoveAttachment}
        onClose={() => setShowRemoveAttachment(false)}
        title="Remove attachment"
      >
        <p className="text-sm text-muted-foreground">
          Remove the attachment from{' '}
          <span className="font-medium text-foreground">{report.title}</span>? The file will be
          deleted from storage.
        </p>
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="outline" onClick={() => setShowRemoveAttachment(false)}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            disabled={removeAttachment.isPending}
            onClick={handleRemoveAttachment}
          >
            {removeAttachment.isPending ? 'Removing…' : 'Remove attachment'}
          </Button>
        </div>
      </Dialog>

      <Dialog open={showDelete} onClose={() => setShowDelete(false)} title="Delete report">
        <p className="text-sm text-muted-foreground">
          Permanently delete <span className="font-medium text-foreground">{report.title}</span>?
          This removes the attachment and observable links.
        </p>
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="outline" onClick={() => setShowDelete(false)}>
            Cancel
          </Button>
          <Button variant="destructive" disabled={deleteReport.isPending} onClick={handleDelete}>
            {deleteReport.isPending ? 'Deleting…' : 'Delete report'}
          </Button>
        </div>
      </Dialog>

      {importPreview && (
        <IndicatorImportReview
          open={showImportReview}
          onClose={closeImportReview}
          preview={importPreview}
        />
      )}
    </div>
  )
}
