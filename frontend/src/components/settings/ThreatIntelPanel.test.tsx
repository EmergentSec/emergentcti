import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider, onlineManager } from '@tanstack/react-query'
import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { ThreatIntelPanel } from './ThreatIntelPanel'
import client from '@/api/client'
import * as threatIntelApi from '@/api/threatIntel'
import type {
  FeedFetchResponse,
  GenerateReportResponse,
  ThreatIntelItem,
  ThreatIntelItemPage,
} from '@/api/threatIntel'
import { AI_ERROR_MESSAGES } from '@/lib/aiErrors'
import { RESEARCH_MODEL_UNSUPPORTED } from '@/lib/aiCopy'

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

function renderPanel(client = newClient(), researchWebSearch: boolean | null = true) {
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ThreatIntelPanel researchWebSearch={researchWebSearch} />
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

const itemSelect = () => screen.getByLabelText('Feed item') as HTMLSelectElement

/** The persistent outcome text of a failed run. */
const findFailure = () => screen.findByText(/^(Couldn't generate a report|No clear result came back) for/)

async function generateFailure(error: unknown) {
  api.generateThreatIntelReport.mockRejectedValue(error)
  renderPanel()
  await select()
  fireEvent.click(generateButton())
  return findFailure()
}

/** Every message of one toast type. */
const toasts = (type: string) => mockToast.mock.calls.filter((c) => c[1] === type).map((c) => c[0])

/** Text in a live region. Toasts (mocked here) are the only other announcer. */
const liveText = () =>
  Array.from(document.querySelectorAll('[role="alert"], [role="status"], [aria-live]'))
    .map((el) => el.textContent)
    .join(' ')

/** A failed token refresh: the POST itself was refused with 401. */
function refreshError(response?: { status: number; data: unknown }) {
  return new AxiosError(
    'Request failed',
    response ? AxiosError.ERR_BAD_RESPONSE : AxiosError.ERR_NETWORK,
    { url: '/auth/refresh' } as InternalAxiosRequestConfig,
    undefined,
    response as AxiosResponse | undefined,
  )
}

const FETCHED: FeedFetchResponse = {
  timestamp: '2026-11-29T10:00:00Z',
  total_items: 1,
  summary: { by_source: {}, by_type: {}, by_severity: {} },
  items: [],
}

function pagesOf(total: number) {
  api.listThreatIntelItems.mockImplementation(async (page) => ({
    items: [item({ id: `item-${page}`, title: `From page ${page}` })],
    total,
    page,
    size: 50,
  }))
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
      return FETCHED
    })
    renderPanel()
    await screen.findByText(/No feed items stored yet/)
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByRole('option', { name: /Newly fetched/ })).toBeTruthy()
  })

  it('refreshes the list after a failed fetch too', async () => {
    stored()
    api.fetchThreatIntelFeeds.mockImplementation(async () => {
      stored(item({ title: 'Stored before the failure' }))
      throw httpError(500, { detail: 'Items were stored, but the feed state could not be saved.' })
    })
    renderPanel()
    await screen.findByText(/No feed items stored yet/)
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByRole('option', { name: /Stored before the failure/ })).toBeTruthy()
  })

  it('returns to the first page after a fetch', async () => {
    pagesOf(51)
    api.fetchThreatIntelFeeds.mockResolvedValue(FETCHED)
    renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
    await screen.findByRole('option', { name: /From page 2/ })
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByRole('option', { name: /From page 1/ })).toBeTruthy()
    expect(screen.getByText(/Page 1 of 2/)).toBeTruthy()
  })

  it('keeps the current list on screen while the next page loads', async () => {
    const next = deferred<ThreatIntelItemPage>()
    api.listThreatIntelItems.mockImplementation(async (page) =>
      page === 1 ? { items: [item()], total: 51, page, size: 50 } : next.promise,
    )
    renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
    expect(await screen.findByText(/Page 2 of 2/)).toBeTruthy()
    expect(screen.getByRole('option', { name: /Example advisory/ })).toBeTruthy()
  })

  it('shortens very long titles in the list only', async () => {
    stored(item({ title: 'x'.repeat(500) }))
    renderPanel()
    await select()
    expect(screen.getByRole('option', { name: /^x+… \[HIGH\]$/ }).textContent!.length).toBeLessThan(150)
    expect(screen.getByText('x'.repeat(500))).toBeTruthy()
  })

  it('keeps the list and pager beside the error when a refetch fails, and can retry', async () => {
    pagesOf(51)
    const { client } = renderPanel()
    await select()
    api.listThreatIntelItems.mockRejectedValue(httpError(502, '<html>'))
    await act(() => client.invalidateQueries({ queryKey: ['threat-intel-items'] }))
    expect((await screen.findByRole('alert')).textContent).toBe("Couldn't load feed items.")
    // What can be sent is exactly what is shown.
    expect(itemSelect().value).toBe('item-1')
    expect(screen.getByText('TLP:CLEAR')).toBeTruthy()
    expect(generateButton().disabled).toBe(false)
    expect(screen.getByText(/Page 1 of 2/)).toBeTruthy()

    pagesOf(51)
    fireEvent.click(screen.getByRole('button', { name: 'Refresh list' }))
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  })

  it('can retry or leave a page that fails to load', async () => {
    pagesOf(101)
    renderPanel()
    await screen.findByRole('option', { name: /From page 1/ })
    api.listThreatIntelItems.mockRejectedValue(httpError(500, 'x'))
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    await screen.findByRole('alert')
    expect(generateButton().disabled).toBe(true)
    expect(screen.getByText(/Page 2 of 3/)).toBeTruthy()

    pagesOf(101)
    fireEvent.click(screen.getByRole('button', { name: 'Refresh list' }))
    expect(await screen.findByRole('option', { name: /From page 2/ })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Previous' }))
    expect(await screen.findByRole('option', { name: /From page 1/ })).toBeTruthy()
  })

  it('can go back when the list shrinks below the current page', async () => {
    pagesOf(51)
    const { client } = renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
    await screen.findByRole('option', { name: /From page 2/ })
    api.listThreatIntelItems.mockResolvedValue({ items: [], total: 50, page: 2, size: 50 })
    await act(() => client.invalidateQueries({ queryKey: ['threat-intel-items'] }))
    expect(await screen.findByText('No feed items on this page.')).toBeTruthy()
    pagesOf(50)
    fireEvent.click(screen.getByRole('button', { name: 'Previous' }))
    expect(await screen.findByRole('option', { name: /From page 1/ })).toBeTruthy()
  })

  it('can retry when the first load fails', async () => {
    api.listThreatIntelItems.mockRejectedValue(httpError(500, 'x'))
    renderPanel()
    await screen.findByRole('alert')
    expect(screen.queryByText(/No feed items stored yet/)).toBeNull()
    stored(item())
    fireEvent.click(screen.getByRole('button', { name: 'Refresh list' }))
    expect(await screen.findByRole('option', { name: /Example advisory/ })).toBeTruthy()
  })

  it.each([
    ['gateway timeout', httpError(504, '<html>504</html>')],
    ['dropped connection', new AxiosError('Network Error', AxiosError.ERR_NETWORK)],
    ['other proxy error', httpError(524, 'error code: 524')],
  ])('says a fetch may still be running after a %s', async (_name, error) => {
    api.fetchThreatIntelFeeds.mockRejectedValue(error)
    renderPanel()
    await screen.findByRole('option', { name: /Example advisory/ })
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    const text = await screen.findByText(/fetch may still be running/)
    expect(text.textContent).toMatch(/Refresh the list/)
    expect(toasts('error')).toEqual([text.textContent])

    stored(item({ title: 'Stored late' }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh list' }))
    expect(await screen.findByRole('option', { name: /Stored late/ })).toBeTruthy()
  })

  it('says the fetch did not start when the session could not be renewed', async () => {
    api.fetchThreatIntelFeeds.mockRejectedValue(refreshError())
    renderPanel()
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    const text = await screen.findByText(/session could not be renewed/)
    expect(text.textContent).toMatch(/not started/)
    expect(screen.queryByText(/may still be running/)).toBeNull()
  })

  it('does not repeat a fetch by itself', async () => {
    api.fetchThreatIntelFeeds.mockRejectedValue(httpError(500, { detail: 'Broken' }))
    renderPanel()
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    await screen.findByText('Broken')
    expect(api.fetchThreatIntelFeeds).toHaveBeenCalledTimes(1)
  })

  it.each([
    [500, 'Threat-intel data directory is not writable (Permission denied).'],
    [409, 'A feed fetch is already in progress.'],
  ])('keeps the reason for a fetch failure (%i) visible', async (status, detail) => {
    api.fetchThreatIntelFeeds.mockRejectedValue(httpError(status, { detail }))
    renderPanel()
    fireEvent.click(screen.getByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByText(detail)).toBeTruthy()
    expect(toasts('error')).toEqual([detail])
    expect(liveText()).not.toContain(detail)
  })
})

describe('selection', () => {
  const A = item({ id: 'a', title: 'Item A' })
  const B = item({ id: 'b', title: 'Item B' })

  it('never moves to another item when the selected one disappears', async () => {
    stored(A, B)
    const { client } = renderPanel()
    await select('b')
    expect(generateButton().disabled).toBe(false)
    stored(A)
    await act(() => client.invalidateQueries({ queryKey: ['threat-intel-items'] }))
    await waitFor(() => expect(screen.queryByRole('option', { name: /Item B/ })).toBeNull())
    expect(itemSelect().value).toBe('')
    expect(generateButton().disabled).toBe(true)
    fireEvent.click(generateButton())
    expect(api.generateThreatIntelReport).not.toHaveBeenCalled()
  })

  it('follows the selected item when the list reorders', async () => {
    api.generateThreatIntelReport.mockResolvedValue(GENERATED)
    stored(A, B)
    const { client } = renderPanel()
    await select('b')
    stored(item({ id: 'c', title: 'Item C' }), B, A)
    await act(() => client.invalidateQueries({ queryKey: ['threat-intel-items'] }))
    await screen.findByRole('option', { name: /Item C/ })
    fireEvent.click(generateButton())
    await screen.findByRole('link', { name: 'Deep dive' })
    expect(api.generateThreatIntelReport.mock.calls).toEqual([['b']])
  })

  it('blocks the selected item when a refetch tightens its marking', async () => {
    stored(A)
    const { client } = renderPanel()
    await select('a')
    stored({ ...A, tlp: 'red' })
    await act(() => client.invalidateQueries({ queryKey: ['threat-intel-items'] }))
    await screen.findByText('TLP:RED')
    expect(generateButton().disabled).toBe(true)
  })

  it('is dropped on a page change and does not come back with the page', async () => {
    pagesOf(51)
    renderPanel()
    await select('item-1')
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    await screen.findByRole('option', { name: /From page 2/ })
    fireEvent.click(screen.getByRole('button', { name: 'Previous' }))
    await screen.findByRole('option', { name: /From page 1/ })
    expect(itemSelect().value).toBe('')
    expect(generateButton().disabled).toBe(true)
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
      expect(screen.getByText(/Only TLP:CLEAR items can be researched/)).toBeTruthy()
      fireEvent.click(generateButton())
      expect(api.generateThreatIntelReport).not.toHaveBeenCalled()
    },
  )

  it('never treats a missing tlp key as shareable', async () => {
    const { tlp: _dropped, ...rest } = item()
    stored(rest as ThreatIntelItem)
    renderPanel()
    await select()
    expect(generateButton().disabled).toBe(true)
  })

  it('exposes the blocked reason on the select and in a live region', async () => {
    stored(item(), item({ id: 'red', title: 'Restricted', tlp: 'red' }))
    renderPanel()
    await select()
    const id = itemSelect().getAttribute('aria-describedby')!
    const region = document.getElementById(id)!
    // Mounted before it has text, so the change is announced.
    expect(region.getAttribute('role')).toBe('status')
    expect(region.textContent).toBe('')
    await select('red')
    expect(document.getElementById(id)).toBe(region)
    expect(region.textContent).toMatch(/Only TLP:CLEAR items can be researched/)
  })

  it('enables Generate for tlp clear', async () => {
    stored(item({ tlp: 'clear' }))
    renderPanel()
    await select()
    expect(generateButton().disabled).toBe(false)
    expect(screen.queryByText(/Only TLP:CLEAR/)).toBeNull()
  })

  it('disables Generate for tlp green and says that searching would leave the community', async () => {
    stored(item({ tlp: 'green' }))
    renderPanel()
    await select()
    expect(generateButton().disabled).toBe(true)
    const region = document.getElementById('threat-intel-blocked')!
    expect(region.textContent).toMatch(/TLP:GREEN/)
    expect(region.textContent).toMatch(/search service and to websites outside its community/)
  })

  it('says before Generate that the research model cannot search, and what to choose', async () => {
    renderPanel(newClient(), false)
    await select()
    expect(generateButton().disabled).toBe(true)
    expect(screen.getByText(RESEARCH_MODEL_UNSUPPORTED)).toBeTruthy()
    fireEvent.click(generateButton())
    expect(api.generateThreatIntelReport).not.toHaveBeenCalled()
  })

  it.each([true, null])('says nothing about the research model when it is %s', async (supported) => {
    renderPanel(newClient(), supported)
    await select()
    expect(screen.queryByText(RESEARCH_MODEL_UNSUPPORTED)).toBeNull()
    expect(generateButton().disabled).toBe(false)
  })

  it('says before Generate where the item and the result go', async () => {
    renderPanel()
    await select()
    const note = screen.getByText(
      /^Clicking Generate sends this feed item to the configured research model, which searches the web/,
    )
    expect(note.textContent).toMatch(/queries it derives from the item reach the provider's search service/)
    expect(note.textContent).toMatch(/websites it opens see the request/)
    expect(note.textContent).toMatch(/writer model, which has no web access/)
    expect(note.textContent).toMatch(/allowance, not a limit/)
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
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['ai-usage'] })
    expect(toasts('success')).toEqual(['Report saved: Deep dive'])
    expect(liveText()).not.toContain('Deep dive')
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
    expect(await findFailure()).toBeTruthy()
    expect(api.generateThreatIntelReport).toHaveBeenCalledTimes(1)
  })
})

