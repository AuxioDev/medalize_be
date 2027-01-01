"""Name search for people who type without Azerbaijani letters.

'hesenov' has to find 'Həsənov', and 'hesenov eli' has to find 'Əli Həsənov'.
"""
from django.db.models import F, Func, Q, TextField, Value
from django.db.models.functions import Concat, Lower

from apps.core.i18n import AZ_TRANSLIT, normalize_text

_FROM = ''.join(chr(code) for code in AZ_TRANSLIT)
_TO = ''.join(AZ_TRANSLIT.values())


def filter_by_words(qs, query, *fields):
    """Keep rows where every word of ``query`` occurs in one of ``fields``,
    ignoring case and Azerbaijani diacritics."""
    parts = []
    for field in fields:
        parts += [F(field), Value(' ')]
    haystack = Lower(Func(
        Concat(*parts, output_field=TextField()), Value(_FROM), Value(_TO),
        function='TRANSLATE', output_field=TextField(),
    ))
    condition = Q()
    for word in normalize_text(query).split():
        condition &= Q(_search_text__contains=word)
    return qs.alias(_search_text=haystack).filter(condition)
