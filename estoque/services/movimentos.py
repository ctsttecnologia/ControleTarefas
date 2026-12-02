
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone

from estoque.models import LocalEstoque, MovimentoEstoque, SaldoEstoque, SaldoLote
from suprimentos.models import CategoriaMaterial, ControleEstoque

logger = logging.getLogger(__name__)
T = MovimentoEstoque.Tipo


class EstoqueInsuficiente(ValidationError):
    pass


# ── Regras auxiliares ────────────────────────────────────────────────────────

def local_padrao(material, filial, contrato=None):
    """Consumo fica no contrato; EPI e Ferramenta no almoxarifado da filial."""
    if material.classificacao == CategoriaMaterial.CONSUMO and contrato:
        return LocalEstoque.obter(filial, contrato)
    return LocalEstoque.obter(filial)


def _qtd(material, quantidade):
    q = Decimal(str(quantidade))
    if q <= 0:
        raise ValidationError("Quantidade deve ser maior que zero.")
    inteiro = (material.classificacao == CategoriaMaterial.EPI
               or material.controle == ControleEstoque.PATRIMONIO)
    if inteiro and q != q.to_integral_value():
        raise ValidationError(f"{material} exige quantidade inteira.")
    return q


def _lock_saldo(material, local):
    saldo = SaldoEstoque.objects.select_for_update().filter(material=material, local=local).first()
    if saldo:
        return saldo
    try:
        with transaction.atomic():
            return SaldoEstoque.objects.create(material=material, local=local)
    except IntegrityError:  # criado por outra transação concorrente
        return SaldoEstoque.objects.select_for_update().get(material=material, local=local)


def _lock_lote(saldo, lote, validade):
    chave = f"{saldo.pk}|{lote}|{validade or ''}"
    sl = SaldoLote.objects.select_for_update().filter(chave=chave).first()
    return sl or SaldoLote.objects.create(saldo=saldo, lote=lote, validade=validade)


def _origem(obj):
    if obj is None:
        return {}
    return {"origem_tipo": ContentType.objects.get_for_model(obj), "origem_id": obj.pk}


def _pos_movimento(material, local):
    """Sincroniza o cache de Equipamento.estoque_atual e agenda alerta de mínimo."""
    if not material.equipamento_epi_id:
        return
    from seguranca_trabalho.models import Equipamento
    total = (SaldoEstoque.objects
             .filter(material__equipamento_epi_id=material.equipamento_epi_id,
                     local__filial_id=local.filial_id)
             .aggregate(t=Sum("quantidade"))["t"] or 0)
    Equipamento.objects.filter(pk=material.equipamento_epi_id).update(estoque_atual=int(total))
    transaction.on_commit(lambda: verificar_minimo(material.equipamento_epi_id))


def verificar_minimo(equipamento_id):
    from seguranca_trabalho.models import Equipamento
    eq = Equipamento.objects.filter(pk=equipamento_id).first()
    if eq and eq.abaixo_do_minimo:
        logger.warning("EPI abaixo do mínimo: %s (%s/%s)", eq, eq.estoque_atual, eq.estoque_minimo)
        # ponto de extensão: notificação / gerar Pedido de reposição automático


# ── Entrada ──────────────────────────────────────────────────────────────────

@transaction.atomic
def entrada(*, material, local, quantidade, usuario, custo_unitario=None, tipo=T.ENTRADA,
            origem=None, chave=None, lote="", validade=None, contrato=None,
            funcionario=None, justificativa=""):
    """Retorna (movimento, criado). Idempotente pela `chave`."""
    if tipo not in MovimentoEstoque.POSITIVOS:
        raise ValidationError("Tipo inválido para entrada.")
    if tipo == T.AJUSTE_ENTRADA and not justificativa:
        raise ValidationError("Ajuste exige justificativa.")
    if chave and (mov := MovimentoEstoque.objects.filter(chave_idempotencia=chave).first()):
        return mov, False

    q = _qtd(material, quantidade)
    saldo = _lock_saldo(material, local)
    custo = Decimal(str(custo_unitario)) if custo_unitario is not None else saldo.custo_medio

    novo = saldo.quantidade + q
    if tipo == T.ENTRADA:  # só compra altera custo médio
        saldo.custo_medio = ((saldo.quantidade * saldo.custo_medio + q * custo) / novo
                             ).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    saldo.quantidade = novo
    saldo.save(update_fields=["quantidade", "custo_medio", "atualizado_em"])

    sl = _lock_lote(saldo, lote or "", validade)
    SaldoLote.objects.filter(pk=sl.pk).update(quantidade=F("quantidade") + q)

    mov = MovimentoEstoque.objects.create(
        tipo=tipo, material=material, local=local, lote=lote or "", validade=validade,
        quantidade=q, custo_unitario=custo, saldo_apos=novo, contrato=contrato,
        funcionario=funcionario, chave_idempotencia=chave, usuario=usuario,
        justificativa=justificativa, **_origem(origem),
    )
    _pos_movimento(material, local)
    return mov, True


