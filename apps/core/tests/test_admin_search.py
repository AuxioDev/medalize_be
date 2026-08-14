from django.contrib import admin
from django.test import TestCase
from django.urls import reverse

from apps.users.models import User


class AdminSearchSmokeTests(TestCase):
    """Exercises every registered ModelAdmin's search box exactly the way an
    ops user would — GET the changelist with ?q=. Django never validates
    search_fields at startup (no system check for it), so a stale lookup
    (e.g. a field removed by a later migration) only surfaces as a 500 the
    first time someone actually searches. This caught 26 admin.py entries
    across 13 apps still searching on `*__email` after User.email was
    dropped in the phone+OTP migration."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(phone='+994501234567', password='Pass1234!')

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_every_admin_search_field_is_queryable(self):
        failures = []
        for model, model_admin in admin.site._registry.items():
            if not model_admin.search_fields:
                continue
            url = reverse(f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist')
            response = self.client.get(url, {'q': 'anything'})
            if response.status_code != 200:
                failures.append(f'{model._meta.label} ({url}): got {response.status_code}')

        self.assertEqual(failures, [], 'Broken admin search_fields:\n' + '\n'.join(failures))
