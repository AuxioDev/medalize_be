from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.core.search import filter_by_words
from apps.hospitals.models import Hospital

User = get_user_model()


class FilterByWordsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ali = User.objects.create_user(
            phone='+994501230001', password='Test@12345', first_name='Əli', last_name='Həsənov')
        cls.gunay = User.objects.create_user(
            phone='+994501230002', password='Test@12345', first_name='Günay', last_name='İsmayılova')

    def _search(self, query):
        return set(filter_by_words(User.objects.all(), query, 'first_name', 'last_name'))

    def test_finds_azerbaijani_names_typed_without_diacritics(self):
        for query in ('hesenov', 'HESEN', 'Həsənov', 'HƏSƏNOV', 'eli hesenov', 'Həsənov  Əli'):
            self.assertEqual(self._search(query), {self.ali}, query)
        for query in ('ismayilova', 'İSMAYILOVA', 'gunay', 'Günay İs'):
            self.assertEqual(self._search(query), {self.gunay}, query)

    def test_every_word_must_match(self):
        self.assertEqual(self._search('eli ismayilova'), set())

    def test_percent_sign_is_not_a_wildcard(self):
        self.assertEqual(self._search('%'), set())


class LocationSearchTermsTests(TestCase):
    def test_city_carries_folded_spellings_of_every_language(self):
        regions = self.client.get('/api/locations/', HTTP_ACCEPT_LANGUAGE='en').json()
        cities = {c['key']: c for r in regions for c in r['cities']}
        self.assertIn('sumqayit', cities['sumgait']['search'])
        self.assertIn('гянджа', cities['ganja']['search'])
