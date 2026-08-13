from datetime import timedelta

from django.db import migrations


def extend_trialing_subscriptions(apps, schema_editor):
    """plans.TRIAL_DAYS moved from 7 to 30. New trials (start_trial_on_
    verification) already pick up the new constant — this backfills
    doctors who were already mid-trial under the old 7-day window so they
    get the full 30 days too.

    trial_ends_at is the only recorded timestamp — there is no separate
    trial-start column (see signals.start_trial_on_verification, which
    only ever sets trial_ends_at = now + TRIAL_DAYS). Every trialing row
    at this point was granted under the old TRIAL_DAYS=7, so
    trial_ends_at - 7 days recovers the actual verification moment;
    adding 23 (30 - 7) lands exactly on verification + 30 days without
    assuming trial start ever lined up with `created_at` (registration
    can happen well before verification)."""
    Subscription = apps.get_model('subscriptions', 'Subscription')
    for subscription in Subscription.objects.filter(status='trialing'):
        subscription.trial_ends_at = subscription.trial_ends_at + timedelta(days=23)
        subscription.save(update_fields=['trial_ends_at'])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('subscriptions', '0003_rename_to_subscription_and_widen_plan'),
    ]

    operations = [
        migrations.RunPython(extend_trialing_subscriptions, noop_reverse),
    ]
