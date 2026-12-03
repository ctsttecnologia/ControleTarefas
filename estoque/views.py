
import csv, logging
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils import timezone
from .relatorios import RELATORIOS
from core.utils import excel_safe

audit = logging.getLogger("auditoria")
LIMITE_EXPORT = 20_000



def _carregar(request, slug):
    rel = RELATORIOS.get(slug)
    if rel is None:
        raise Http404
    if not request.user.has_perm(rel.permissao):
        raise PermissionDenied
    form = rel.form(request.GET or None)
    dados = form.cleaned_data if form.is_valid() else {}
    return rel, form, rel.queryset(dados)


def _linhas(rel, objs):
    return [[fn(o) for _, fn in rel.colunas] for o in objs]

def _totais(rel, linhas):
    if not rel.totais:
        return None
    return [sum((l[i] or Decimal(0) for l in linhas), Decimal(0)) if i in rel.totais else ""
            for i in range(len(rel.colunas))]


@login_required
def relatorio(request, slug):
    rel, form, qs = _carregar(request, slug)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    params = request.GET.copy(); params.pop("page", None)
    return render(request, "estoque/relatorio.html", {
        "rel": rel, "slug": slug, "form": form, "page": page,
        "linhas": _linhas(rel, page), "params": params.urlencode(),
        "abas": [(s, r.titulo) for s, r in RELATORIOS.items()
                if request.user.has_perm(r.permissao)],
    })



@login_required
def exportar(request, slug, formato):
    rel, form, qs = _carregar(request, slug)
    objs = list(qs[:LIMITE_EXPORT])
    linhas, cab = _linhas(rel, objs), [c for c, _ in rel.colunas]
    audit.info("export rel=%s fmt=%s user=%s linhas=%s filtros=%s",
               slug, formato, request.user.pk, len(linhas), request.GET.dict())
    nome = f"{slug}_{timezone.localtime():%Y%m%d_%H%M}.{formato}"

    if formato == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp.write("\ufeff")                              # BOM p/ Excel
        w = csv.writer(resp, delimiter=";")
        w.writerow(cab)
        for l in linhas:
            w.writerow([str(v).replace(".", ",") if isinstance(v, Decimal) else excel_safe(v) for v in l])

    elif formato == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
        wb = Workbook(); ws = wb.active; ws.title = rel.titulo[:31]
        ws.append(cab)
        for c in ws[1]: c.font = Font(bold=True)
        for l in linhas:
            ws.append([excel_safe(timezone.localtime(v).replace(tzinfo=None)
                        if getattr(v, "tzinfo", None) else v) for v in l])
        ws.freeze_panes, ws.auto_filter.ref = "A2", ws.dimensions
        for i, c in enumerate(cab, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, len(c) + 4)
        resp = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        wb.save(resp)

    elif formato == "pdf":
        from weasyprint import HTML
        html = render_to_string("estoque/pdf/relatorio.html", {
            "rel": rel, "cab": cab, "linhas": linhas, "totais": _totais(rel, linhas),
            "filtros": {k: v for k, v in (form.cleaned_data if form.is_valid() else {}).items() if v},
            "truncado": len(objs) == LIMITE_EXPORT,
            "emitido_por": request.user, "emitido_em": timezone.localtime()}, request=request)
        resp = HttpResponse(HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf(),
                            content_type="application/pdf")
        disp = "inline" if request.GET.get("imprimir") else "attachment"
        resp["Content-Disposition"] = f'{disp}; filename="{nome}"'
        return resp
    else:
        raise Http404

    resp["Content-Disposition"] = f'attachment; filename="{nome}"'
    return resp


