import { afterEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, type InternalAxiosRequestConfig } from 'axios'
import api from './client'
import {
  GENERATE_REPORT_TIMEOUT_MS,
  fetchThreatIntelFeeds,
  generateThreatIntelReport,
  listThreatIntelItems,
} from './threatIntel'

afterEach(() => vi.restoreAllMocks())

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
    const result = { report_id: 'rep-1', item_id: 'item-1', title: 'T' }
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: result })
    expect(await generateThreatIntelReport('item-1')).toEqual(result)
    expect(post).toHaveBeenCalledWith(
      '/threat-intel/generate-report',
      { item_id: 'item-1' },
      { timeout: GENERATE_REPORT_TIMEOUT_MS },
    )
    // Two sequential provider calls, each allowed 180 s by the backend.
    expect(GENERATE_REPORT_TIMEOUT_MS).toBeGreaterThan(2 * 180_000)
  })

  it('keeps the long timeout off the other calls', async () => {
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: { total_items: 0 } })
    await fetchThreatIntelFeeds()
    expect(post).toHaveBeenCalledWith('/threat-intel/fetch')
    expect(api.defaults.timeout ?? 0).toBe(0)
  })
})
