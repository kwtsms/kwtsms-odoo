"""Keep links and markup out of names that buyers type, before they go into an SMS."""

import html
import re
import unicodedata

from .phone_utils import clean_message


def _cut(text, limit):
    return ' '.join(text.split())[:limit].strip()


def _undisguise(text):
    """The gateway decodes entities and drops invisible characters, so undo both first: they can hide a link."""
    text = text[:500]
    before = None
    while text != before:
        before = text
        # Full-width dots become plain dots first: the message cleaner removes some of them.
        text = re.sub('[\u3002\uFF0E\uFF61\u2024]', '.', text)
        # The message cleaner and the template run after this: what they remove must not hide a link either.
        text = clean_message(re.sub('[<>{}]+', ' ', text))
        text = ''.join(
            char for char in text
            if unicodedata.category(char) not in ('Cf', 'So')
            and not re.match('[\x80-\x9F\uFE00-\uFE0F\u20E3\u2600-\u27BF\U0001F000-\U0001FAFF]', char)
        )
        text = html.unescape(text)
    return re.sub(r'&(?=#|amp;|$)', ' ', text, flags=re.I)


def clean_name(name):
    """Person or company name: at most 30 characters, no dots, slashes or markup."""
    return _cut(re.sub(r'[<>/\\:.;#\x00-\x1f\x7f]+', ' ', _undisguise(str(name or ''))), 30)


def clean_title(title):
    """Product name or lead title: links broken up, at most 60 characters."""
    text = re.sub(r'[<>\\\x00-\x1f\x7f]+|://|/', ' ', _undisguise(str(title or '')))
    # "#word#" is a placeholder and would be removed later; "Item #5" stays.
    text = re.sub(r'#(?=\w+#)', ' ', text)
    text = re.sub(r'(?<=[^\s\d.])\.(?=[^\W_])|(?<=\d)\.(?=[^\W\d_])', ' ', text)
    return _cut(text, 60)
