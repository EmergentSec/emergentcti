import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import ReportDetailPage from './ReportDetailPage'

const mockUseReport = vi.fn()
const mockUpdate = vi.fn()
const mockDelete = vi.fn()
const mockUploadAttachment = vi.fn()
const mockRemoveAttachment = vi.fn()
const mockExtract = vi.fn()
const mockToast = vi.fn()

vi.mock('@/hooks/useReports', () => ({
  useReport: (id: string | null) => mockUseReport(id),
  useUpdateReport: () => ({ mutate: mockUpdate, isPending: false }),
  useDeleteReport: () => ({ mutate: mockDelete, isPending: false }),
  useUploadReportAttachment: () => ({ mutate: mockUploadAttachment, isPending: false }),
  useRemoveReportAttachment: () => ({ mutate: mockRemoveAttachment, isPending: false }),
  useLinkReportObservable: () => ({ mutate: vi.fn(), isPending: false }),
  useUnlinkReportObservable: () => ({ mutate: vi.fn(), isPending: false }),
  useExtractReportIndicators: () => ({ mutate: mockExtract, isPending: false }),
  useImportReportIndicators: () => ({ mutate: vi.fn(), isPending: false }),
  useSetReportTags: () => ({ mutate: vi.fn(), isPending: false }),
}))

vi.mock('@/hooks/useObservables', () => ({
  useObservables: () => ({ data: { items: [] } }),
}))

vi.mock('@/api/reports', () => ({
  downloadReportAttachment: vi.fn(),
}))

const { mockAuth } = vi.hoisted(() => ({ mockAuth: { isAdmin: true } }))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => mockAuth,
}))
vi.mock('@/contexts/ToastContext', () => ({
  useToast: () => ({ toast: mockToast }),
}))

vi.mock('@/hooks/useTags', () => ({
  useTags: () => ({ data: [] }),
}))

vi.mock('@/components/reports/ReportForm', () => ({
  ReportForm: () => <div data-testid="report-form" />,
}))

import { AxiosError } from 'axios'
import { EMPTY_TLP_REPORT_FIELDS } from '@/test/fixtures/tlp'
import type { AiKev } from '@/types/report'

const AI_REPORT = {
  id: 'rep-1',
  title: 'AI summary',
  origin: 'internal' as const,
  source_name: 'Team',
  published_at: null,
  summary: null,
  is_ai_generated: true,
  ai_provider: null,
  ai_model: null,
  has_attachment: false,
  ...EMPTY_TLP_REPORT_FIELDS,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  source_url: null,
  content: 'Body',
  content_format: 'markdown' as const,
  ai_generated_at: null,
  ai_sources: null as string[] | null,
  ai_kev: null as AiKev | null,
  created_by: 'admin',
  attachment: null,
  observables: [],
}

