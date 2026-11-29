import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider, onlineManager } from '@tanstack/react-query'
import { AxiosError, type AxiosResponse } from 'axios'
import { ThreatIntelPanel } from './ThreatIntelPanel'
import * as threatIntelApi from '@/api/threatIntel'
import type { GenerateReportResponse, ThreatIntelItem } from '@/api/threatIntel'
import { AI_ERROR_MESSAGES } from '@/lib/aiErrors'

vi.mock('@/api/threatIntel', () => ({
  fetchThreatIntelFeeds: vi.fn(),
  generateThreatIntelReport: vi.fn(),
  listThreatIntelItems: vi.fn(),
  listThreatIntelSkills: vi.fn(),
}))

const mockToast = vi.fn()
vi.mock('@/contexts/ToastContext', () => ({
  useToast: () => ({ toast: mockToast }),
}))

const api = vi.mocked(threatIntelApi)

function item(overrides: Partial<ThreatIntelItem> = {}): ThreatIntelItem {
  return {
    id: 'item-1',
    source_name: 'CISA Alerts',
    item_type: 'advisory',
    cve_id: null,
    title: 'Example advisory',
    link: 'https://example.com/advisory',
    description: 'A short description.',
    severity: 'HIGH',
    cvss_score: 8.1,
    published: '2026-11-28',
    tlp: 'clear',
    fetched_at: '2026-11-29T10:00:00Z',
    ...overrides,
  }
}

function stored(...items: ThreatIntelItem[]) {
  api.listThreatIntelItems.mockResolvedValue({ items, total: items.length, page: 1, size: 50 })
}

const GENERATED: GenerateReportResponse = {
  report_id: 'rep-1',
  item_id: 'item-1',
  title: 'Deep dive',
}

function httpError(status: number, data: unknown) {
  return new AxiosError('Request failed', 'ERR_BAD_RESPONSE', undefined, undefined, {
    status,
    data,
  } as AxiosResponse)
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((r) => {
    resolve = r
  })
  return { promise, resolve }
}

function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

function renderPanel(client = newClient()) {
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ThreatIntelPanel />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...view, client }
}

const generateButton = () =>
  screen.getByRole('button', { name: /^generat/i }) as HTMLButtonElement

async function select(id = 'item-1') {
  fireEvent.change(await screen.findByLabelText('Feed item'), { target: { value: id } })
}

async function generateFailure(error: unknown) {
  api.generateThreatIntelReport.mockRejectedValue(error)
  renderPanel()
  await select()
  fireEvent.click(generateButton())
  return screen.findByRole('alert')
}

beforeEach(() => {
  api.listThreatIntelSkills.mockResolvedValue([])
  stored(item())
})

afterEach(() => {
  cleanup()
  vi.resetAllMocks()
  onlineManager.setOnline(true)
})

describe('stored items', () => {
  it('lists stored items on load, without a fetch', async () => {
    renderPanel()
    expect(await screen.findByRole('option', { name: /Example advisory/ })).toBeTruthy()
    expect(api.listThreatIntelItems).toHaveBeenCalledWith(1, 50)
    expect(api.fetchThreatIntelFeeds).not.toHaveBeenCalled()
  })

  it('shows the source name, type and marking of the selected item', async () => {
    renderPanel()
    await select()
    expect(screen.getByText('CISA Alerts')).toBeTruthy()
    expect(screen.getByText('advisory')).toBeTruthy()
    expect(screen.getByText('TLP:CLEAR')).toBeTruthy()
  })

  it('says so when nothing is stored', async () => {
    stored()
    renderPanel()
    expect(await screen.findByText(/No feed items stored yet/)).toBeTruthy()
  })

  it('shows why the items could not be loaded', async () => {
    api.listThreatIntelItems.mockRejectedValue(httpError(403, { detail: 'Admin access required' }))
    renderPanel()
    expect((await screen.findByRole('alert')).textContent).toBe('Admin access required')
  })

  it('pages through items and drops the selection', async () => {
    api.listThreatIntelItems.mockImplementation(async (page) => ({
      items: [item({ id: `item-${page}`, title: `From page ${page}` })],
      total: 51,
      page,
      size: 50,
    }))
    renderPanel()
    await select()
    expect(generateButton().disabled).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect(await screen.findByRole('option', { name: /From page 2/ })).toBeTruthy()
    expect(api.listThreatIntelItems).toHaveBeenLastCalledWith(2, 50)
    expect(generateButton().disabled).toBe(true)
  })

  it('refreshes the list after a fetch', async () => {
    stored()
    api.fetchThreatIntelFeeds.mockImplementation(async () => {
      stored(item({ title: 'Newly fetched' }))
      return {
        timestamp: '2026-11-29T10:00:00Z',
        total_items: 1,
        summary: { by_source: {}, by_type: {}, by_severity: {} },
        items: [],
      }
    })
    renderPanel()
    await screen.findByText(/No feed items stored yet/)
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByRole('option', { name: /Newly fetched/ })).toBeTruthy()
  })

  it.each([
    [500, 'Threat-intel data directory is not writable (Permission denied).'],
    [409, 'A feed fetch is already in progress.'],
  ])('keeps the reason for a fetch failure (%i) visible', async (status, detail) => {
    api.fetchThreatIntelFeeds.mockRejectedValue(httpError(status, { detail }))
    renderPanel()
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect((await screen.findByRole('alert')).textContent).toBe(detail)
  })
})

