import { gfmTableFromMarkdown } from 'mdast-util-gfm-table'
import { gfmTable } from 'micromark-extension-gfm-table'

interface ParserData {
  micromarkExtensions?: unknown[]
  fromMarkdownExtensions?: unknown[]
}

/**
 * GFM tables, and nothing else of GFM: `remark-gfm` would also turn bare URLs
 * into links, and reports list malicious ones.
 */
export function remarkTables(this: unknown): void {
  const data = (this as { data(): ParserData }).data()
  ;(data.micromarkExtensions ??= []).push(gfmTable())
  ;(data.fromMarkdownExtensions ??= []).push(gfmTableFromMarkdown())
}
