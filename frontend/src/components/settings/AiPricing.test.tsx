import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AiPricingTable } from './AiPricing'
import * as aiApi from '@/api/ai'
import { pricingRow } from '@/test/fixtures/ai'

vi.mock('@/api/ai', () => ({
  getAiPricing: vi.fn(),
  putAiPricingRow: vi.fn(),
  deleteAiPricingRow: vi.fn(),
}))

vi.mock('@/contexts/ToastContext', () => ({
  useToast: () => ({ toast: vi.fn() }),
}))

const api = vi.mocked(aiApi)

function renderTable() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <AiPricingTable />
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function defaultRow(overrides: Parameters<typeof pricingRow>[0] = {}) {
  return pricingRow({
    model: 'claude-sonnet-5',
    source: 'default',
    input_usd_per_mtok: '2.000000',
    output_usd_per_mtok: '10.000000',
    updated_at: null,
    as_of: '2026-11-30',
    source_url: 'https://platform.claude.com/docs/en/about-claude/pricing',
    ...overrides,
  })
}

describe('default prices', () => {
  const rowOf = async (model: string) => (await screen.findByText(model)).closest('tr')!

  it('explains the two numbers in one sentence', async () => {
    api.getAiPricing.mockResolvedValue({ items: [] })
    renderTable()
    expect(
      await screen.findByText(
        /Input is what the model reads and output is what it writes, thinking included, in USD per million tokens/,
      ),
    ).toBeTruthy()
  })

  it('shows where each price comes from', async () => {
    api.getAiPricing.mockResolvedValue({
      items: [
        defaultRow(),
        pricingRow({ model: 'claude-mine' }),
        defaultRow({
          model: 'claude-new',
          source: 'none',
          input_usd_per_mtok: null,
          output_usd_per_mtok: null,
          as_of: null,
          source_url: null,
        }),
      ],
    })
    renderTable()
    const byDefault = await rowOf('claude-sonnet-5')
    expect(byDefault.textContent).toContain('2.000000')
    const link = within(byDefault).getByRole('link', { name: 'Default, as of 2026-11-30' }) as HTMLAnchorElement
    expect(link.href).toBe('https://platform.claude.com/docs/en/about-claude/pricing')
    expect(link.rel).toBe('noopener noreferrer')
    expect((await rowOf('claude-mine')).textContent).toContain('Set by admin')
    expect((await rowOf('claude-new')).textContent).toContain('No known price')
  })

  it('states the long-context and cache-write prices estimates use', async () => {
    api.getAiPricing.mockResolvedValue({
      items: [
        defaultRow({
          model: 'gpt-x',
          long_context: { above_tokens: 272000, input_usd_per_mtok: '4.000000', output_usd_per_mtok: '15.000000' },
          estimate_input_usd_per_mtok: '2.500000',
        }),
      ],
    })
    renderTable()
    const row = await rowOf('gpt-x')
    expect(row.textContent).toContain('From 272,000 input tokens: 4.000000 in, 15.000000 out')
    expect(row.textContent).toContain('Input estimated at 2.500000 (cache writes)')
  })

  it('overrides a default with its numbers prefilled, and offers no delete for it', async () => {
    api.getAiPricing.mockResolvedValue({ items: [defaultRow()] })
    api.putAiPricingRow.mockResolvedValue(pricingRow({ model: 'claude-sonnet-5' }))
    renderTable()
    const section = await screen.findByRole('region', { name: 'Model pricing' })
    fireEvent.click(
      await within(section).findByRole('button', { name: 'Override pricing for anthropic/claude-sonnet-5' }),
    )
    expect((within(section).getByLabelText('Input $/Mtok') as HTMLInputElement).value).toBe('2.000000')
    expect((within(section).getByLabelText('Output $/Mtok') as HTMLInputElement).value).toBe('10.000000')
    expect(within(section).queryByRole('button', { name: /Delete pricing/ })).toBeNull()
    expect(api.putAiPricingRow).not.toHaveBeenCalled()
    fireEvent.change(within(section).getByLabelText('Input $/Mtok'), { target: { value: '1.5' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(api.putAiPricingRow).toHaveBeenCalledWith('anthropic', 'claude-sonnet-5', {
        input_usd_per_mtok: '1.5',
        output_usd_per_mtok: '10.000000',
      }),
    )
  })

  it('says that deleting an admin price returns to the default', async () => {
    api.getAiPricing.mockResolvedValue({ items: [pricingRow()] })
    renderTable()
    const section = await screen.findByRole('region', { name: 'Model pricing' })
    fireEvent.click(await within(section).findByRole('button', { name: 'Delete pricing for anthropic/claude-x' }))
    expect(screen.getByRole('dialog').textContent).toMatch(/goes back to its default price/)
  })

  it('starts with the models in use and the overridden ones, and can show the rest', async () => {
    api.getAiPricing.mockResolvedValue({
      items: [
        defaultRow(),
        pricingRow({ model: 'claude-mine', in_use: false }),
        defaultRow({ model: 'claude-other', in_use: false }),
      ],
    })
    renderTable()
    await rowOf('claude-sonnet-5')
    expect(screen.getByText('claude-mine')).toBeTruthy()
    expect(screen.queryByText('claude-other')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Show all 3 models' }))
    expect(screen.getByText('claude-other')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Show fewer models' }))
    expect(screen.queryByText('claude-other')).toBeNull()
  })

  it('shows every model when none is in use', async () => {
    api.getAiPricing.mockResolvedValue({ items: [defaultRow({ in_use: false })] })
    renderTable()
    expect(await rowOf('claude-sonnet-5')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Show all/ })).toBeNull()
  })
})

describe('AiPricingTable', () => {
  it('adds pricing via PUT', async () => {
    api.getAiPricing.mockResolvedValue({ items: [pricingRow()] })
    api.putAiPricingRow.mockResolvedValue(pricingRow({ provider: 'openai', model: 'gpt-z' }))
    renderTable()

    const section = await screen.findByRole('region', { name: 'Model pricing' })
    fireEvent.change(within(section).getByLabelText('Provider'), { target: { value: 'openai' } })
    fireEvent.change(within(section).getByLabelText('Model ID'), { target: { value: 'gpt-z' } })
    fireEvent.change(within(section).getByLabelText('Input $/Mtok'), { target: { value: '1' } })
    fireEvent.change(within(section).getByLabelText('Output $/Mtok'), { target: { value: '2' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Add / update' }))

    await waitFor(() =>
      expect(api.putAiPricingRow).toHaveBeenCalledWith('openai', 'gpt-z', {
        input_usd_per_mtok: '1',
        output_usd_per_mtok: '2',
      }),
    )
  })

  it('edits a row by pre-filling the form with its key locked (L3)', async () => {
    api.getAiPricing.mockResolvedValue({
      items: [pricingRow(), pricingRow({ provider: 'openrouter', model: 'vendor/model', updated_at: null })],
    })
    api.putAiPricingRow.mockResolvedValue(pricingRow({ provider: 'openrouter', model: 'vendor/model' }))
    renderTable()
    const section = await screen.findByRole('region', { name: 'Model pricing' })

    fireEvent.click(await within(section).findByRole('button', { name: 'Edit pricing for openrouter/vendor/model' }))
    const providerSel = within(section).getByLabelText('Provider') as HTMLSelectElement
    const modelInput = within(section).getByLabelText('Model ID') as HTMLInputElement
    expect(providerSel.value).toBe('openrouter')
    expect(providerSel.disabled).toBe(true)
    expect(modelInput.value).toBe('vendor/model')
    expect(modelInput.readOnly).toBe(true)
    expect((within(section).getByLabelText('Input $/Mtok') as HTMLInputElement).value).toBe('3.000000')

    fireEvent.change(within(section).getByLabelText('Output $/Mtok'), { target: { value: '20' } })
    fireEvent.click(within(section).getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(api.putAiPricingRow).toHaveBeenCalledWith('openrouter', 'vendor/model', {
        input_usd_per_mtok: '3.000000',
        output_usd_per_mtok: '20',
      }),
    )
    // Form returns to add mode after saving.
    expect(await within(section).findByRole('button', { name: 'Add / update' })).toBeTruthy()
    expect(modelInput.value).toBe('')
  })

  it('asks for confirmation before deleting, with a per-row accessible name (L3)', async () => {
    api.getAiPricing.mockResolvedValue({ items: [pricingRow(), pricingRow({ model: 'claude-y' })] })
    api.deleteAiPricingRow.mockResolvedValue(undefined)
    renderTable()
    const section = await screen.findByRole('region', { name: 'Model pricing' })

    fireEvent.click(await within(section).findByRole('button', { name: 'Delete pricing for anthropic/claude-y' }))
    expect(api.deleteAiPricingRow).not.toHaveBeenCalled()
    let dialog = screen.getByRole('dialog', { name: 'Delete pricing row?' })
    expect(within(dialog).getByText('anthropic/claude-y')).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(api.deleteAiPricingRow).not.toHaveBeenCalled()

    fireEvent.click(within(section).getByRole('button', { name: 'Delete pricing for anthropic/claude-y' }))
    dialog = screen.getByRole('dialog', { name: 'Delete pricing row?' })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete pricing' }))
    await waitFor(() => expect(api.deleteAiPricingRow).toHaveBeenCalledWith('anthropic', 'claude-y'))
    expect(api.deleteAiPricingRow).toHaveBeenCalledTimes(1)
  })

  it('shows an empty state when there are no pricing rows (L3)', async () => {
    api.getAiPricing.mockResolvedValue({ items: [] })
    renderTable()
    const section = await screen.findByRole('region', { name: 'Model pricing' })
    expect(await within(section).findByText(/No models yet/)).toBeTruthy()
  })
})
