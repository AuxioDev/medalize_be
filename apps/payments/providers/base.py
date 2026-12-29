from dataclasses import dataclass


@dataclass
class ProviderOrder:
    """Return value of PaymentProvider.create_order — deliberately a plain,
    provider-agnostic shape (not a Payriff-specific object) so service.py and
    the views never need to know which provider produced it."""

    order_id: str
    payment_url: str
    session_id: str = ''


class PaymentProvider:
    """Provider-agnostic payment gateway interface.

    ``PayriffProvider`` (providers/payriff.py) is the only implementation
    today, but views.py/service.py must only ever talk to this interface —
    never import or reference Payriff directly — so a future second provider
    (or a Payriff API version bump) is a swap-in adapter, not a rewrite of
    the booking/payment flow.
    """

    def create_order(self, *, amount, currency, description, redirect_url, callback_url, lang):
        """Create a hosted-checkout order with the provider.

        Returns a ``ProviderOrder`` (order_id, payment_url, session_id).
        ``payment_url`` is the hosted page the client opens in an external
        browser for card entry; the provider sends the browser to
        ``redirect_url`` once the user is done, whatever the outcome, and
        notifies ``callback_url`` from its own servers.
        """
        raise NotImplementedError

    def check_status(self, provider_order_id):
        """Query the provider directly for the CURRENT status of an order.

        This is the source of truth for payment status — see the defensive
        webhook pattern in ``service.handle_webhook_ping``, which calls this
        instead of ever trusting a webhook request body directly. Returns one
        of ``Payment.STATUS_*``.
        """
        raise NotImplementedError

    def refund_order(self, provider_order_id, amount):
        """Refund a previously captured order in full (this codebase has no
        partial-refund concept anywhere — see the phase-1 binary
        cancellation-fee policy).

        Must raise on any failure — never return a falsy/ambiguous value on
        error. The caller (``service.refund_payment``) treats any exception
        as "refund failed", logs it, and marks the ``Payment`` row
        ``STATUS_REFUND_FAILED`` for manual follow-up rather than ever
        guessing the refund succeeded.
        """
        raise NotImplementedError
