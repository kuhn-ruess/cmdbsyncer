"""
JSON and YAML (with Jinja) as syntax colored HTML
"""
import json
import re

from markupsafe import Markup, escape

# Strings (a key when a colon follows), numbers and the literals of
# json.dumps output. Anything else is punctuation and stays plain.
_JSON_TOKEN = re.compile(
    r'(?P<string>"(?:\\.|[^"\\])*")(?P<colon>\s*:)?'
    r'|(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'
    r'|(?P<literal>\btrue\b|\bfalse\b|\bnull\b)'
)

_JINJA = r'\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}'
# A key at the start of a YAML line, also behind a list dash
_YAML_KEY = re.compile(
    r'^(?P<indent>\s*(?:-\s+)?)'
    r'(?P<key>"(?:\\.|[^"\\])*"|\'[^\']*\'|[^\s#{\'"\-][^:]*?)'
    r'(?P<colon>:)(?=\s|$)'
)
_YAML_TOKEN = re.compile(
    r'(?P<string>"(?:\\.|[^"\\])*"|\'(?:\'\'|[^\'])*\')'
    rf'|(?P<jinja>{_JINJA})'
)
_YAML_NUMBER = re.compile(r'^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$')
_YAML_LITERAL = re.compile(r'^(?:true|false|null|~|True|False|Null|NULL|TRUE|FALSE)$')


def _span(css_class, html):
    """`html` (already escaped) in a span of `css_class`."""
    return f'<span class="{css_class}">{html}</span>'


def _pre(html):
    return Markup(f'<pre class="syncer-code">{html}</pre>')


def json_highlight(value):
    """
    `value` as indented JSON in a <pre class="syncer-code"> with colored
    keys, strings, numbers and literals. A string is parsed as JSON
    first; one that is no JSON is shown as it is.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return _pre(escape(value))
    text = json.dumps(value, indent=2, default=str, ensure_ascii=False)
    parts, pos = [], 0
    for match in _JSON_TOKEN.finditer(text):
        parts.append(str(escape(text[pos:match.start()])))
        if match.group('string') is not None:
            kind = 'hl-key' if match.group('colon') else 'hl-string'
            parts.append(_span(kind, escape(match.group('string'))))
            parts.append(str(escape(match.group('colon') or '')))
        elif match.group('number') is not None:
            parts.append(_span('hl-number', escape(match.group('number'))))
        else:
            parts.append(_span('hl-literal', escape(match.group('literal'))))
        pos = match.end()
    parts.append(str(escape(text[pos:])))
    return _pre("".join(parts))


def _jinja_only(text):
    """`text` escaped, its Jinja tags colored."""
    parts, pos = [], 0
    for match in re.finditer(_JINJA, text):
        parts.append(str(escape(text[pos:match.start()])))
        parts.append(_span('hl-jinja', escape(match.group(0))))
        pos = match.end()
    parts.append(str(escape(text[pos:])))
    return "".join(parts)


def _yaml_value(text):
    """The value part of a YAML line: strings, Jinja, plain scalars."""
    stripped = text.strip()
    if _YAML_NUMBER.match(stripped) or _YAML_LITERAL.match(stripped):
        kind = 'hl-number' if _YAML_NUMBER.match(stripped) else 'hl-literal'
        lead = text[:len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        return f"{escape(lead)}{_span(kind, escape(stripped))}{escape(trail)}"
    parts, pos = [], 0
    for match in _YAML_TOKEN.finditer(text):
        parts.append(str(escape(text[pos:match.start()])))
        if match.group('string') is not None:
            # Jinja inside a quoted string keeps its own color
            parts.append(_span('hl-string', _jinja_only(match.group('string'))))
        else:
            parts.append(_span('hl-jinja', escape(match.group('jinja'))))
        pos = match.end()
    parts.append(str(escape(text[pos:])))
    return "".join(parts)


def yaml_highlight(text):
    """
    YAML with Jinja, as written in a rule, in a <pre class="syncer-code">
    with colored keys, strings, numbers, literals, Jinja tags and
    comments. The text itself stays as it is, line by line.
    """
    lines = []
    for line in (text or '').split('\n'):
        if line.lstrip().startswith('#'):
            lines.append(_span('hl-comment', escape(line)))
            continue
        match = _YAML_KEY.match(line)
        if match:
            lines.append(
                f"{_yaml_value(match.group('indent'))}"
                f"{_span('hl-key', escape(match.group('key')))}:"
                f"{_yaml_value(line[match.end():])}")
        else:
            lines.append(_yaml_value(line))
    return _pre("\n".join(lines))
