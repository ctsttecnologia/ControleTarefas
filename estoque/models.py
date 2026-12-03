from decimal import Decimal

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.managers import FilialManager
from usuario.models import Filial

QTD = dict(max_digits=14, decimal_places=3)
CUSTO = dict(max_digits=14, decimal_places=4)


class LocalEstoque(models.Model):
    """Almoxarifado da filial (contrato=None) ou estoque do contrato."""
    filial = models.ForeignKey(Filial, on_delete=models.PROTECT, related_name="locais_estoque")
    contrato = models.ForeignKey("suprimentos.Contrato", on_delete=models.PROTECT,
                                 null=True, blank=True, related_name="locais_estoque")
    nome = models.CharField(max_length=120)
    chave = models.CharField(max_length=40, unique=True, editable=False)
    ativo = models.BooleanField(default=True)

    objects = FilialManager()

    class Meta:
        verbose_name = _("Local de Estoque")
        verbose_name_plural = _("Locais de Estoque")

    def __str__(self):
        return self.nome

    @staticmethod
    def _chave(filial_id, contrato_id):
        return f"{filial_id}:{contrato_id or 0}"

    def save(self, *args, **kwargs):
        self.chave = self._chave(self.filial_id, self.contrato_id)
        super().save(*args, **kwargs)

    @classmethod
    def obter(cls, filial, contrato=None):
        nome = f"CM {contrato.cm}" if contrato else f"Almoxarifado {filial}"
        obj, _ = cls._base_manager.get_or_create(
            chave=cls._chave(filial.pk, getattr(contrato, "pk", None)),
            defaults={"filial": filial, "contrato": contrato, "nome": nome},
        )
        return obj


class SaldoEstoque(models.Model):
    """Saldo atual com custo médio ponderado (cache do ledger)."""
    material = models.ForeignKey("suprimentos.Material", on_delete=models.PROTECT, related_name="saldos")
    local = models.ForeignKey(LocalEstoque, on_delete=models.PROTECT, related_name="saldos")
    quantidade = models.DecimalField(**QTD, default=Decimal("0"))
    custo_medio = models.DecimalField(**CUSTO, default=Decimal("0"))
    atualizado_em = models.DateTimeField(auto_now=True)
    estoque_minimo = models.DecimalField(**QTD, default=Decimal("0"))

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["material", "local"], name="uniq_saldo_material_local"),
            models.CheckConstraint(condition=Q(quantidade__gte=0), name="saldo_nao_negativo"),
        ]

    @property
    def valor_total(self):
        return (self.quantidade * self.custo_medio).quantize(Decimal("0.01"))

    @property
    def abaixo_minimo(self):
        return self.estoque_minimo > 0 and self.quantidade < self.estoque_minimo



class SaldoLote(models.Model):
    """Saldo por lote/validade — base do FEFO."""
    saldo = models.ForeignKey(SaldoEstoque, on_delete=models.CASCADE, related_name="lotes")
    lote = models.CharField(max_length=100, blank=True, default="")
    validade = models.DateField(null=True, blank=True)
    quantidade = models.DecimalField(**QTD, default=Decimal("0"))
    chave = models.CharField(max_length=150, unique=True, editable=False)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(quantidade__gte=0), name="lote_nao_negativo")]
        indexes = [models.Index(fields=["saldo", "validade"])]

    def save(self, *args, **kwargs):
        self.chave = f"{self.saldo_id}|{self.lote}|{self.validade or ''}"
        super().save(*args, **kwargs)


class MovimentoEstoque(models.Model):
    """Ledger único e imutável. Correções somente via AJUSTE."""

    class Tipo(models.TextChoices):
        ENTRADA = "ENTRADA", "Entrada (compra)"
        DEVOLUCAO = "DEVOLUCAO", "Devolução ao estoque"
        AJUSTE_ENTRADA = "AJUSTE_ENTRADA", "Ajuste (+)"
        SAIDA = "SAIDA", "Saída (requisição/entrega)"
        BAIXA = "BAIXA", "Baixa (perda/extravio/descarte)"
        AJUSTE_SAIDA = "AJUSTE_SAIDA", "Ajuste (−)"

    POSITIVOS = {Tipo.ENTRADA, Tipo.DEVOLUCAO, Tipo.AJUSTE_ENTRADA}

    tipo = models.CharField(max_length=15, choices=Tipo.choices, db_index=True)
    material = models.ForeignKey("suprimentos.Material", on_delete=models.PROTECT, related_name="movimentos")
    local = models.ForeignKey(LocalEstoque, on_delete=models.PROTECT, related_name="movimentos")
    lote = models.CharField(max_length=100, blank=True, default="")
    validade = models.DateField(null=True, blank=True)
    quantidade = models.DecimalField(**QTD)
    custo_unitario = models.DecimalField(**CUSTO, default=Decimal("0"))
    saldo_apos = models.DecimalField(**QTD)
    contrato = models.ForeignKey("suprimentos.Contrato", on_delete=models.PROTECT,
                                 null=True, blank=True, related_name="movimentos_estoque",
                                 help_text=_("Centro de custo da movimentação."))
    funcionario = models.ForeignKey("departamento_pessoal.Funcionario", on_delete=models.PROTECT,
                                    null=True, blank=True, related_name="movimentos_estoque")
    origem_tipo = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, blank=True)
    origem_id = models.PositiveBigIntegerField(null=True, blank=True)
    origem = GenericForeignKey("origem_tipo", "origem_id")
    chave_idempotencia = models.CharField(max_length=100, unique=True, null=True, blank=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    justificativa = models.CharField(max_length=255, blank=True, default="")
    criado_em = models.DateTimeField(auto_now_add=True, db_index=True)
    

    class Meta:
        ordering = ["-criado_em", "-id"]
        default_permissions = ("add", "view")
        indexes = [
            models.Index(fields=["material", "local", "-criado_em"]),
            models.Index(fields=["origem_tipo", "origem_id"]),
            models.Index(fields=["contrato", "tipo", "criado_em"]),
        ]

    @property
    def valor_total(self):
        return (self.quantidade * self.custo_unitario).quantize(Decimal("0.01"))

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError(_("Movimento imutável. Registre um ajuste."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Movimento não pode ser excluído."))

