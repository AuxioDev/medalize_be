# Step 2 of 3 of the phone+OTP auth migration. Normalizes every existing
# User.phone to E.164 (apps.users.phone.normalize_az_phone) and sets it to
# NULL wherever that's not possible (blank, or not a valid Azerbaijani
# mobile number) — a required cleanup before 0024 adds a unique constraint,
# since Postgres treats duplicate '' values (but not duplicate NULLs) as a
# uniqueness conflict. Deliberately not reversible: there's no way to
# recover the pre-normalization raw string once discarded, and no caller
# needs to reverse this in practice.

import logging

from django.db import migrations

logger = logging.getLogger(__name__)


def normalize_phones(apps, schema_editor):
    from apps.users.phone import InvalidPhoneNumber, normalize_az_phone

    User = apps.get_model('users', 'User')
    for user in User.objects.all().iterator():
        raw = user.phone
        try:
            normalized = normalize_az_phone(raw)
        except InvalidPhoneNumber:
            if raw:
                logger.warning(
                    'Could not normalize phone %r for user %s during phone-auth '
                    'migration; clearing it — the user will need to re-enter and '
                    'verify a phone number.', raw, user.pk,
                )
            normalized = None
        if normalized != raw:
            user.phone = normalized
            user.save(update_fields=['phone'])


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0022_user_is_phone_verified_alter_phone_email'),
    ]

    operations = [
        migrations.RunPython(normalize_phones, migrations.RunPython.noop),
    ]
