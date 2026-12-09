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


def _csv_table(lines, delimiter):
    """
    CSV lines as ``(columns, rows, hostname column)``: the column under a
    header like ``hostname``, its header row skipped. Without such a header
    the first column holds the hostnames and the columns are numbered.
    """
    rows = list(csv.reader(io.StringIO('\n'.join(lines)), delimiter=delimiter))
    header = [cell.strip() for cell in rows[0]]
    lowered = [cell.lower() for cell in header]
    column = next((lowered.index(name) for name in _HOSTNAME_HEADERS
                   if name in lowered), None)
    if column is None:
        header = [str(pos + 1) for pos in range(max(len(row) for row in rows))]
        column, start = 0, 0
    else:
        start = 1
    table = [{name: row[pos].strip() if pos < len(row) else ''
              for pos, name in enumerate(header)} for row in rows[start:]]
    return header, table, header[column]


def _clean(text):
    """
    Drop invisible format characters: chat clients like Skype copy
    zero-width spaces, word joiners or direction marks along with the
    names, and a name carrying one matches no host.
    """
    return ''.join(char for char in text if unicodedata.category(char) != 'Cf')


def pasted_table(text):
    """
    Pasted CSV as ``(columns, rows, hostname column)``, each row a dict of
    column to cell. None when the text is a plain host list.
    """
    lines = [line for line in _clean(text or '').splitlines() if line.strip()]
    delimiter = _csv_delimiter(lines)
    return _csv_table(lines, delimiter) if delimiter else None


def split_pasted_hostnames(text):
    """
    The hostnames of a pasted list, each once, in the order they came.
    Splits on newlines, commas, semicolons and whitespace, so "one per
    line" and "a, b, c" both work. Several lines that all hold a semicolon
    or tab are CSV: only their hostname column counts, so values like
    "area-a,area-b" in other columns are no hostnames.

    Invisible format characters are dropped first: chat clients like Skype
    copy zero-width spaces, word joiners or direction marks along with the
    names, see _clean().
    """
    table = pasted_table(text)
    if table:
        _columns, rows, column = table
        names = [row[column] for row in rows]
    else:
        names = _SPLIT.split(_clean(text or ''))
    return list(dict.fromkeys(name for name in names if name))