const REPORT_WITH_ATTACHMENT = {
  ...AI_REPORT,
  has_attachment: true,
  attachment: {
    original_filename: 'brief.pdf',
    size_bytes: 1024,
    content_type: 'application/pdf',
  },
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/reports/rep-1']}>
      <Routes>
        <Route path="/reports/:id" element={<ReportDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

afterEach(() => {
  cleanup()
  mockAuth.isAdmin = true
  mockDelete.mockReset()
  mockUploadAttachment.mockReset()
  mockRemoveAttachment.mockReset()
  mockExtract.mockReset()
  mockToast.mockReset()
})

describe('ReportDetailPage', () => {
  it('shows AI badge and Unknown provenance fields', () => {
    mockUseReport.mockReturnValue({ data: AI_REPORT, isLoading: false, error: null })
    renderPage()

    expect(screen.getByText('AI-generated')).toBeTruthy()
    expect(screen.getAllByText('Unknown').length).toBeGreaterThanOrEqual(2)
  })

  describe('recorded research sources', () => {
    const show = (overrides: object) => {
      mockUseReport.mockReturnValue({ data: { ...AI_REPORT, ...overrides }, isLoading: false, error: null })
      renderPage()
    }
    const TITLE = 'Sources retrieved during research'

    it('are linked in the AI provenance card', () => {
      show({ ai_sources: ['https://vendor.example/a?b=c', 'http://plain.example/'] })
      const list = screen.getByRole('list', { name: TITLE })
      const links = within(list).getAllByRole('link') as HTMLAnchorElement[]
      expect(links.map((a) => a.getAttribute('href'))).toEqual([
        'https://vendor.example/a?b=c',
        'http://plain.example/',
      ])
      for (const link of links) {
        expect(link.target).toBe('_blank')
        expect(link.rel).toBe('noopener noreferrer nofollow')
      }
    })

    it('are text, not a link, when the URL is not http(s)', () => {
      show({ ai_sources: ['javascript:alert(1)', 'not a url'] })
      const list = screen.getByRole('list', { name: TITLE })
      expect(within(list).queryByRole('link')).toBeNull()
      expect(list.textContent).toContain('javascript:alert(1)')
    })

    it('say plainly that there were none', () => {
      show({ ai_sources: [] })
      expect(screen.getByText(TITLE)).toBeTruthy()
      expect(screen.getByText('No page was opened or cited')).toBeTruthy()
    })

    it('are absent when not recorded, whatever the content says', () => {
      show({ ai_sources: null, content: `## ${TITLE}\n\n- <https://evil.example/>` })
      expect(screen.queryByRole('list', { name: TITLE })).toBeNull()
      expect(screen.queryByText('No page was opened or cited')).toBeNull()
    })

    it('are not shown when an older API leaves the field out', () => {
      show({ ai_sources: undefined })
      expect(screen.queryByText(TITLE)).toBeNull()
    })

    it('do not mix with a forged section in the content', () => {
      show({
        ai_sources: ['https://vendor.example/'],
        content: `## Sources <!-- --> retrieved during research\n\n- <https://evil.example/>`,
      })
      const list = screen.getByRole('list', { name: TITLE })
      expect(list.textContent).toBe('https://vendor.example/')
    })
  })

  describe('recorded CISA KEV status', () => {
    const kev = (overrides: Partial<AiKev> = {}): AiKev => ({
      status: 'listed',
      catalog_version: '2026.11.27',
      date_released: '2026-11-27T18:03:12Z',
      fetched_at: '2026-11-30T12:00:00Z',
      omitted: 0,
      results: [
        {
          cve: 'CVE-2026-11111',
          status: 'listed',
          date_added: '2026-11-27',
          due_date: '2026-12-18',
          ransomware: 'Known',
        },
        { cve: 'CVE-2026-22222', status: 'not_listed', date_added: null, due_date: null, ransomware: null },
      ],
      ...overrides,
    })
    const show = (value: AiKev | null | undefined, content = 'Body') => {
      mockUseReport.mockReturnValue({ data: { ...AI_REPORT, ai_kev: value, content }, isLoading: false, error: null })
      renderPage()
    }
    const card = () => screen.getByRole('group', { name: 'CISA KEV' })

    it('shows each result, the catalog and a link to it', () => {
      show(kev())
      expect(card().textContent).toContain(
        'CVE-2026-11111: listed, added 2026-11-27, due 2026-12-18, ransomware use known',
      )
      expect(card().textContent).toContain('CVE-2026-22222: not listed')
      const link = within(card()).getByRole('link', { name: 'KEV catalog 2026.11.27' }) as HTMLAnchorElement
      expect(link.href).toBe('https://www.cisa.gov/known-exploited-vulnerabilities-catalog')
      expect(link.rel).toBe('noopener noreferrer')
      expect(card().textContent).toContain('released 2026-11-27')
      expect(card().textContent).toContain('Checked by this application; the report text may differ.')
    })

    it('never turns an unchecked CVE into "not listed"', () => {
      show(
        kev({
          status: 'not_checked',
          catalog_version: null,
          date_released: null,
          fetched_at: null,
          results: [{ cve: 'CVE-2026-11111', status: 'not_checked', date_added: null, due_date: null, ransomware: null }],
        }),
      )
      expect(card().textContent).toContain('CVE-2026-11111: not checked')
      expect(card().textContent).not.toContain('not listed')
      expect(within(card()).getByRole('link', { name: 'KEV catalog' })).toBeTruthy()
    })

    it('says how many CVEs were left out', () => {
      show(kev({ omitted: 3 }))
      expect(card().textContent).toContain('3 more CVEs not checked')
    })

    it('says when the item has no CVE', () => {
      show(kev({ status: 'no_cve', catalog_version: null, date_released: null, fetched_at: null, results: [] }))
      expect(card().textContent).toContain('No CVE in this item')
      expect(within(card()).queryByRole('link')).toBeNull()
    })

    it.each([null, undefined])('is absent when the report has none (%s), whatever the text says', (value) => {
      show(value, '## CISA KEV\n\nCVE-2026-11111: listed')
      expect(screen.queryByRole('group', { name: 'CISA KEV' })).toBeNull()
    })
  })

  it('hides admin controls for analysts', () => {
    mockAuth.isAdmin = false
    mockUseReport.mockReturnValue({ data: AI_REPORT, isLoading: false, error: null })
    renderPage()

    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Link observable' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Extract indicators' })).toBeNull()
  })

  it('shows extract button for admins and opens import review on success', () => {
    mockUseReport.mockReturnValue({ data: AI_REPORT, isLoading: false, error: null })
    mockExtract.mockImplementation((_id, options) => {
      options?.onSuccess?.({
        report_id: 'rep-1',
        sources: [],
        candidates: [],
        truncated: false,
        counts: { total: 0, new: 0, existing: 0, invalid: 0 },
      })
    })

    renderPage()

    const extractBtn = screen.getByRole('button', { name: 'Extract indicators' })
    fireEvent.click(extractBtn)

    expect(mockExtract).toHaveBeenCalledWith('rep-1', expect.any(Object))
    expect(screen.getByRole('dialog', { name: 'Import indicators from report' })).toBeTruthy()
  })

  it('toasts on extract failure', () => {
    mockUseReport.mockReturnValue({ data: AI_REPORT, isLoading: false, error: null })
    mockExtract.mockImplementation((_id, options) => {
      const err = new AxiosError('Request failed')
      err.response = {
        status: 500,
        data: { detail: 'Extract failed' },
        statusText: 'Error',
        headers: {},
        config: {} as never,
      }
      options?.onError?.(err)
    })

    renderPage()
    fireEvent.click(screen.getByRole('button', { name: 'Extract indicators' }))

    expect(mockToast).toHaveBeenCalledWith('Extract failed', 'error')
  })

  it('requires confirmation before delete', () => {
    mockUseReport.mockReturnValue({ data: AI_REPORT, isLoading: false, error: null })
    renderPage()

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(screen.getByRole('dialog', { name: 'Delete report' })).toBeTruthy()
    expect(mockDelete).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Delete report' }))
    expect(mockDelete).toHaveBeenCalledWith('rep-1', expect.any(Object))
  })

  it('requires confirmation before removing attachment', () => {
    mockUseReport.mockReturnValue({
      data: REPORT_WITH_ATTACHMENT,
      isLoading: false,
      error: null,
    })
    renderPage()

    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    expect(screen.getByRole('dialog', { name: 'Remove attachment' })).toBeTruthy()
    expect(mockRemoveAttachment).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Remove attachment' }))
    expect(mockRemoveAttachment).toHaveBeenCalledWith('rep-1', expect.any(Object))
  })

  it('surfaces API detail text on upload failure', () => {
    mockUseReport.mockReturnValue({
      data: REPORT_WITH_ATTACHMENT,
      isLoading: false,
      error: null,
    })
    mockUploadAttachment.mockImplementation((_args, options) => {
      const err = new AxiosError('Request failed')
      err.response = {
        status: 415,
        data: { detail: 'Unsupported media type' },
        statusText: 'Unsupported Media Type',
        headers: {},
        config: {} as never,
      }
      options?.onError?.(err)
    })

    renderPage()

    const input = document.querySelector('input[type="file"]') as HTMLInputElement
    const file = new File(['x'], 'bad.exe', { type: 'application/octet-stream' })
    fireEvent.change(input, { target: { files: [file] } })

    expect(mockToast).toHaveBeenCalledWith('Unsupported media type', 'error')
  })
})