describe('generate errors', () => {
  it('shows only the latest run', async () => {
    const failure = await generateFailure(httpError(404, { detail: 'Feed item not found' }))
    expect(failure.textContent).toContain('Feed item not found')
    api.generateThreatIntelReport.mockResolvedValue(GENERATED)
    fireEvent.click(generateButton())
    expect(await screen.findByRole('link', { name: 'Deep dive' })).toBeTruthy()
    expect(screen.queryByText(/Feed item not found/)).toBeNull()
  })

  it('refreshes AI usage after a failure, which may have been billed', async () => {
    api.generateThreatIntelReport.mockRejectedValue(httpError(502, { detail: 'No text' }))
    const { client } = renderPanel()
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    await select()
    fireEvent.click(generateButton())
    await findFailure()
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['ai-usage'] })
  })

  it.each([
    ['a known error', httpError(404, { detail: 'Feed item not found' })],
    ['an unknown outcome', httpError(504, '<html>')],
  ])('announces %s once, also after the panel is reopened', async (_name, error) => {
    api.generateThreatIntelReport.mockRejectedValue(error)
    const { client, unmount } = renderPanel()
    await select()
    fireEvent.click(generateButton())
    const text = (await findFailure()).textContent!
    expect(toasts('error')).toHaveLength(1)
    expect(text).toContain(toasts('error')[0])
    expect(liveText()).not.toContain('Example advisory')

    unmount()
    renderPanel(client)
    expect(await findFailure()).toBeTruthy()
    expect(toasts('error')).toHaveLength(1)
    expect(liveText()).not.toContain('Example advisory')
  })

  it.each([
    ['a dropped refresh', refreshError()],
    ['a proxy error on refresh', refreshError({ status: 503, data: '<html>' })],
    ['a refused refresh', refreshError({ status: 401, data: { detail: 'Invalid refresh token' } })],
  ])('says generation did not start after %s', async (_name, error) => {
    const failure = await generateFailure(error)
    expect(failure.textContent).toMatch(/session could not be renewed, so this was not started/)
    expect(failure.textContent).not.toMatch(/may still be being saved/)
  })

  it.each([
    ['client timeout', new AxiosError('timeout of 600000ms exceeded', AxiosError.ECONNABORTED)],
    ['client timeout (ETIMEDOUT)', new AxiosError('timeout', AxiosError.ETIMEDOUT)],
    ['dropped connection', new AxiosError('Network Error', AxiosError.ERR_NETWORK)],
    ['proxy timeout', httpError(504, '<html>504 Gateway Time-out</html>')],
    ['proxy losing the backend', httpError(502, '<html>502 Bad Gateway</html>')],
    ['unavailable backend', httpError(503, '<html>503 Service Unavailable</html>')],
    ['proxy 520', httpError(520, 'error code: 520')],
    ['proxy 522', httpError(522, 'error code: 522')],
    ['proxy 524', httpError(524, 'error code: 524')],
    ['proxy 408', httpError(408, '')],
    ['plain 500', httpError(500, 'Internal Server Error')],
    ['JSON that is not an API error', httpError(500, { detail: { x: 1 }, message: 'y' })],
    ['a non-HTTP failure', new Error('boom')],
  ])('warns that the report may still be being saved: %s', async (_name, error) => {
    const failure = await generateFailure(error)
    expect(failure.textContent).toMatch(/may still be being saved/)
    expect(failure.textContent).toMatch(/Check Reports before retrying/)
    expect(failure.textContent).not.toMatch(/html|error code|Internal/i)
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
    ['a validation error', 422, [{ msg: 'Input should be a valid UUID' }]],
  ])('shows the {detail} body for %s', async (_name, status, detail) => {
    const failure = await generateFailure(httpError(status, { detail }))
    expect(failure.textContent).toContain(typeof detail === 'string' ? detail : detail[0].msg)
    expect(failure.textContent).not.toMatch(/may still be being saved/)
  })

  it.each([
    ['sharing_forbidden', 403],
    ['web_research_unsupported', 409],
    ['web_research_restricted', 403],
    ['research_not_performed', 502],
    ['research_incomplete', 502],
    ['model_refused', 502],
    ['budget_exceeded', 402],
    ['concurrency_limit', 429],
    ['timeout', 502],
  ] as const)('shows readable text for the {category, message} body %s', async (category, status) => {
    const failure = await generateFailure(httpError(status, { category, message: 'raw' }))
    expect(failure.textContent).toContain(AI_ERROR_MESSAGES[category])
    expect(failure.textContent).not.toMatch(/may still be being saved/)
  })

  it('explains a marking in the research text, not in the item', async () => {
    const failure = await generateFailure(
      httpError(403, { category: 'sharing_forbidden', message: 'raw', reason: 'research_marking' }),
    )
    expect(failure.textContent).toContain(
      'The research text mentions a sharing marking, so no report was made. Generating again may work.',
    )
  })

  it('explains a changed item without mentioning a preview', async () => {
    const failure = await generateFailure(
      httpError(403, { category: 'sharing_not_approved', message: 'raw' }),
    )
    expect(failure.textContent).toMatch(/feed item changed/i)
    expect(failure.textContent).not.toMatch(/preview/i)
  })

  it('points to the model settings when a model is not configured', async () => {
    const failure = await generateFailure(httpError(409, { category: 'not_configured', message: 'raw' }))
    expect(failure.textContent).toMatch(/research model and a writer model/i)
  })

  it('names the item that failed and allows a retry', async () => {
    const failure = await generateFailure(httpError(404, { detail: 'Feed item not found' }))
    expect(failure.textContent).toContain('“Example advisory”')
    expect(generateButton().disabled).toBe(false)
  })
})

