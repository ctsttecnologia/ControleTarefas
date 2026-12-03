
from decimal import Decimal, ROUND_HALF_UP
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F

from estoque import services as estoque
from suprimentos.models import ControleEstoque, ItemPedidoCompra, PedidoCompra

PC = PedidoCompra.StatusPC
STATUS_RECEBIVEIS = {PC.EMITIDO, PC.ENVIADO_FORNECEDOR, PC.ENTREGA_PARCIAL}


def _custo_unitario(item):
    if not item.quantidade:
        raise ValidationError(f"Item {item.pk} com quantidade zero.")
    calc = item.material.calcular_custo_compra(item.valor_total, item.quantidade)
    custo_real = Decimal(str(calc.get("custo_real") or item.valor_total))
    return (custo_real / item.quantidade).quantize(Decimal("0.0001"), ROUND_HALF_UP)


def _criar_patrimonios(item, qtd, pc, usuario, local=None, data_recebimento=None):
    from ferramentas.models import Atividade, Ferramenta
    data_aq = data_recebimento or timezone.localdate()
    existentes = Ferramenta._base_manager.filter(item_pedido_compra=item).count()
    localizacao = str(local) if local else "ALMOXARIFADO"

    for n in range(existentes + 1, existentes + int(qtd) + 1):
        f = Ferramenta.objects.create(
            nome=item.material.descricao[:100],
            codigo_identificacao=f"{item.material.codigo}-{item.pk}-{n:03d}",
            fabricante_marca=item.material.marca[:50] or None,
            status=Ferramenta.Status.PENDENTE_PATRIMONIO,
            filial=pc.filial, fornecedor=pc.fornecedor, material=item.material,
            item_pedido_compra=item, pedido_compra_origem=pc,
            valor_aquisicao=item.valor_unitario,
            data_aquisicao=data_aq,
            localizacao_padrao=localizacao[:Ferramenta._meta.get_field("localizacao_padrao").max_length],
        )
        Atividade.objects.create(
            ferramenta=f, tipo_atividade=Atividade.TipoAtividade.CRIACAO,
            descricao=f"Criada pelo recebimento do PC {pc.numero}.",
            usuario=usuario, filial=pc.filial,
        )


@transaction.atomic
def receber_pc(*, pc_id, linhas, usuario, ref, nota_fiscal="", data_nf=None):
    """
    linhas = [{"item_id": 1, "quantidade": "5", "lote": "", "validade": date|None}, ...]
    ref    = UUID do formulário (idempotência por envio).
    """
    pc = (PedidoCompra.objects.select_for_update()
          .select_related("solicitacao__contrato", "filial", "fornecedor").get(pk=pc_id))
    if pc.status not in STATUS_RECEBIVEIS:
        raise ValidationError(f"PC {pc.numero} não pode ser recebido ({pc.get_status_display()}).")
    if not pc.filial_id:
        raise ValidationError("PC sem filial: defina antes de receber.")

    contrato = pc.solicitacao.contrato
    ids = sorted(int(l["item_id"]) for l in linhas)  # ordem fixa → evita deadlock
    itens = {i.pk: i for i in ItemPedidoCompra.objects.select_for_update()
             .select_related("material").filter(pedido_compra=pc, pk__in=ids)}

    for linha in sorted(linhas, key=lambda l: int(l["item_id"])):
        item = itens.get(int(linha["item_id"]))
        if not item:
            raise ValidationError(f"Item {linha['item_id']} não pertence ao PC.")
        mat = item.material
        qtd = Decimal(str(linha["quantidade"] or 0))
        if qtd <= 0:
            continue
        if qtd > item.saldo:
            raise ValidationError(f"{mat}: recebendo {qtd}, saldo a receber {item.saldo}.")
        if mat.classificacao == "EPI":
            if mat.equipamento_epi_id is None:
                raise ValidationError(f"{mat} não está vinculado a um Equipamento de SST.")
            if not linha.get("validade"):
                raise ValidationError(f"{mat}: validade obrigatória para EPI.")
        if mat.controle == ControleEstoque.PATRIMONIO and qtd != qtd.to_integral_value():
            raise ValidationError(f"{mat}: item patrimoniado exige quantidade inteira.")


        local_destino = estoque.local_padrao(mat, pc.filial, contrato)
        _, criado = estoque.entrada(
            material=mat, local=local_destino,
            quantidade=qtd, custo_unitario=_custo_unitario(item), usuario=usuario,
            origem=item, chave=f"PC-{item.pk}-{ref}",
            lote=linha.get("lote", ""), validade=linha.get("validade"),
            contrato=contrato, justificativa=f"PC {pc.numero} / NF {nota_fiscal or 's/n'}",
        )
        if not criado:
            continue  # reenvio do mesmo formulário: nada a fazer

        ItemPedidoCompra.objects.filter(pk=item.pk).update(
            quantidade_recebida=F("quantidade_recebida") + qtd
        )
        if mat.controle == ControleEstoque.PATRIMONIO:
            _criar_patrimonios(item, qtd, pc, usuario, local=local_destino)

    if nota_fiscal:
        pc.numero_nota_fiscal, pc.data_nota_fiscal = nota_fiscal, data_nf
    pc.recebido_por = usuario
    pc.save(update_fields=["numero_nota_fiscal", "data_nota_fiscal", "recebido_por", "atualizado_em"])

    pc.atualizar_status_entrega()
    if pc.status == PC.ENTREGUE and pc.numero_nota_fiscal:
        pc.status = PC.RECEBIDO
        pc.save(update_fields=["status", "atualizado_em"])

    pc.solicitacao.sincronizar_status_entrega(responsavel=usuario)
    return pc
