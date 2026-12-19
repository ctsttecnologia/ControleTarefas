
import base64
import uuid
import os
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import models
from django.utils import timezone
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from datetime import timedelta
from django.conf import settings
from documentos.storage import PrivateMediaStorage


class BaseModel(models.Model):
    """
    Um modelo base abstrato que outros modelos podem herdar.
    Ele fornece campos automáticos de data de criação e atualização.
    """
    criado_em = models.DateTimeField(auto_now_add=True, verbose_name="Criado em")
    atualizado_em = models.DateTimeField(auto_now=True, verbose_name="Atualizado em")

    class Meta:
        # Essencial: Isso diz ao Django para não criar uma tabela
        # no banco de dados para este modelo. Ele apenas serve de base.
        abstract = True
        ordering = ['-criado_em']


def caminho_assinatura(instance, filename):
    modelo = instance.__class__.__name__.lower()
    ext = os.path.splitext(filename)[1].lower() or '.png'
    return f"assinaturas/{modelo}/{uuid.uuid4().hex}{ext}"

def validar_assinatura_base64(assinatura_base64, max_bytes=2 * 1024 * 1024):
    """Valida o data URL e retorna (raw_bytes, ext). Lança ValidationError."""
    from core.magic_utils import get_mime_type
    if not assinatura_base64 or ';base64,' not in assinatura_base64:
        raise ValidationError("Assinatura inválida ou corrompida.")
    _, dados = assinatura_base64.split(';base64,', 1)
    if len(dados) > max_bytes * 4 // 3 + 4:
        raise ValidationError("Assinatura muito grande.")
    try:
        raw = base64.b64decode(dados, validate=True)
    except (ValueError, TypeError):
        raise ValidationError("Assinatura inválida ou corrompida.")
    ext = {'image/png': 'png', 'image/jpeg': 'jpg'}.get(get_mime_type(raw))
    if not ext:
        raise ValidationError("Formato inválido.")
    return raw, ext

class AssinavelMixin(models.Model):
    assinatura_imagem = models.ImageField(
        upload_to=caminho_assinatura, storage=PrivateMediaStorage(),
        null=True, blank=True,
    )
    data_assinatura = models.DateTimeField(null=True, blank=True)
    ip_assinatura = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        abstract = True

    def gerar_token_assinatura(self, usuario=None, horas_validade=48):
        return TokenAssinaturaRemota.gerar(self, usuario=usuario, horas_validade=horas_validade)

    def get_link_assinatura(self, token_obj, request=None):
        from django.urls import reverse
        path = reverse('core:assinatura_remota', kwargs={'token': token_obj.token})
        return request.build_absolute_uri(path) if request else path

    def dados_publicos_assinatura(self):
        """Override: retorne APENAS o que o assinante precisa ver."""
        return {'titulo': str(self)}

    def assinar_remotamente(self, post_data, files_data, ip=None):
        self.salvar_assinatura(
            assinatura_base64=post_data.get('assinatura_base64'),
            imagem_upload=files_data.get('assinatura_imagem'),
            ip=ip,
        )

    def pode_ser_assinado(self):
        return self.data_assinatura is None

    def salvar_assinatura(self, assinatura_base64=None, imagem_upload=None, ip=None):
        if not self.pode_ser_assinado():
            raise ValidationError("Este documento não pode receber assinatura no momento.")
        if not assinatura_base64 and not imagem_upload:
            raise ValidationError("Nenhuma assinatura foi enviada. Por favor, assine antes de confirmar.")

        if imagem_upload:
            self._validar_upload(imagem_upload)
            self.assinatura_imagem = imagem_upload
        else:
            self.assinatura_imagem = self._base64_para_arquivo(assinatura_base64)

        self.data_assinatura = timezone.now()
        self.ip_assinatura = ip
        self.save()


    @staticmethod
    def _validar_upload(imagem_upload, max_mb=2):
        from core.magic_utils import get_mime_type
        if imagem_upload.size > max_mb * 1024 * 1024:          # barato primeiro
            raise ValidationError(f"Arquivo maior que {max_mb}MB.")
        mime = get_mime_type(imagem_upload)                    # MIME real
        imagem_upload.seek(0)
        if mime not in ('image/png', 'image/jpeg'):
            raise ValidationError("Formato inválido. Envie apenas PNG ou JPEG.")

    @staticmethod
    def _base64_para_arquivo(assinatura_base64):
        raw, ext = validar_assinatura_base64(assinatura_base64)
        return ContentFile(raw, name=f"assinatura.{ext}")      # o nome final vem de caminho_assinatura

        
def default_expira_em():
    return timezone.now() + timedelta(days=7)

class TokenAssinaturaRemota(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    conteudo = GenericForeignKey('content_type', 'object_id')

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    criado_em = models.DateTimeField(auto_now_add=True)
    expira_em = models.DateTimeField(default=default_expira_em)
    usado_em = models.DateTimeField(null=True, blank=True)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    ip_utilizacao = models.GenericIPAddressField(null=True, blank=True)
    revogado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['token'])]

    @property
    def valido(self):
        return (self.usado_em is None and self.revogado_em is None
                and self.expira_em >= timezone.now())

    @classmethod
    def gerar(cls, instancia, usuario=None, horas_validade=48):
        return cls.objects.create(
            content_type=ContentType.objects.get_for_model(instancia),
            object_id=instancia.pk,
            expira_em=timezone.now() + timedelta(hours=horas_validade),
            criado_por=usuario,
        )

    @property
    def valido(self):
        return self.usado_em is None and self.expira_em >= timezone.now()

    def marcar_utilizado(self, ip=None):
        self.usado_em = timezone.now()
        self.ip_utilizacao = ip
        self.save(update_fields=['usado_em', 'ip_utilizacao'])

