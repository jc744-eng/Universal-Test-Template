import { marked } from 'marked'
import DOMPurify from 'dompurify'

marked.setOptions({
  gfm: true,
  breaks: false,
})

export function renderMarkdown(text) {
  if (!text) return '<p class="muted">暂无内容</p>'
  return DOMPurify.sanitize(marked.parse(String(text)))
}
