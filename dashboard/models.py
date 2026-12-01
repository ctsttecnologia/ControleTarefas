# dashboard/models.py
from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator


class DashboardPermission(models.Model):
    """
    Model placeholder SEM TABELA no banco.
    Serve APENAS como container das permissões customizadas do app dashboard.

    As permissões declaradas aqui são criadas automaticamente pelo Django
    via comando `migrate` (através do post_migrate signal).
    """

    class Meta:
        managed = False 
        default_permissions = () 
        permissions = [
            ('view_dashboard_geral',        'Pode visualizar o Dashboard Geral'),
            ('view_dashboard_treinamentos', 'Pode visualizar o Dashboard de Treinamentos'),
            ('view_dashboard_tarefas',      'Pode visualizar o Dashboard de Tarefas'),
            ('view_dashboard_epi',          'Pode visualizar o Dashboard de EPI'),
            ('view_dashboard_documentos',   'Pode visualizar o Dashboard de Documentos'),
            ('view_dashboard_pgr',          'Pode visualizar o Dashboard de PGR'),
        ]
        verbose_name = 'Permissão do Dashboard'
        verbose_name_plural = 'Permissões do Dashboard'

class PreferenciaPainelTV(models.Model):
    usuario = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='preferencia_painel_tv',
    )
    paineis = models.JSONField('Painéis no Modo TV', default=list, blank=True)
    intervalo_segundos = models.PositiveSmallIntegerField(
        'Intervalo (s)', default=15,
        validators=[MinValueValidator(5), MaxValueValidator(300)],
    )
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Preferência do Painel TV'
        verbose_name_plural = 'Preferências do Painel TV'

    def __str__(self):
        return f'Painel TV — {self.usuario}'

