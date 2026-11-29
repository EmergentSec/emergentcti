import { afterEach, describe, expect, it, vi } from 'vitest'
import api from './client'
import {
  GENERATE_REPORT_TIMEOUT_MS,
  fetchThreatIntelFeeds,
  generateThreatIntelReport,
  listThreatIntelItems,
} from './threatIntel'

afterEach(() => vi.restoreAllMocks())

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
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: {} })
    await fetchThreatIntelFeeds()
    expect(post).toHaveBeenCalledWith('/threat-intel/fetch')
    expect(api.defaults.timeout ?? 0).toBe(0)
  })
})
