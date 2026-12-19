from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone


@transaction.atomic
def trocar_contrato(funcionario, novo_cliente, data_inicio=None, usuario=None, observacao=''):
    from departamento_pessoal.models import AlocacaoContrato, Funcionario, TransferenciaContrato

    # Trava o funcionário: serializa trocas simultâneas mesmo sem alocação aberta
    Funcionario._base_manager.select_for_update().filter(pk=funcionario.pk).first()

    data_inicio = data_inicio or timezone.localdate()
    atual = (AlocacaoContrato.objects.select_for_update()
             .filter(funcionario=funcionario, data_fim__isnull=True).first())

    if atual and atual.cliente_id == getattr(novo_cliente, 'pk', None):
        return atual

    if atual and data_inicio < atual.data_inicio:
        raise ValidationError(
            f'A data de início não pode ser anterior a {atual.data_inicio:%d/%m/%Y}.')

    origem = atual.cliente if atual else None
    if atual:
        atual.data_fim = data_inicio
        atual.save(update_fields=['data_fim'])

    # update() não dispara Funcionario.save() → sem hook duplicado
    Funcionario._base_manager.filter(pk=funcionario.pk).update(cliente=novo_cliente)
    funcionario.cliente = novo_cliente

    if novo_cliente is None:
        return None

    if origem:
        TransferenciaContrato.objects.create(
            funcionario=funcionario, contrato_origem=origem, contrato_destino=novo_cliente,
            data_transferencia=data_inicio, motivo=observacao, registrado_por=usuario,
        )

    return AlocacaoContrato.objects.create(
        funcionario=funcionario, cliente=novo_cliente, cliente_nome=str(novo_cliente),
        data_inicio=data_inicio, registrado_por=usuario, observacao=observacao,
    )


