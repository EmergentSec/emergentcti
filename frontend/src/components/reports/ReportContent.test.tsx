import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { ReportContent, ReportSummary, reportMarkdownComponents } from './ReportContent'

afterEach(cleanup)

describe('ReportContent', () => {
  it('renders markdown headings and emphasis', () => {
    const { container } = render(
      <ReportContent
        content={'# Title\n\n**bold** and [link](https://example.com)'}
        contentFormat="markdown"
      />,
    )
    expect(within(container).getByRole('heading', { level: 1 }).textContent).toContain('Title')
    expect(screen.getByText('bold')).toBeTruthy()
    const link = screen.getByRole('link', { name: 'link' })
    expect(link.getAttribute('href')).toBe('https://example.com')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer nofollow')
  })

  it('does not emit script tags or execute raw HTML', () => {
    const { container } = render(
      <ReportContent
        content={'<script>alert(1)</script>\n\n![pic](https://example.com/x.png)'}
        contentFormat="markdown"
      />,
    )
    expect(container.querySelector('script')).toBeNull()
    expect(screen.getByText('pic')).toBeTruthy()
    expect(container.querySelector('img')).toBeNull()
  })

  it('blocks javascript: links in markdown', () => {
    const { container } = render(
      <ReportContent content="[click me](javascript:alert(1))" contentFormat="markdown" />,
    )
    const anchor = container.querySelector('a')
    expect(anchor?.textContent).toBe('click me')
    expect(anchor?.getAttribute('href')).toBeNull()
  })

  it('renders plain text in a pre block', () => {
    render(<ReportContent content={'line one\nline two'} contentFormat="text" />)
    const pre = screen.getByText(/line one/)
    expect(pre.tagName).toBe('PRE')
  })

  it('markdown links keep rel/target and omit node even with conflicting props', () => {
    const Link = reportMarkdownComponents.a!
    const { container } = render(
      <Link
        href="https://example.com"
        node={{ type: 'element', tagName: 'a', properties: {}, children: [] }}
        target="_self"
        rel="noopener"
      >
        link
      </Link>,
    )
    const anchor = container.querySelector('a')!
    expect(anchor.getAttribute('href')).toBe('https://example.com')
    expect(anchor.getAttribute('target')).toBe('_blank')
    expect(anchor.getAttribute('rel')).toBe('noopener noreferrer nofollow')
    expect(anchor.hasAttribute('node')).toBe(false)
  })
})

function renderMarkdown(content: string) {
  return render(<ReportContent content={content} contentFormat="markdown" />).container
}

describe('ReportContent tables', () => {
  it('renders a table with formatting inside its cells', () => {
    const container = renderMarkdown(
      'Before\n\n| Field | Value |\n|---|:-:|\n| CVSS | **7.0** `x` |\n| a \\| b | c |\n\nAfter',
    )
    const cells = [...container.querySelectorAll('td')].map((td) => td.textContent)
    expect([...container.querySelectorAll('th')].map((th) => th.textContent)).toEqual(['Field', 'Value'])
    expect(cells).toEqual(['CVSS', '7.0 x', 'a | b', 'c'])
    expect(container.querySelector('td strong')?.textContent).toBe('7.0')
    expect(container.textContent).not.toContain('---')
  })

  it('keeps unsafe links and HTML inert inside cells', () => {
    const container = renderMarkdown(
      '| a |\n|---|\n| [x](javascript:alert(1)) <img src=x onerror=alert(1)> |',
    )
    expect(container.querySelector('td a')?.getAttribute('href')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
  })

  it('does not turn bare URLs into links: reports list malicious ones', () => {
    const container = renderMarkdown('| IOC |\n|---|\n| http://evil.example |\n\nwww.evil.example and http://evil.example')
    expect(container.querySelector('a')).toBeNull()
  })

  it('links the autolinks of the server-written source list, and only them', () => {
    const container = renderMarkdown(
      'See http://evil.example\n\n## Sources retrieved during research\n\n- <https://vendor.example/a?b=c>\n',
    )
    const links = [...container.querySelectorAll('a')].map((a) => a.getAttribute('href'))
    expect(links).toEqual(['https://vendor.example/a?b=c'])
  })

  it('leaves pipes in prose and code alone', () => {
    const container = renderMarkdown('cat a | grep b\n\n```\n| a |\n|---|\n```')
    expect(container.querySelector('table')).toBeNull()
    expect(container.textContent).toContain('cat a | grep b')
  })
})

describe('ReportContent frontmatter', () => {
  const FRONTMATTER = '---\ncreated: 2026-11-30\ntags:\n  - domain/security\ncve: CVE-2026-1\n---\n\n# Title\n'

  it.each([FRONTMATTER, FRONTMATTER.replace(/\n/g, '\r\n')])('is shown as one block, whole', (content) => {
    const container = renderMarkdown(content)
    const block = within(container).getByLabelText('Report metadata')
    expect(block.textContent?.replace(/\r/g, '')).toBe(
      'created: 2026-11-30\ntags:\n  - domain/security\ncve: CVE-2026-1',
    )
    expect(container.querySelector('h1')?.textContent).toBe('Title')
    expect(container.querySelector('hr')).toBeNull()
    expect(container.querySelector('ul')).toBeNull()
  })

  it.each([
    ['a divider at the start', '---\n\nSome prose\n\n---\n\nMore'],
    ['prose between dividers', '---\nNot metadata at all\n---\n'],
    ['no closing line', '---\ncreated: 2026-11-30\n\n# Title'],
    ['metadata later in the text', 'Intro\n\n---\ncreated: x\n---\n'],
  ])('is not assumed for %s', (_name, content) => {
    const container = renderMarkdown(content)
    expect(within(container).queryByLabelText('Report metadata')).toBeNull()
    for (const word of content.match(/[A-Za-z]{4,}/g) ?? []) expect(container.textContent).toContain(word)
  })

  it('scans a long unclosed start in linear time', () => {
    const started = performance.now()
    renderMarkdown(`---\n${'a: b\n'.repeat(5000)}`)
    expect(performance.now() - started).toBeLessThan(5000)
  })
})

describe('ReportSummary', () => {
  it('renders emphasis and code of a generated summary, and nothing heavier', () => {
    const { container } = render(
      <ReportSummary
        markdown
        summary={'Uses `mount.cifs`. **Not** remote. # x [l](javascript:alert(1)) <script>alert(1)</script> ![p](https://e.example/x.png)'}
      />,
    )
    expect(container.querySelector('code')?.textContent).toBe('mount.cifs')
    expect(container.querySelector('strong')?.textContent).toBe('Not')
    expect(container.textContent).not.toContain('**')
    expect(container.querySelector('script, img, a[href]')).toBeNull()
  })

  it('shows a hand-written summary exactly as typed', () => {
    const { container } = render(<ReportSummary markdown={false} summary="1. *a* `b` __c__" />)
    expect(container.textContent).toBe('1. *a* `b` __c__')
  })
})
