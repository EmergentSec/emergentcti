import { afterEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { TLP_VALUES } from '@/lib/tlp'
import api from './client'
import {
  GENERATE_REPORT_TIMEOUT_MS,
  fetchThreatIntelFeeds,
  generateThreatIntelReport,
  listThreatIntelItems,
} from './threatIntel'

afterEach(() => vi.restoreAllMocks())

// Fixtures match src/cti/schemas/threat_intel.py.
const ITEM = {
  id: '7d9f1c52-0b3e-4c8a-9f6d-2e1a4b5c6d7e',
  source_name: 'NVD',
  item_type: 'cve',
  cve_id: 'CVE-2026-0001',
  title: 'Example vulnerability',
  link: 'https://example.com/cve',
  description: 'A short description.',
  severity: 'HIGH',
  cvss_score: 8.1,
  published: '2026-11-28',
  tlp: 'clear',
  fetched_at: '2026-11-29T10:00:00Z',
}
const NULLABLE = ['cve_id', 'link', 'severity', 'cvss_score', 'published', 'tlp']
const NULLS = { ...ITEM, ...Object.fromEntries(NULLABLE.map((key) => [key, null])) }
const PAGE = { items: [ITEM, NULLS], total: 2, page: 1, size: 50 }
const FETCH = {
  timestamp: '2026-11-29T10:00:00Z',
  total_items: 2,
  summary: { by_source: { NVD: 2 }, by_type: { cve: 2 }, by_severity: { HIGH: 1 } },
  items: [ITEM, NULLS],
}
const REPORT = { report_id: '3f2b8c1e-5a4d-4e6f-8a7b-9c0d1e2f3a4b', item_id: ITEM.id, title: 'Deep dive' }
const EXTRA = { added_later: { nested: [1] } }

const listed = (data: unknown) => {
  vi.spyOn(api, 'get').mockResolvedValue({ data })
  return listThreatIntelItems(1, 50)
}
const fetched = (data: unknown) => {
  vi.spyOn(api, 'post').mockResolvedValue({ data })
  return fetchThreatIntelFeeds()
}
const generated = (data: unknown) => {
  vi.spyOn(api, 'post').mockResolvedValue({ data })
  return generateThreatIntelReport(ITEM.id)
}

describe('valid responses', () => {
  it.each<[string, unknown]>([
    ['full and all-null items', PAGE],
    ['no items', { ...PAGE, items: [], total: 0 }],
    ['empty text and a zero score', { ...PAGE, items: [{ ...ITEM, title: '', description: '', cvss_score: 0 }] }],
    ['extra keys', { ...PAGE, ...EXTRA, items: [{ ...ITEM, ...EXTRA }] }],
    ...NULLABLE.map((key): [string, unknown] => [`null ${key}`, { ...PAGE, items: [{ ...ITEM, [key]: null }] }]),
    ...TLP_VALUES.map((tlp): [string, unknown] => [`tlp ${tlp}`, { ...PAGE, items: [{ ...ITEM, tlp }] }]),
  ])('accepts items: %s', async (_name, data) => {
    expect(await listed(data)).toEqual(data)
  })

  it.each<[string, unknown]>([
    ['full and all-null items', FETCH],
    ['nothing fetched', { ...FETCH, total_items: 0, summary: { by_source: {}, by_type: {}, by_severity: {} }, items: [] }],
    ['extra keys', { ...FETCH, ...EXTRA }],
  ])('accepts a fetch: %s', async (_name, data) => {
    expect(await fetched(data)).toEqual(data)
  })

  it.each<[string, unknown]>([
    ['a report', REPORT],
    ['an empty title', { ...REPORT, title: '' }],
    ['extra keys', { ...REPORT, ...EXTRA }],
  ])('accepts generate: %s', async (_name, data) => {
    expect(await generated(data)).toEqual(data)
  })
})

describe('incomplete responses', () => {
  const READ = Object.keys(ITEM).filter((key) => key !== 'fetched_at')

  it.each(READ)('rejects an item without %s', async (key) => {
    const { [key]: _dropped, ...rest } = ITEM as Record<string, unknown>
    await expect(listed({ ...PAGE, items: [ITEM, rest] })).rejects.toThrow('Unexpected response')
  })

  it.each(READ)('rejects an item whose %s has the wrong type', async (key) => {
    await expect(listed({ ...PAGE, items: [{ ...ITEM, [key]: {} }] })).rejects.toThrow('Unexpected response')
  })

  it.each(READ.filter((key) => !NULLABLE.includes(key)))('rejects an item with null %s', async (key) => {
    await expect(listed({ ...PAGE, items: [{ ...ITEM, [key]: null }] })).rejects.toThrow('Unexpected response')
  })

  it('rejects an unknown marking', async () => {
    await expect(listed({ ...PAGE, items: [{ ...ITEM, tlp: 'white' }] })).rejects.toThrow('Unexpected response')
  })

  it.each(['items', 'total', 'page', 'size'])('rejects a page without %s', async (key) => {
    await expect(listed({ ...PAGE, [key]: undefined })).rejects.toThrow('Unexpected response')
  })

  it.each(['timestamp', 'total_items', 'summary', 'items'])('rejects a fetch without %s', async (key) => {
    await expect(fetched({ ...FETCH, [key]: undefined })).rejects.toThrow('Unexpected response')
  })
})

describe('generate when the session cannot be renewed', () => {
  // The panel relies on this to say that generation did not start.
  it('sends the POST once and rejects with the refresh request', async () => {
    window.history.replaceState({}, '', '/login') // No redirect from here.
    const urls: string[] = []
    const original = api.defaults.adapter
    api.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
      urls.push(config.url!)
      if (config.url === '/auth/refresh') throw new AxiosError('Network Error', AxiosError.ERR_NETWORK, config)
      const response = { status: 401, data: {}, statusText: '', headers: {}, config }
      throw new AxiosError('401', AxiosError.ERR_BAD_REQUEST, config, undefined, response)
    }
    try {
      const error = await generateThreatIntelReport('item-1').catch((e: unknown) => e)
      expect((error as AxiosError).config?.url).toBe('/auth/refresh')
      expect(urls).toEqual(['/threat-intel/generate-report', '/auth/refresh'])
    } finally {
      api.defaults.adapter = original
    }
  })
})

describe('threat-intel API', () => {
  it('lists stored items by page', async () => {
    const page = { items: [], total: 0, page: 2, size: 50 }
    const get = vi.spyOn(api, 'get').mockResolvedValue({ data: page })
    expect(await listThreatIntelItems(2, 50)).toEqual(page)
    expect(get).toHaveBeenCalledWith('/threat-intel/items', { params: { page: 2, size: 50 } })
  })

  it('names the item by id only, with a timeout longer than both provider calls', async () => {
    const result = REPORT
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: result })
    expect(await generateThreatIntelReport(ITEM.id)).toEqual(result)
    expect(post).toHaveBeenCalledWith(
      '/threat-intel/generate-report',
      { item_id: ITEM.id },
      { timeout: GENERATE_REPORT_TIMEOUT_MS },
    )
    // Two sequential provider calls, each allowed 180 s by the backend.
    expect(GENERATE_REPORT_TIMEOUT_MS).toBeGreaterThan(2 * 300_000)
  })

  it('keeps the long timeout off the other calls', async () => {
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: FETCH })
    await fetchThreatIntelFeeds()
    expect(post).toHaveBeenCalledWith('/threat-intel/fetch')
    expect(api.defaults.timeout ?? 0).toBe(0)
  })
})
