"""Keep links and markup out of names that buyers type, before they go into an SMS."""

import re


def _cut(text, limit):
    return ' '.join(text.split())[:limit].strip()


def clean_name(name):
    """Person or company name: at most 30 characters, no dots, slashes or markup."""
    return _cut(re.sub(r'[<>/\\:.\x00-\x1f\x7f]+', ' ', str(name or '')), 30)


def clean_title(title):
    """Product name or lead title: links broken up, at most 60 characters."""
    text = re.sub(r'[<>\\\x00-\x1f\x7f]+|://|/', ' ', str(title or ''))
    text = re.sub(r'(?<=[^\W\d_])\.(?=[^\W_])|(?<=\d)\.(?=[^\W\d_])', ' ', text)
    return _cut(text, 60)
