import { useState, type FormEvent } from 'react'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { Dialog } from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/Table'
import { useDeleteAiPricingRow, useAiPricing, useSaveAiPricingRow } from '@/hooks/useAiUsage'
import { useToast } from '@/contexts/ToastContext'
import { aiRequestErrorMessage } from '@/lib/aiErrors'
import { AI_PROVIDERS, type AiModelPricingRow, type AiProvider } from '@/types/ai'

const actionOf = (row: AiModelPricingRow) =>
  row.source === 'admin' ? 'Edit' : row.source === 'default' ? 'Override' : 'Set'

function PriceSource({ row }: { row: AiModelPricingRow }) {
  if (row.source === 'admin') return <span>Set by admin</span>
  if (row.source === 'none') return <span className="text-muted-foreground">No known price</span>
  const label = `Default, as of ${row.as_of}`
  return (
    <div className="space-y-0.5">
      {row.source_url ? (
        <a
          href={row.source_url}
          target="_blank"
          rel="noopener noreferrer"
          className="text-primary underline-offset-2 hover:underline"
        >
          {label}
        </a>
      ) : (
        <span>{label}</span>
      )}
      {row.long_context && (
        <p className="text-muted-foreground">
          {`From ${row.long_context.above_tokens.toLocaleString('en-US')} input tokens: ${row.long_context.input_usd_per_mtok} in, ${row.long_context.output_usd_per_mtok} out`}
        </p>
      )}
      {row.estimate_input_usd_per_mtok && (
        <p className="text-muted-foreground">{`Input estimated at ${row.estimate_input_usd_per_mtok} (cache writes)`}</p>
      )}
    </div>
  )
}