describe('untrusted item text', () => {
  it('renders markup in item text literally', async () => {
    const markup = '<img src=x onerror="alert(1)"><b>bold</b>'
    stored(item({ title: markup, description: markup, source_name: '<i>src</i>' }))
    const { container } = renderPanel()
    await select()
    expect(container.querySelector('img, b, i')).toBeNull()
    expect(screen.getAllByText(markup).length).toBeGreaterThan(0)
  })

  it.each(['https://example.com/a', 'http://example.com/a'])('links to %s safely', async (link) => {
    stored(item({ link }))
    renderPanel()
    await select()
    const anchor = screen.getByRole('link', { name: /example\.com/ })
    expect(anchor.getAttribute('href')).toBe(link)
    expect(anchor.getAttribute('rel')).toBe('noopener noreferrer')
  })

  it.each([
    'javascript:alert(1)',
    ' JaVaScRiPt:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'ftp://example.com/a',
    '/relative',
    '//example.com/a',
    'not a url',
    null,
  ])('does not link to %s', async (link) => {
    stored(item({ link }))
    const { container } = renderPanel()
    await select()
    expect(screen.getByText('A short description.')).toBeTruthy()
    expect(container.querySelector('a')).toBeNull()
  })
})

describe('sharing', () => {
  it.each([null, 'amber', 'amber+strict', 'red'] as const)(
    'disables Generate and says why for tlp %s',
    async (tlp) => {
      stored(item({ tlp }))
      renderPanel()
      await select()
      expect(generateButton().disabled).toBe(true)
      expect(screen.getByText(/Only TLP:CLEAR and TLP:GREEN items can be sent/)).toBeTruthy()
      fireEvent.click(generateButton())
      expect(api.generateThreatIntelReport).not.toHaveBeenCalled()
    },
  )

  it.each(['clear', 'green'] as const)('enables Generate for tlp %s', async (tlp) => {
    stored(item({ tlp }))
    renderPanel()
    await select()
    expect(generateButton().disabled).toBe(false)
    expect(screen.queryByText(/Only TLP:CLEAR/)).toBeNull()
  })

  it('says before Generate where the item and the result go', async () => {
    renderPanel()
    await select()
    const note = screen.getByText(
      'Clicking Generate sends this feed item to the configured research model, and the result to the writer model.',
    )
    expect(note.compareDocumentPosition(generateButton())).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
    expect(generateButton().getAttribute('aria-describedby')).toBe(note.id)
  })
})

