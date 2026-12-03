# tests/test_recebimento.py
from decimal import Decimal
import pytest
from django.core.exceptions import ValidationError
from estoque.services.recebimento import receber_pc
from ferramentas.models import Ferramenta

@pytest.mark.django_db
def test_recebimento_parcial_e_reenvio(pc_ferramenta_patrimonio, usuario):
    pc, item = pc_ferramenta_patrimonio  # fixture: item com quantidade=5, controle=PATRIMONIO
    linha = [{"item_id": item.pk, "quantidade": "2"}]

    receber_pc(pc_id=pc.pk, linhas=linha, usuario=usuario, ref="A")
    receber_pc(pc_id=pc.pk, linhas=linha, usuario=usuario, ref="A")  # reenvio
    receber_pc(pc_id=pc.pk, linhas=[{"item_id": item.pk, "quantidade": "3"}],
               usuario=usuario, ref="B")

    item.refresh_from_db()
    assert item.quantidade_recebida == Decimal("5")
    qs = Ferramenta._base_manager.filter(item_pedido_compra=item)
    assert qs.count() == 5
    assert not qs.exclude(status=Ferramenta.Status.PENDENTE_PATRIMONIO).exists()

    assert not qs.filter(localizacao_padrao="").exists()


@pytest.mark.django_db
def test_patrimonio_fracionado(pc_ferramenta_patrimonio, usuario):
    pc, item = pc_ferramenta_patrimonio
    with pytest.raises(ValidationError):
        receber_pc(pc_id=pc.pk, linhas=[{"item_id": item.pk, "quantidade": "1.5"}],
                   usuario=usuario, ref="C")