# ── Saída (FEFO) ─────────────────────────────────────────────────────────────

@transaction.atomic
def saida(*, material, local, quantidade, usuario, tipo=T.SAIDA, origem=None, chave=None,
          lote=None, contrato=None, funcionario=None, justificativa="",
          bloquear_vencidos=True):
    """Baixa respeitando FEFO. Retorna lista de movimentos (1 por lote consumido)."""
    if tipo in MovimentoEstoque.POSITIVOS:
        raise ValidationError("Tipo inválido para saída.")
    if tipo in (T.AJUSTE_SAIDA, T.BAIXA) and not justificativa:
        raise ValidationError("Baixa/ajuste exige justificativa.")
    if chave:
        existentes = list(MovimentoEstoque.objects.filter(chave_idempotencia__startswith=f"{chave}#"))
        if existentes:
            return existentes

    q = _qtd(material, quantidade)
    saldo = _lock_saldo(material, local)
    if saldo.quantidade < q:
        raise EstoqueInsuficiente(
            f"Saldo insuficiente de {material} em {local}: {saldo.quantidade} < {q}."
        )

    hoje = timezone.localdate()
    lotes = saldo.lotes.select_for_update().filter(quantidade__gt=0)
    if lote is not None:
        lotes = lotes.filter(lote=lote)
    if bloquear_vencidos and material.classificacao == CategoriaMaterial.EPI:
        lotes = lotes.exclude(validade__lt=hoje)
    lotes = lotes.order_by(F("validade").asc(nulls_last=True), "id")

    restante, movs, atual = q, [], saldo.quantidade
    for i, sl in enumerate(lotes):
        if restante <= 0:
            break
        tira = min(sl.quantidade, restante)
        SaldoLote.objects.filter(pk=sl.pk).update(quantidade=F("quantidade") - tira)
        restante -= tira
        atual -= tira
        movs.append(MovimentoEstoque(
            tipo=tipo, material=material, local=local, lote=sl.lote, validade=sl.validade,
            quantidade=tira, custo_unitario=saldo.custo_medio, saldo_apos=atual,
            contrato=contrato, funcionario=funcionario, usuario=usuario,
            chave_idempotencia=f"{chave}#{i}" if chave else None,
            justificativa=justificativa, **_origem(origem),
        ))

    if restante > 0:
        raise EstoqueInsuficiente(
            f"{material}: faltam {restante} em lotes válidos (lotes vencidos são bloqueados)."
        )

    saldo.quantidade = atual
    saldo.save(update_fields=["quantidade", "atualizado_em"])
    for m in movs:
        m.save()
    _pos_movimento(material, local)
    return movs


# ── Requisição (Consumo e Ferramenta por quantidade) ─────────────────────────

def requisitar_material(*, material, filial, contrato, quantidade, usuario, ref,
                        funcionario=None, justificativa=""):
    """`ref` = UUID gerado no form (hidden) → evita baixa duplicada por duplo clique."""
    if material.classificacao == CategoriaMaterial.EPI:
        raise ValidationError("EPI deve sair por Entrega de EPI (Ficha NR-6).")
    if material.controle == ControleEstoque.PATRIMONIO:
        raise ValidationError("Ferramenta patrimoniada sai por empréstimo, não por requisição.")
    return saida(
        material=material, local=local_padrao(material, filial, contrato),
        quantidade=quantidade, usuario=usuario, chave=f"REQ-{ref}",
        contrato=contrato, funcionario=funcionario, justificativa=justificativa,
    )

@transaction.atomic
def estornar(*, movimento, usuario, motivo):
    """Estorno nunca apaga: lança o movimento inverso. Idempotente."""
    if not motivo:
        raise ValidationError("Estorno exige motivo.")
    chave = f"EST-{movimento.pk}"
    kw = dict(material=movimento.material, local=movimento.local,
              quantidade=movimento.quantidade, usuario=usuario, origem=movimento,
              lote=movimento.lote, contrato=movimento.contrato,
              funcionario=movimento.funcionario, justificativa=f"Estorno #{movimento.pk}: {motivo}")
    if movimento.tipo in MovimentoEstoque.POSITIVOS:
        return saida(tipo=T.AJUSTE_SAIDA, chave=chave, **kw)
    kw.pop("lote")
    return entrada(tipo=T.AJUSTE_ENTRADA, chave=chave, lote=movimento.lote,
                   validade=movimento.validade, **kw)[0]
