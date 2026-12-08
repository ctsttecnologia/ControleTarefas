
import base64
import binascii

from django.core.exceptions import ValidationError

PREFIXO_PNG = 'data:image/png;base64,'


def validar_assinatura(b64: str, max_kb: int = 500) -> bytes:
    """Valida a assinatura em base64 vinda do canvas e devolve os bytes do PNG."""
    if not b64 or not b64.startswith(PREFIXO_PNG):
        raise ValidationError("Assinatura obrigatória.")
    try:
        raw = base64.b64decode(b64[len(PREFIXO_PNG):], validate=True)
    except (binascii.Error, ValueError):
        raise ValidationError("Assinatura inválida.")
    if len(raw) > max_kb * 1024 or not raw.startswith(b'\x89PNG'):
        raise ValidationError("Assinatura inválida.")
    return raw


