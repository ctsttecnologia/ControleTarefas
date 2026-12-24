
# relatorio_fotografico/management/commands/privatizar_fotos.py
import cloudinary.uploader
from django.core.management.base import BaseCommand
from relatorio_fotografico.models import FotoRelatorio


class Command(BaseCommand):
    def handle(self, *args, **opts):
        for foto in FotoRelatorio.objects.iterator():
            pid = getattr(foto.imagem, 'public_id', None)
            if not pid:
                continue
            try:
                cloudinary.uploader.explicit(pid, type='upload', resource_type='image')  # confirma que existe
                cloudinary.uploader.rename(pid, pid, from_type='upload', to_type='authenticated')
                self.stdout.write(f'OK {pid}')
            except Exception as e:
                self.stderr.write(f'ERRO {pid}: {e}')

