from django.conf import settings
from django.core.checks import Warning, register


@register()
def check_mock_provider_not_live(app_configs, **kwargs):
    if settings.DEBUG or settings.PAYMENT_PROVIDER != 'mock':
        return []
    return [
        Warning(
            "PAYMENT_PROVIDER is 'mock' while DEBUG is off.",
            hint='Anyone can mark a payment or subscription as paid without paying. '
                 "Set PAYMENT_PROVIDER=payriff before real users arrive.",
            id='payments.W001',
        )
    ]
