
# departamento_pessoal/templatetags/dp_extras.py
from django import template
import hashlib


register = template.Library()


CORES_AVATAR = ['#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6', '#06b6d4', '#ec4899', '#84cc16']

@register.filter
def pode_ver_salario(user):
    return user.is_superuser or user.has_perm('departamento_pessoal.view_salario')

@register.filter
def iniciais(nome):
    partes = [p for p in (nome or '').split() if len(p) > 2] or (nome or '?').split()
    if not partes:
        return '?'
    return (partes[0][0] + (partes[-1][0] if len(partes) > 1 else '')).upper()

@register.filter
def cor_avatar(valor):
    """Cor fixa por funcionário, calculada localmente."""
    idx = int(hashlib.md5(str(valor).encode()).hexdigest(), 16) % len(CORES_AVATAR)
    return CORES_AVATAR[idx]