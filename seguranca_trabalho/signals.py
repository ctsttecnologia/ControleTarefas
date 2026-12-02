
# seguranca_trabalho/signals.py
from django.conf import settings
from django.db.models import F, Q, Sum
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import Equipamento, MovimentacaoEstoque


def _estoque_v2():
    return getattr(settings, "ESTOQUE_V2", True)


def recalcular_estoque(equipamento_id, filial_id=None):
    """
    Reconciliação manual de Equipamento.estoque_atual.

    V2: a fonte da verdade é estoque.SaldoEstoque (soma de todos os locais).
    Legado: soma das MovimentacaoEstoque.
    """
    eq_qs = Equipamento.objects.filter(pk=equipamento_id)
    if filial_id is not None:
        eq_qs = eq_qs.filter(filial_id=filial_id)

    if _estoque_v2():
        from estoque.models import SaldoEstoque
        total = (SaldoEstoque.objects
                 .filter(material__equipamento_epi_id=equipamento_id)
                 .aggregate(t=Sum("quantidade"))["t"] or 0)
        eq_qs.update(estoque_atual=int(total))
        return

    qs = MovimentacaoEstoque.objects.filter(equipamento_id=equipamento_id)
    if filial_id is not None:
        qs = qs.filter(filial_id=filial_id)
    r = qs.aggregate(
        e=Sum("quantidade", filter=Q(tipo="ENTRADA"), default=0),
        s=Sum("quantidade", filter=Q(tipo="SAIDA"), default=0),
    )
    eq_qs.update(estoque_atual=(r["e"] or 0) - (r["s"] or 0))


@receiver(post_save, sender=MovimentacaoEstoque)
def atualizar_estoque_on_save(sender, instance, created, **kwargs):
    """V2: saldo sincronizado por estoque.services._pos_movimento. Aqui é só legado."""
    if _estoque_v2():
        return
    if not created:
        recalcular_estoque(instance.equipamento_id, instance.filial_id)
        return
    Equipamento.objects.filter(pk=instance.equipamento_id).update(
        estoque_atual=F("estoque_atual") + instance.delta
    )


@receiver(post_delete, sender=MovimentacaoEstoque)
def atualizar_estoque_on_delete(sender, instance, **kwargs):
    """V2: movimentos não são excluídos, são estornados (estoque.services.estornar)."""
    if _estoque_v2():
        return
    Equipamento.objects.filter(pk=instance.equipamento_id).update(
        estoque_atual=F("estoque_atual") - instance.delta
    )

