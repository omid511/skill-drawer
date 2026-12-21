"""Extract stable reading text without executing page code or fetching subresources."""
from html.parser import HTMLParser
import re

_SKIP = {'head', 'title', 'script', 'style', 'template', 'svg', 'canvas', 'iframe', 'nav', 'footer', 'aside', 'form', 'button', 'dialog'}
_VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
_BLOCK = {'p', 'div', 'br', 'hr', 'section', 'article', 'main', 'tr', 'blockquote', 'li', 'dt', 'dd', 'ul', 'ol'}


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.parts = []
        self.priority = 0
        self.password = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and (attrs.get('type') or '').lower() == 'password':
            self.password = True
        role = attrs.get('role')
        parent = self.stack[-1][1] if self.stack else 0
        if (parent < 0 or tag in _SKIP or 'hidden' in attrs or attrs.get('aria-hidden') == 'true'
                or role in {'navigation', 'banner', 'contentinfo'}
                or tag == 'a' and {'headerlink', 'anchor', 'permalink'}.intersection((attrs.get('class') or '').split())
                or re.search(r'(display\s*:\s*none|visibility\s*:\s*hidden)', attrs.get('style') or '', re.I)):
            level = -1
        elif tag == 'main' or role == 'main':
            level = 2
        elif tag == 'article':
            level = max(1, parent)
        else:
            level = parent
        if tag not in _VOID:
            if len(self.stack) >= 256:
                raise ValueError('HTML nesting too deep')
            self.stack.append((tag, level))
        if level < self.priority:
            return
        if level > self.priority:
            self.parts.clear()
            self.priority = level
        if tag in _BLOCK:
            self.parts.append('\n- ' if tag == 'li' else '\n')
        elif re.fullmatch('h[1-6]', tag):
            self.parts.append('\n' + '#' * int(tag[1]) + ' ')
        elif tag == 'pre':
            self.parts.append('\n```\n')
        elif tag in ('td', 'th'):
            self.parts.append(' ')

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                level = self.stack[i][1]
                del self.stack[i:]
                if level == self.priority:
                    if tag == 'pre':
                        self.parts.append('\n```\n')
                    elif tag in _BLOCK or re.fullmatch('h[1-6]', tag):
                        self.parts.append('\n')
                break

    def handle_data(self, data):
        if (self.stack[-1][1] if self.stack else 0) != self.priority:
            return
        self.parts.append(data if any(t == 'pre' for t, _ in self.stack) else re.sub(r'\s+', ' ', data))

    def text(self):
        lines = []
        code = False
        for line in ''.join(self.parts).splitlines():
            if code or line.strip():
                lines.append(line if code else line.strip())
            if line == '```':
                code = not code
        if self.password or not any(re.search(r'\w', line) for line in lines):
            raise ValueError('no public page text or sign-in required; use --snapshot with an authorized text export')
        return ('\n'.join(lines) + '\n').encode()


def readable(data, media_type):
    if b'\f' in data:
        data = data.replace(b'\f', b'\n')
    text = data.decode('utf-8-sig')
    if not text.strip() or re.search(r'[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]', text):
        raise ValueError('source is not readable UTF-8 text')
    if (media_type in ('text/html', 'application/xhtml+xml') or
            re.match(r'\s*(?:<!doctype\s+html\b|<!--|<[a-z][\w:-]*(?=[\s/>]))', text, re.I)):
        page = _Page()
        page.feed(text)
        page.close()
        return page.text()
    return data
