"""
JSON as indented, syntax colored HTML
"""
import json
import re

from markupsafe import Markup, escape

# Strings (a key when a colon follows), numbers and the literals of
# json.dumps output. Anything else is punctuation and stays plain.
_TOKEN = re.compile(
    r'(?P<string>"(?:\\.|[^"\\])*")(?P<colon>\s*:)?'
    r'|(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'
    r'|(?P<literal>\btrue\b|\bfalse\b|\bnull\b)'
)


def _span(css_class, text):
    return f'<span class="{css_class}">{escape(text)}</span>'


def json_highlight(value):
    """
    `value` as a <pre class="syncer-code"> with colored keys, strings,
    numbers and literals. A string is parsed as JSON first; one that is
    no JSON is shown as it is.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return Markup(f'<pre class="syncer-code">{escape(value)}</pre>')
    text = json.dumps(value, indent=2, default=str, ensure_ascii=False)
    parts, pos = [], 0
    for match in _TOKEN.finditer(text):
        parts.append(str(escape(text[pos:match.start()])))
        if match.group('string') is not None:
            kind = 'json-key' if match.group('colon') else 'json-string'
            parts.append(_span(kind, match.group('string')))
            parts.append(str(escape(match.group('colon') or '')))
        elif match.group('number') is not None:
            parts.append(_span('json-number', match.group('number')))
        else:
            parts.append(_span('json-literal', match.group('literal')))
        pos = match.end()
    parts.append(str(escape(text[pos:])))
    return Markup(f'<pre class="syncer-code">{"".join(parts)}</pre>')
