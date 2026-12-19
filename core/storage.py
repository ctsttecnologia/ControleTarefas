from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible



@deconstructible
class PrivateMediaStorage(FileSystemStorage):
    """Arquivos fora do MEDIA_ROOT, sem URL pública. Acesso só via view protegida."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('location', settings.PRIVATE_MEDIA_ROOT)
        kwargs.setdefault('base_url', getattr(settings, 'PRIVATE_MEDIA_URL', '/private_media/'))
        super().__init__(*args, **kwargs)



