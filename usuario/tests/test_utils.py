
from email.headerregistry import Group
from unittest.mock import MagicMock
import pytest
from suprimentos.permissions import is_gerente
from usuario.models import Usuario
from core.constants import SESSION_FILIAL_ATIVA
from core.utils import get_filial_ativa


@pytest.mark.django_db
def test_get_filial_ativa_fallback_filial_padrao(usuario_factory, filial_a, filial_b):
    user = usuario_factory()
    user.filial_ativa = filial_a
    user.save()
    filial_a.usuarios_permitidos.add(user)   # ← faltava

    request = MagicMock()
    request.session = {}

    assert get_filial_ativa(user, request) == filial_a

@pytest.mark.django_db
def test_get_filial_ativa_fallback_sem_permissao_retorna_none(usuario_factory, filial_a):
    """Garante a regra de segurança: filial_ativa sem permissão é ignorada."""
    user = usuario_factory()
    user.filial_ativa = filial_a
    user.save()

    request = MagicMock()
    request.session = {}

    assert get_filial_ativa(user, request) is None

def test_get_filial_ativa_anonimo():
    user = MagicMock(is_authenticated=False)
    assert get_filial_ativa(user, None) is None

def test_sessao_ignora_filial_nao_permitida(rf, usuario_comum, filial_b):
    request = rf.get("/")
    request.user = usuario_comum
    request.session = {SESSION_FILIAL_ATIVA: filial_b.pk}
    assert get_filial_ativa(usuario_comum, request) == usuario_comum.filial_ativa

