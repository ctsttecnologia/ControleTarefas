
import base64
import logging
from io import BytesIO

from django.template.loader import render_to_string

from .utils import get_logo_base64

logger = logging.getLogger(__name__)
TEMPLATE = 'ferramentas/termo_pdf_template.html'


def assinatura_base64(obj):
    """Lê a assinatura direto do storage (privado/Cloudinary), sem HTTP."""
    campo = getattr(obj, 'assinatura_imagem', None)
    if not campo:
        return None
    try:
        with campo.open('rb') as f:
            dados = f.read()
        mime = 'image/jpeg' if campo.name.lower().endswith(('.jpg', '.jpeg')) else 'image/png'
        return f"data:{mime};base64,{base64.b64encode(dados).decode()}"
    except Exception:
        logger.warning("Assinatura ilegível em %s #%s", type(obj).__name__, obj.pk)
        return None


def gerar_pdf(html_string, base_url):
    """WeasyPrint (com fetcher restrito, anti-SSRF) → fallback xhtml2pdf."""
    try:
        from weasyprint import HTML, default_url_fetcher

        def fetcher(url, *a, **k):
            if not url.startswith(('data:', base_url)):
                raise ValueError(f"URL bloqueada: {url}")
            return default_url_fetcher(url, *a, **k)

        return HTML(string=html_string, base_url=base_url, url_fetcher=fetcher).write_pdf()
    except (ImportError, OSError) as e:
        logger.warning("WeasyPrint indisponível (%s). Usando xhtml2pdf.", e)

    try:
        from xhtml2pdf import pisa
    except ImportError:
        raise RuntimeError("Nenhum gerador de PDF disponível. pip install xhtml2pdf")

    def link_callback(uri, rel):
        if uri.startswith('data:'):
            return uri
        raise ValueError("Recurso externo bloqueado.")

    buf = BytesIO()
    status = pisa.CreatePDF(html_string, dest=buf, link_callback=link_callback)
    if status.err:
        raise RuntimeError(f"xhtml2pdf retornou {status.err} erro(s).")
    return buf.getvalue()


def render_termo_pdf(termo, request, logo=None):
    html = render_to_string(TEMPLATE, {
        'termo': termo,
        'itens': termo.itens.all(),
        'logo_base64': logo or get_logo_base64(),
        'assinatura_base64': assinatura_base64(termo),
    }, request=request)
    return gerar_pdf(html, request.build_absolute_uri('/'))