export function AiPricingTable() {
  const { toast } = useToast()
  const { data, isLoading, error } = useAiPricing()
  const save = useSaveAiPricingRow()
  const del = useDeleteAiPricingRow()

  const [provider, setProvider] = useState<AiProvider>('anthropic')
  const [model, setModel] = useState('')
  const [inputPrice, setInputPrice] = useState('')
  const [outputPrice, setOutputPrice] = useState('')
  const [formError, setFormError] = useState<string | null>(null)
  const [editing, setEditing] = useState<{ provider: AiProvider; model: string } | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<AiModelPricingRow | null>(null)
  const [showAll, setShowAll] = useState(false)

  const resetForm = () => {
    setEditing(null)
    setModel('')
    setInputPrice('')
    setOutputPrice('')
    setFormError(null)
  }

  const startEdit = (row: AiModelPricingRow) => {
    setEditing({ provider: row.provider, model: row.model })
    setProvider(row.provider)
    setModel(row.model)
    setInputPrice(row.input_usd_per_mtok ?? '')
    setOutputPrice(row.output_usd_per_mtok ?? '')
    setFormError(null)
  }

  const handleAdd = (e: FormEvent) => {
    e.preventDefault()
    const modelTrim = model.trim()
    if (!modelTrim) {
      setFormError('Model ID is required.')
      return
    }
    if (!/^\d+(\.\d{1,6})?$/.test(inputPrice.trim()) || !/^\d+(\.\d{1,6})?$/.test(outputPrice.trim())) {
      setFormError('Prices must be non-negative decimals with up to six places.')
      return
    }
    setFormError(null)
    save.mutate(
      {
        provider,
        model: modelTrim,
        input_usd_per_mtok: inputPrice.trim(),
        output_usd_per_mtok: outputPrice.trim(),
      },
      {
        onSuccess: () => {
          toast('Pricing row saved', 'success')
          resetForm()
        },
        onError: (err) => setFormError(aiRequestErrorMessage(err, "Couldn't save pricing.")),
      },
    )
  }

  const confirmDelete = () => {
    if (!deleteTarget || del.isPending) return
    const { provider: p, model: m } = deleteTarget
    del.mutate(
      { provider: p, model: m },
      {
        onSuccess: () => {
          setDeleteTarget(null)
          if (editing && editing.provider === p && editing.model === m) resetForm()
          toast('Pricing row deleted', 'success')
        },
        onError: (err) => {
          setDeleteTarget(null)
          toast(aiRequestErrorMessage(err, "Couldn't delete pricing."), 'error')
        },
      },
    )
  }

  const all = data?.items ?? []
  const relevant = all.filter((row) => row.in_use || row.source === 'admin')
  const items = showAll || relevant.length === 0 ? all : relevant

  return (
    <Card>
      <section aria-labelledby="ai-pricing-title" className="space-y-4 p-5">
        <div>
          <h3 id="ai-pricing-title" className="text-base font-semibold text-foreground">
            Model pricing
          </h3>
          <p className="mt-1 text-sm text-muted-foreground">
            Input is what the model reads and output is what it writes, thinking included, in USD per million tokens.
            Prices default to the provider's published standard API price; change one only to override it. Used for
            local cost estimates, not invoices.
          </p>
        </div>

        <form onSubmit={handleAdd} className="grid gap-3 sm:grid-cols-[10rem_1fr_8rem_8rem_auto] sm:items-end">
          <Select
            id="ai-pricing-provider"
            label="Provider"
            value={provider}
            disabled={editing !== null}
            onChange={(e) => setProvider(e.target.value as AiProvider)}
            options={AI_PROVIDERS.map((p) => ({ value: p, label: p }))}
          />
          <Input
            id="ai-pricing-model"
            label="Model ID"
            value={model}
            readOnly={editing !== null}
            onChange={(e) => setModel(e.target.value)}
          />
          <Input
            id="ai-pricing-in"
            label="Input $/Mtok"
            value={inputPrice}
            onChange={(e) => setInputPrice(e.target.value)}
            inputMode="decimal"
          />
          <Input
            id="ai-pricing-out"
            label="Output $/Mtok"
            value={outputPrice}
            onChange={(e) => setOutputPrice(e.target.value)}
            inputMode="decimal"
          />
          <div className="flex gap-2">
            <Button type="submit" disabled={save.isPending}>
              {save.isPending ? 'Saving…' : editing ? 'Save changes' : 'Add / update'}
            </Button>
            {editing && (
              <Button type="button" variant="outline" onClick={resetForm}>
                Cancel edit
              </Button>
            )}
          </div>
        </form>
        {formError && (
          <p role="alert" className="text-sm text-destructive">
            {formError}
          </p>
        )}

        {isLoading ? (
          <LoadingSpinner />
        ) : error ? (
          <p className="text-sm text-destructive">{aiRequestErrorMessage(error, "Couldn't load pricing.")}</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Provider</TableHead>
                <TableHead>Model</TableHead>
                <TableHead>Input $/Mtok</TableHead>
                <TableHead>Output $/Mtok</TableHead>
                <TableHead>Price from</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={6} className="text-sm text-muted-foreground">
                    No models yet. Save a provider key and choose a model. Models with no known price follow the
                    unpriced-model policy above.
                  </TableCell>
                </TableRow>
              ) : (
                items.map((row) => (
                  <TableRow key={`${row.provider}-${row.model}`}>
                    <TableCell>{row.provider}</TableCell>
                    <TableCell className="font-mono text-xs">{row.model}</TableCell>
                    <TableCell>{row.input_usd_per_mtok ?? '—'}</TableCell>
                    <TableCell>{row.output_usd_per_mtok ?? '—'}</TableCell>
                    <TableCell className="text-xs">
                      <PriceSource row={row} />
                    </TableCell>
                    <TableCell>
                      <div className="flex justify-end gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          aria-label={`${actionOf(row)} pricing for ${row.provider}/${row.model}`}
                          onClick={() => startEdit(row)}
                        >
                          {actionOf(row)}
                        </Button>
                        {row.source === 'admin' && <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="text-destructive"
                          aria-label={`Delete pricing for ${row.provider}/${row.model}`}
                          disabled={del.isPending}
                          onClick={() => setDeleteTarget(row)}
                        >
                          Delete
                        </Button>}
                      </div>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        )}
        {relevant.length > 0 && relevant.length < all.length && (
          <Button type="button" variant="outline" size="sm" onClick={() => setShowAll((shown) => !shown)}>
            {showAll ? 'Show fewer models' : `Show all ${all.length} models`}
          </Button>
        )}
      </section>

      <Dialog open={deleteTarget !== null} onClose={() => setDeleteTarget(null)} title="Delete pricing row?">
        <div className="space-y-4 text-sm">
          <p className="text-muted-foreground">
            Delete local pricing for{' '}
            <code className="break-all font-mono text-xs text-foreground">
              {deleteTarget ? `${deleteTarget.provider}/${deleteTarget.model}` : ''}
            </code>
            ? The model goes back to its default price. Without one its costs become unknown, and if the
            unpriced-model policy is “Block”, requests to it will be blocked.
          </p>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setDeleteTarget(null)}>
              Cancel
            </Button>
            <Button variant="destructive" onClick={confirmDelete} disabled={del.isPending}>
              {del.isPending ? 'Deleting…' : 'Delete pricing'}
            </Button>
          </div>
        </div>
      </Dialog>
    </Card>
  )
}
