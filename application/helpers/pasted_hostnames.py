"""
Hostnames pasted into a text field
"""
import csv
import io
import re
import unicodedata

# Newlines, commas, semicolons and any whitespace, the no-break space too
_SPLIT = re.compile(r'[\s,;]+')

# Header cells that mark the hostname column of pasted CSV
_HOSTNAME_HEADERS = ('hostname', 'host_name', 'host', 'name')


def _csv_delimiter(lines):
    """
    The delimiter of pasted CSV: tab or semicolon when every line of at
    least two holds it, else None. A single line stays a host list, so
    "a; b; c" copied from a mail still works.
    """
    if len(lines) < 2:
        return None
    for delimiter in ('\t', ';'):
        if all(delimiter in line for line in lines):
            return delimiter
    return None


def _csv_hostnames(lines, delimiter):
    """
    The hostname column of CSV lines: the column under a header like
    ``hostname`` (the header row is skipped), else the first one.
    """
    rows = list(csv.reader(io.StringIO('\n'.join(lines)), delimiter=delimiter))
    header = [cell.strip().lower() for cell in rows[0]]
    column = next((header.index(name) for name in _HOSTNAME_HEADERS
                   if name in header), None)
    if column is None:
        column, start = 0, 0
    else:
        start = 1
    return [row[column].strip() for row in rows[start:] if column < len(row)]


def split_pasted_hostnames(text):
    """
    The hostnames of a pasted list, each once, in the order they came.
    Splits on newlines, commas, semicolons and whitespace, so "one per
    line" and "a, b, c" both work. Several lines that all hold a semicolon
    or tab are CSV: only their hostname column counts, so values like
    "area-a,area-b" in other columns are no hostnames.

    Invisible format characters are dropped first: chat clients like Skype
    copy zero-width spaces, word joiners or direction marks along with the
    names, and a name carrying one matches no host.
    """
    if not text:
        return []
    text = ''.join(char for char in text if unicodedata.category(char) != 'Cf')
    lines = [line for line in text.splitlines() if line.strip()]
    delimiter = _csv_delimiter(lines)
    names = (_csv_hostnames(lines, delimiter) if delimiter
             else _SPLIT.split(text))
    return list(dict.fromkeys(name for name in names if name))
