"""
Hostnames pasted into a text field
"""
import re
import unicodedata

# Newlines, commas, semicolons and any whitespace, the no-break space too
_SPLIT = re.compile(r'[\s,;]+')


def split_pasted_hostnames(text):
    """
    The hostnames of a pasted list, each once, in the order they came.
    Splits on newlines, commas, semicolons and whitespace, so "one per
    line" and "a, b, c" both work.

    Invisible format characters are dropped first: chat clients like Skype
    copy zero-width spaces, word joiners or direction marks along with the
    names, and a name carrying one matches no host.
    """
    if not text:
        return []
    text = ''.join(char for char in text if unicodedata.category(char) != 'Cf')
    return list(dict.fromkeys(name for name in _SPLIT.split(text) if name))
