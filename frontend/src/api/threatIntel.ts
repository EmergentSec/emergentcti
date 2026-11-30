// Shared contract: docs/superpowers/specs/2026-11-29-threat-intel-one-click.md
import api from './client'
import { TLP_VALUES } from '@/lib/tlp'
import type { Tlp } from '@/types/tlp'

export interface ThreatIntelSkill {
  id: string
  title: string
}

/** A server-held feed item. All text and the link are untrusted. */
export interface ThreatIntelItem {
  id: string
  source_name: string
  item_type: string
  cve_id: string | null
  title: string
  link: string | null
  description: string
  severity: string | null
  cvss_score: number | null
  published: string | null
  tlp: Tlp | null
  fetched_at: string
}

export interface ThreatIntelItemPage {
  items: ThreatIntelItem[]
  total: number
  page: number
  size: number
}

export interface FeedFetchResponse {
  timestamp: string
  total_items: number
  summary: {
    by_source: Record<string, number>
    by_type: Record<string, number>
    by_severity: Record<string, number>
  }
  items: ThreatIntelItem[]
}

export interface GenerateReportResponse {
  report_id: string
  item_id: string
  title: string
}

/**
 * The backend makes two provider calls in sequence with 300 s timeouts each.
 * This leaves headroom while still letting a stalled request end.
 */
export const GENERATE_REPORT_TIMEOUT_MS = 840_000

const BASE = '/threat-intel'

/** A 200 need not come from the API. Rejecting with a plain error leaves the outcome unknown. */
function assertShape(ok: boolean): void {
  if (!ok) throw new Error('Unexpected response from the server.')
}

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const isText = (value: unknown): boolean => typeof value === 'string'
const isTextOrNull = (value: unknown): boolean => value === null || isText(value)

/** The fields the panel reads. The API sends every key, so a missing one is not null. */
function isItem(item: ThreatIntelItem | null): boolean {
  return (
    !!item &&
    [item.id, item.source_name, item.item_type, item.title, item.description].every(isText) &&
    [item.cve_id, item.link, item.severity, item.published].every(isTextOrNull) &&
    (item.cvss_score === null || typeof item.cvss_score === 'number') &&
    (item.tlp === null || TLP_VALUES.includes(item.tlp))
  )
}

export async function listThreatIntelSkills(): Promise<ThreatIntelSkill[]> {
  const { data } = await api.get<ThreatIntelSkill[]>(`${BASE}/skills`)
  return data
}

export async function listThreatIntelItems(page: number, size: number): Promise<ThreatIntelItemPage> {
  const { data } = await api.get<ThreatIntelItemPage>(`${BASE}/items`, { params: { page, size } })
  assertShape(
    [data?.total, data?.page, data?.size].every((value) => typeof value === 'number') &&
      Array.isArray(data.items) &&
      data.items.every(isItem),
  )
  return data
}

export async function fetchThreatIntelFeeds(): Promise<FeedFetchResponse> {
  const { data } = await api.post<FeedFetchResponse>(`${BASE}/fetch`)
  assertShape(
    typeof data?.total_items === 'number' &&
      isText(data.timestamp) &&
      data.summary !== null &&
      typeof data.summary === 'object' &&
      Array.isArray(data.items),
  )
  return data
}

/** Names a stored item; the server builds everything that is sent. */
export async function generateThreatIntelReport(itemId: string): Promise<GenerateReportResponse> {
  const { data } = await api.post<GenerateReportResponse>(
    `${BASE}/generate-report`,
    { item_id: itemId },
    { timeout: GENERATE_REPORT_TIMEOUT_MS },
  )
  // The report id becomes a link.
  assertShape(
    isText(data?.title) && isText(data.report_id) && UUID.test(data.report_id) && data.item_id === itemId,
  )
  return data
}