describe('generate', () => {
  it('needs an explicit selection', async () => {
    renderPanel()
    await screen.findByRole('option', { name: /Example advisory/ })
    expect(generateButton().disabled).toBe(true)
  })

  it('produces the report with one click, sending only the item id', async () => {
    api.generateThreatIntelReport.mockResolvedValue(GENERATED)
    const { client } = renderPanel()
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    await select()
    fireEvent.click(generateButton())

    const link = await screen.findByRole('link', { name: 'Deep dive' })
    expect(link.getAttribute('href')).toBe('/reports/rep-1')
    expect(api.generateThreatIntelReport.mock.calls).toEqual([['item-1']])
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['reports'] })
  })

  it('sends once for a double click in the same tick', async () => {
    api.generateThreatIntelReport.mockReturnValue(deferred<GenerateReportResponse>().promise)
    renderPanel()
    await select()
    const button = generateButton()
    act(() => {
      button.click()
      button.click()
    })
    await waitFor(() => expect(generateButton().disabled).toBe(true))
    expect(api.generateThreatIntelReport).toHaveBeenCalledTimes(1)
  })

  it('shows what is pending until the report is saved', async () => {
    const run = deferred<GenerateReportResponse>()
    api.generateThreatIntelReport.mockReturnValue(run.promise)
    renderPanel()
    await select()
    fireEvent.click(generateButton())
    const status = await screen.findByText(/Generating a report for “Example advisory”/)
    expect(status.textContent).toMatch(/several minutes/)
    expect(status.closest('[role="status"]')).toBeTruthy()
    expect(generateButton().textContent).toBe('Generating…')

    await act(async () => run.resolve(GENERATED))
    await waitFor(() => expect(screen.queryByText(/several minutes/)).toBeNull())
    expect(generateButton().disabled).toBe(false)
  })

  it('stays pending and blocked when the panel is left and reopened', async () => {
    const run = deferred<GenerateReportResponse>()
    api.generateThreatIntelReport.mockReturnValue(run.promise)
    const { client, unmount } = renderPanel()
    await select()
    fireEvent.click(generateButton())
    await screen.findByText(/several minutes/)
    unmount()

    renderPanel(client)
    await select()
    expect(generateButton().disabled).toBe(true)
    await act(async () => run.resolve(GENERATED))
    expect(await screen.findByRole('link', { name: 'Deep dive' })).toBeTruthy()
  })

  it('never queues a send for later while offline', async () => {
    api.generateThreatIntelReport.mockRejectedValue(
      new AxiosError('Network Error', AxiosError.ERR_NETWORK),
    )
    renderPanel()
    await select()
    act(() => onlineManager.setOnline(false))
    fireEvent.click(generateButton())
    expect(await screen.findByRole('alert')).toBeTruthy()
    expect(api.generateThreatIntelReport).toHaveBeenCalledTimes(1)
  })
})

describe('generate errors', () => {
  it.each([
    ['client timeout', new AxiosError('timeout of 600000ms exceeded', AxiosError.ECONNABORTED)],
    ['client timeout (ETIMEDOUT)', new AxiosError('timeout', AxiosError.ETIMEDOUT)],
    ['dropped connection', new AxiosError('Network Error', AxiosError.ERR_NETWORK)],
    ['proxy timeout', httpError(504, '<html>504 Gateway Time-out</html>')],
    ['proxy losing the backend', httpError(502, '<html>502 Bad Gateway</html>')],
  ])('warns that the report may still be being saved: %s', async (_name, error) => {
    const alert = await generateFailure(error)
    expect(alert.textContent).toMatch(/may still be being saved/)
    expect(alert.textContent).toMatch(/Check Reports before retrying/)
    expect(alert.textContent).not.toMatch(/html/i)
    expect(screen.getByRole('link', { name: 'Reports' }).getAttribute('href')).toBe('/reports')
  })

  const truncated =
    "The model's answer was cut off at the max_output_tokens limit, so no report was saved. " +
    'Raise max_output_tokens in the AI usage policy and try again.'

  it.each([
    ['truncated output', 502, truncated],
    ['a missing item', 404, 'Feed item not found'],
    ['a failed audit write', 503, 'Audit log unavailable'],
    ['a forbidden user', 403, 'Admin access required'],
  ])('shows the {detail} body for %s', async (_name, status, detail) => {
    const alert = await generateFailure(httpError(status, { detail }))
    expect(alert.textContent).toContain(detail)
    expect(alert.textContent).not.toMatch(/may still be being saved/)
  })

  it.each([
    ['sharing_forbidden', 403],
    ['budget_exceeded', 402],
    ['concurrency_limit', 429],
    ['timeout', 502],
  ] as const)('shows readable text for the {category, message} body %s', async (category, status) => {
    const alert = await generateFailure(httpError(status, { category, message: 'raw' }))
    expect(alert.textContent).toContain(AI_ERROR_MESSAGES[category])
    expect(alert.textContent).not.toMatch(/may still be being saved/)
  })

  it('explains a changed item without mentioning a preview', async () => {
    const alert = await generateFailure(
      httpError(403, { category: 'sharing_not_approved', message: 'raw' }),
    )
    expect(alert.textContent).toMatch(/feed item changed/i)
    expect(alert.textContent).not.toMatch(/preview/i)
  })

  it('points to the model settings when a model is not configured', async () => {
    const alert = await generateFailure(httpError(409, { category: 'not_configured', message: 'raw' }))
    expect(alert.textContent).toMatch(/research model and a writer model/i)
  })

  it('names the item that failed and allows a retry', async () => {
    const alert = await generateFailure(httpError(404, { detail: 'Feed item not found' }))
    expect(alert.textContent).toContain('“Example advisory”')
    expect(generateButton().disabled).toBe(false)
  })
})
