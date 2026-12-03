# conftest.py
import itertools
from datetime import date
from decimal import Decimal

import pytest
from django.db import models
from django.utils import timezone

from suprimentos.models import (ControleEstoque, ItemPedidoCompra, Material,
                                PedidoCompra)

_seq = itertools.count(1)


def _obrigatorio(f):
    return not (f.primary_key or f.null or f.blank or f.has_default()
                or getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False))


def _valor(f, cache):
    n = next(_seq)
    if f.choices:
        return f.choices[0][0]
    if f.is_relation:
        rel = f.related_model
        if rel in cache and not f.one_to_one:
            return cache[rel]
        obj = make(rel, _cache=cache)
        cache.setdefault(rel, obj)
        return obj
    if isinstance(f, models.EmailField):
        return f"t{n}@teste.com"
    if isinstance(f, (models.CharField, models.TextField)):
        return f"T{n}"[: f.max_length or 50]
    if isinstance(f, models.DecimalField):
        return Decimal("1")
    if isinstance(f, (models.IntegerField, models.FloatField)):
        return 1
    if isinstance(f, models.DateTimeField):
        return timezone.now()
    if isinstance(f, models.DateField):
        return date.today()
    if isinstance(f, models.BooleanField):
        return False
    raise TypeError(f"{f.model.__name__}.{f.name}: tipo {f.get_internal_type()} não suportado")


def make(Model, _cache=None, **kw):
    """Cria uma instância preenchendo automaticamente os campos obrigatórios."""
    cache = {} if _cache is None else _cache
    for f in Model._meta.concrete_fields:
        if f.name in kw or f.attname in kw or not _obrigatorio(f):
            continue
        kw[f.name] = _valor(f, cache)
    return Model._base_manager.create(**kw)


@pytest.fixture
def usuario(django_user_model, db):
    return django_user_model.objects.create_user(
        username="tester", email="tester@teste.com", password="x")


@pytest.fixture
def pc_ferramenta_patrimonio(usuario):
    from usuario.models import Filial
    filial = make(Filial)
    contrato = make(PedidoCompra._meta.get_field("solicitacao").related_model
                    ._meta.get_field("contrato").related_model, filial=filial)
    cache = {type(usuario): usuario, Filial: filial, type(contrato): contrato}

    solicitacao = make(PedidoCompra._meta.get_field("solicitacao").related_model,
                       _cache=cache, contrato=contrato, solicitante=usuario)
    pc = make(PedidoCompra, _cache=cache, solicitacao=solicitacao, filial=filial,
              criado_por=usuario, status=PedidoCompra.StatusPC.EMITIDO)
    material = make(Material, _cache=cache, classificacao="FERRAMENTA",
                    controle=ControleEstoque.PATRIMONIO, descricao="Furadeira")
    item = make(ItemPedidoCompra, _cache=cache, pedido_compra=pc, material=material,
                quantidade=Decimal("5"), valor_unitario=Decimal("100"))
    return pc, item