/** Runs the real API functions against a stubbed HTTP client. */
describe('a 200 response that is not what the API sends', () => {
  const saved = { ...GENERATED, report_id: '3f2b8c1e-5a4d-4e6f-8a7b-9c0d1e2f3a4b' }
  let actual: typeof threatIntelApi

  beforeEach(async () => {
    actual = await vi.importActual<typeof threatIntelApi>('@/api/threatIntel')
  })

  afterEach(() => vi.restoreAllMocks())

  it.each<[string, unknown]>([
    ['HTML', '<!doctype html>'],
    ['an empty body', ''],
    ['null', null],
    ['an empty object', {}],
    ['a missing report id', { ...saved, report_id: undefined }],
    ['a numeric report id', { ...saved, report_id: 7 }],
    ['an empty report id', { ...saved, report_id: '' }],
    ['a relative report id', { ...saved, report_id: '..' }],
    ['a report id with a path', { ...saved, report_id: 'rep-1/../x' }],
    ['a report id in a list', { ...saved, report_id: [saved.report_id] }],
    ['a report id that is not a UUID', { ...saved, report_id: 'rep-1' }],
    ['text around the report id', { ...saved, report_id: `x${saved.report_id}` }],
    ['text after the report id', { ...saved, report_id: `${saved.report_id}x` }],
    ['a missing item id', { ...saved, item_id: undefined }],
    ['another item id', { ...saved, item_id: 'item-2' }],
    ['a title that is not text', { ...saved, title: {} }],
    ['a missing title', { ...saved, title: undefined }],
  ])('leaves the outcome of generate unknown for %s', async (_name, data) => {
    vi.spyOn(client, 'post').mockResolvedValue({ data })
    api.generateThreatIntelReport.mockImplementation(actual.generateThreatIntelReport)
    renderPanel()
    await select()
    fireEvent.click(generateButton())
    expect((await findFailure()).textContent).toMatch(/may still be being saved\. Check Reports before retrying/)
    expect(screen.getAllByRole('link', { name: /report|deep dive/i }).map((a) => a.getAttribute('href'))).toEqual([
      '/reports',
    ])
    expect(toasts('success')).toEqual([])
  })

  it.each<[string, unknown]>([
    ['HTML', '<!doctype html>'],
    ['null', null],
    ['a total that is not a number', { ...FETCHED, total_items: {} }],
    ['a missing timestamp', { ...FETCHED, timestamp: undefined }],
    ['a missing summary', { ...FETCHED, summary: undefined }],
    ['a null summary', { ...FETCHED, summary: null }],
    ['missing items', { ...FETCHED, items: undefined }],
  ])('leaves the outcome of a fetch unknown for %s', async (_name, data) => {
    vi.spyOn(client, 'post').mockResolvedValue({ data })
    api.fetchThreatIntelFeeds.mockImplementation(actual.fetchThreatIntelFeeds)
    renderPanel()
    fireEvent.click(await screen.findByRole('button', { name: 'Fetch feeds' }))
    expect(await screen.findByText(/The fetch may still be running/)).toBeTruthy()
    expect(toasts('success')).toEqual([])
  })

  it.each<[string, unknown]>([
    ['HTML', '<!doctype html>'],
    ['null', null],
    ['items that are not a list', { items: {}, total: 1, page: 1, size: 50 }],
    ['a null item', { items: [null], total: 1, page: 1, size: 50 }],
    ['an item without a title', { items: [{ ...item(), title: null }], total: 1, page: 1, size: 50 }],
    ['an item without an id', { items: [{ ...item(), id: null }], total: 1, page: 1, size: 50 }],
    ['a total that is not a number', { items: [item()], total: {}, page: 1, size: 50 }],
  ])('shows a load error for items given %s', async (_name, data) => {
    vi.spyOn(client, 'get').mockResolvedValue({ data })
    api.listThreatIntelItems.mockImplementation(actual.listThreatIntelItems)
    renderPanel()
    expect((await screen.findByRole('alert')).textContent).toMatch(/Couldn't load feed items/)
    expect(screen.queryByLabelText('Feed item')).toBeNull()
  })
})
