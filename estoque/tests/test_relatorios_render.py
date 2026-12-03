# estoque/tests/test_relatorios_render.py
import pytest
from django.urls import reverse
from estoque.relatorios import RELATORIOS

@pytest.mark.django_db
@pytest.mark.parametrize("slug", RELATORIOS.keys())
def test_relatorio_renderiza(admin_client, slug):
    assert admin_client.get(reverse("estoque:relatorio", args=[slug])).status_code == 200
