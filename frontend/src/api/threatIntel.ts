// Shared contract: docs/superpowers/specs/2026-11-29-threat-intel-one-click.md
import api from './client'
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
 * The backend makes two provider calls in sequence with 180 s timeouts each.
 * This leaves headroom while still letting a stalled request end.
 */
export const GENERATE_REPORT_TIMEOUT_MS = 600_000

const BASE = '/threat-intel'

export async function listThreatIntelSkills(): Promise<ThreatIntelSkill[]> {
  const { data } = await api.get<ThreatIntelSkill[]>(`${BASE}/skills`)
  return data
}

export async function listThreatIntelItems(page: number, size: number): Promise<ThreatIntelItemPage> {
  const { data } = await api.get<ThreatIntelItemPage>(`${BASE}/items`, { params: { page, size } })
  return data
}

export async function fetchThreatIntelFeeds(): Promise<FeedFetchResponse> {
  const { data } = await api.post<FeedFetchResponse>(`${BASE}/fetch`)
  return data
}

/** Names a stored item; the server builds everything that is sent. */
export async function generateThreatIntelReport(itemId: string): Promise<GenerateReportResponse> {
  const { data } = await api.post<GenerateReportResponse>(
    `${BASE}/generate-report`,
    { item_id: itemId },
    { timeout: GENERATE_REPORT_TIMEOUT_MS },
  )
  return data
}
