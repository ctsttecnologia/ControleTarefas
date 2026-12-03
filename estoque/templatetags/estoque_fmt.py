
from datetime import date, datetime
from decimal import Decimal
from django import template
from django.utils import formats, timezone

register = template.Library()
NUMERICOS = {"moeda", "qtd"}


@register.filter
def com_formatos(linha, rel):
    return zip(linha, rel.fmts)


@register.filter
def alinhamento(fmt):
    return "text-end" if fmt in NUMERICOS else ""


@register.filter
def celula(v, fmt=""):
    if callable(v):
        v = v()
    if v is None or v == "":
        return ""
    if fmt == "moeda":
        return "R$ " + formats.number_format(v, 2, force_grouping=True)
    if fmt == "qtd":
        if isinstance(v, Decimal):
            v = v.quantize(Decimal(1)) if v == v.to_integral() else v.normalize()
        return formats.number_format(v, force_grouping=True)
    if isinstance(v, datetime):
        v = timezone.localtime(v) if timezone.is_aware(v) else v
        return formats.date_format(v, "d/m/Y H:i" if fmt != "data" else "d/m/Y")
    if isinstance(v, date):
        return formats.date_format(v, "d/m/Y")
    return formats.localize(v)
