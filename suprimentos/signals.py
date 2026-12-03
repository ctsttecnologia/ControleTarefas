
# suprimentos/signals.py
from decimal import Decimal
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver
from django.utils import timezone

from seguranca_trabalho.signals import _estoque_v2
from suprimentos.services import gerar_solicitacoes_do_pedido
from .models import ItemPedido, Pedido, EstoqueConsumo, CategoriaMaterial

logger = logging.getLogger(__name__)


def _gerar_solicitacao_do_pedido(pedido):
    """Wrapper fino sobre o service público (facilita mock em testes)."""
    return gerar_solicitacoes_do_pedido(pedido)


@receiver(post_save, sender=Pedido)
def pedido_aprovado_criar_solicitacao(sender, instance, created, **kwargs):
    """Dispara criação da solicitação quando Pedido vira APROVADO."""
    if created or instance.status != Pedido.StatusChoices.APROVADO:
        return

    def _criar():
        pedido = Pedido.objects.get(pk=instance.pk)
        if pedido.status != Pedido.StatusChoices.APROVADO:
            return
        try:
            _gerar_solicitacao_do_pedido(pedido)
        except Exception as e:
            logger.error("Erro ao gerar solicitação do pedido %s: %s",
                         pedido.numero, e, exc_info=True)

    transaction.on_commit(_criar)


def _atualizar_tributacao(itens):
    """Grava custo real/créditos fiscais nos itens (não mexe em estoque)."""
    for item in itens:
        mat = item.material
        if mat.grupo_tributario and item.custo_real == Decimal("0.00"):
            calc = item.calcular_impostos()
            ItemPedido.objects.filter(pk=item.pk).update(
                custo_real=calc["custo_real"],
                total_creditos=calc["total_creditos"],
                total_impostos=calc["total_impostos"],
            )


@receiver(pre_save, sender=Pedido)
def pedido_recebido_gerar_entrada_estoque(sender, instance, **kwargs):
    """
    Pedido ENTREGUE → RECEBIDO.

    ESTOQUE_V2: a entrada física acontece SOMENTE em
    estoque.services.recebimento.receber_pc (PC → NF → estoque).
    Aqui só atualizamos a tributação e marcamos o pedido como processado,
    para não lançar a entrada duas vezes.
    """
    if not instance.pk or instance.estoque_processado:
        return
    try:
        anterior = Pedido.objects.only("status").get(pk=instance.pk)
    except Pedido.DoesNotExist:
        return
    if (anterior.status != Pedido.StatusChoices.ENTREGUE
            or instance.status != Pedido.StatusChoices.RECEBIDO):
        return


   
# ── Funções legadas (só rodam com ESTOQUE_V2=False) ───────────
def _entrada_epi(item, material, filial, pedido, responsavel_id):
    from seguranca_trabalho.models import MovimentacaoEstoque
    eq = material.equipamento_epi
    if not eq:
        logger.warning("EPI '%s' sem Equipamento vinculado.", material.descricao)
        return
    MovimentacaoEstoque.objects.create(
        equipamento=eq, tipo="ENTRADA", quantidade=item.quantidade,
        custo_unitario=item.valor_unitario, responsavel_id=responsavel_id,
        justificativa=f"Entrada automática — Pedido {pedido.numero}",
        filial=filial, data=timezone.now(),
    )


def _entrada_consumo(item, material, filial, pedido, responsavel_id):
    EstoqueConsumo.objects.create(
        material=material, contrato=pedido.contrato,
        tipo=EstoqueConsumo.TipoMovimento.ENTRADA, quantidade=item.quantidade,
        pedido=pedido, responsavel_id=responsavel_id,
        justificativa=f"Entrada automática — Pedido {pedido.numero}", filial=filial,
    )


