
from io import BytesIO

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from estoque.relatorios import RELATORIOS

SLUGS = list(RELATORIOS)


@pytest.mark.django_db
@pytest.mark.parametrize("slug", SLUGS)
@pytest.mark.parametrize("formato,mime", [
    ("xlsx", "spreadsheetml"),
    ("csv", "text/csv"),
    ("pdf", "application/pdf"),
])
def test_exportacao(admin_client, slug, formato, mime):
    resp = admin_client.get(reverse("estoque:exportar", args=[slug, formato]))
    assert resp.status_code == 200
    assert mime in resp["Content-Type"]
    assert resp["Content-Disposition"].endswith(f'.{formato}"')


@pytest.mark.django_db
@pytest.mark.parametrize("slug", SLUGS)
def test_xlsx_estrutura(admin_client, slug):
    resp = admin_client.get(reverse("estoque:exportar", args=[slug, "xlsx"]))
    ws = load_workbook(BytesIO(resp.content)).active
    assert ws["A1"].value == RELATORIOS[slug].titulo
    assert [c.value for c in ws[5]] == [c for c, _ in RELATORIOS[slug].colunas]
    assert ws.freeze_panes == "A6"


@pytest.mark.django_db
def test_formato_invalido(admin_client):
    resp = admin_client.get(reverse("estoque:exportar", args=["saldo", "doc"]))
    assert resp.status_code == 404
