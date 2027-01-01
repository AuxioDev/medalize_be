"""Local-disk storage for private uploads (medical records, diplomas), used when
Cloudinary isn't configured. Files are reachable only through a signed link
that expires, never through the public /media/ path."""
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.urls import reverse

LINK_MAX_AGE_SECONDS = 300
_SALT = 'core.private_files'


class PrivateLocalStorage(FileSystemStorage):
    def url(self, name):
        return reverse('private-file', args=[signing.dumps(name, salt=_SALT)])


def open_signed(token):
    """The open file a link refers to, or None if it is forged, expired or the
    file is gone."""
    try:
        name = signing.loads(token, salt=_SALT, max_age=LINK_MAX_AGE_SECONDS)
        return PrivateLocalStorage().open(name)
    except (signing.BadSignature, FileNotFoundError):
        return None
