"""Azerbaijani phone number normalization, shared by UserManager, the auth
serializers (RegisterSerializer, MeSerializer, ...) and the OTP request
flows. Single-market assumption (see settings.TIME_ZONE's docstring for the
same pattern elsewhere): the app only serves Azerbaijan, so we validate
against region 'AZ' and reject everything else outright, rather than
accepting arbitrary E.164 input the way the old _validate_phone_format regex
did. This doubles as a cheap anti-abuse filter — most bot/SMS-pumping
traffic targets arbitrary international ranges, not a single small country's
mobile prefixes.
"""
import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberType

AZ_REGION = 'AZ'

_MOBILE_TYPES = (PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE)


class InvalidPhoneNumber(ValueError):
    """Raised when a phone number isn't a valid Azerbaijani mobile number."""


def normalize_az_phone(raw):
    """Parse `raw` as an Azerbaijani mobile number and return it in E.164
    form (e.g. '+994501234567'). Accepts local (0501234567), national
    (501234567) and international (+994501234567) input. Raises
    InvalidPhoneNumber on anything else, including valid AZ landlines —
    OTP delivery requires a mobile number."""
    if not raw or not raw.strip():
        raise InvalidPhoneNumber('Phone number is required.')
    try:
        parsed = phonenumbers.parse(raw.strip(), AZ_REGION)
    except NumberParseException as exc:
        raise InvalidPhoneNumber('Enter a valid Azerbaijani phone number.') from exc
    if not phonenumbers.is_valid_number(parsed) or parsed.country_code != 994:
        raise InvalidPhoneNumber('Enter a valid Azerbaijani phone number.')
    if phonenumbers.number_type(parsed) not in _MOBILE_TYPES:
        raise InvalidPhoneNumber('Enter a valid Azerbaijani mobile number.')
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
