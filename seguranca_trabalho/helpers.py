
# helpers.py

from django.utils.safestring import mark_safe
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction


def _desempacotar(res):
    """Padroniza o retorno de entrada()/saida() como (movimento, criado)."""
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
        return res
    if isinstance(res, (list, tuple)):
        return (res[0] if res else None), bool(res)
    return res, res is not None


def registrar_movimentacao_estoque(
    equipamento, tipo, quantidade, responsavel, justificativa,
    filial=None, entrega_associada=None, chave=None, tipo_v2=None,
):
    """
    Fachada de compatibilidade: o saldo é alterado SOMENTE por estoque.services.
    MovimentacaoEstoque continua sendo gravada como espelho de auditoria (NR-6 / Ficha EPI);
    os signals legados estão desligados (ESTOQUE_V2), então ela não altera estoque_atual.
    """
    from estoque import services as estoque
    from estoque.models import MovimentoEstoque
    from suprimentos.models import Material
    from .models import MovimentacaoEstoque

    filial = filial or equipamento.filial
    if filial is None:
        raise ValidationError(f"'{equipamento.nome}' sem filial definida.")

    mat = Material.objects.filter(equipamento_epi=equipamento).first()
    if mat is None:
        raise ValidationError(
            f"'{equipamento.nome}' não possui Material vinculado em Suprimentos."
        )


    T = MovimentoEstoque.Tipo
    chave = chave or f"SST-{uuid.uuid4()}"
    kw = dict(
        material=mat, local=estoque.local_padrao(mat, filial),
        quantidade=quantidade, usuario=responsavel,
        chave=chave, justificativa=justificativa, origem=entrega_associada,
    )

    with transaction.atomic():
        if tipo == "ENTRADA":
            _, criado = _desempacotar(estoque.entrada(tipo=tipo_v2 or T.AJUSTE_ENTRADA, **kw))
        elif tipo == "SAIDA":
            func = getattr(getattr(entrega_associada, "ficha", None), "funcionario", None)
            _, criado = _desempacotar(estoque.saida(
                tipo=tipo_v2 or (T.SAIDA if entrega_associada else T.AJUSTE_SAIDA),
                funcionario=func, **kw,
            ))
        else:
            raise ValidationError(f"Tipo inválido: {tipo}")

        if not criado:  # reenvio do mesmo formulário
            return MovimentacaoEstoque.objects.filter(
                equipamento=equipamento, entrega_associada=entrega_associada, tipo=tipo,
            ).first()

        return MovimentacaoEstoque.objects.create(
            equipamento=equipamento, tipo=tipo, quantidade=quantidade,
            justificativa=justificativa, responsavel=responsavel,
            filial=filial, entrega_associada=entrega_associada,
        )
