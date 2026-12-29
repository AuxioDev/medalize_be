import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)

# Bounds one run: each payment is a network call.
_BATCH = 100


@shared_task
def recheck_pending_payments():
    """Ask Payriff about checkouts that are still pending. A callback can get
    lost (e.g. this server was down), which would leave a paid order pending
    or keep handing out an expired payment link.

    Only 'payriff' rows: the mock provider reports every order as paid."""
    from apps.subscriptions.models import SubscriptionPayment

    from .models import Payment
    from .service import handle_webhook_ping, payments_enabled

    if not payments_enabled():
        return
    now = timezone.now()
    for model in (Payment, SubscriptionPayment):
        order_ids = model.objects.filter(
            status=model.STATUS_PENDING, provider='payriff',
            # updated_at, because a retry reuses the Payment row. The first
            # minutes belong to the customer typing in the card.
            updated_at__gte=now - timedelta(days=3),
            updated_at__lte=now - timedelta(minutes=5),
        ).exclude(provider_order_id='').order_by('-updated_at').values_list(
            'provider_order_id', flat=True,
        )[:_BATCH]
        for order_id in list(order_ids):
            try:
                handle_webhook_ping(order_id)
            except Exception:
                logger.exception('Re-check failed for order %s', order_id)
