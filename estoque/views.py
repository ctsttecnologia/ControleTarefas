
import csv
import logging
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils import timezone

from core.utils import excel_safe
from estoque.exportar_xlsx import gerar_xlsx
from .relatorios import RELATORIOS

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


def _filtros(form):
    dados = form.cleaned_data if form.is_valid() else {}
    return {form.fields[k].label or k: v for k, v in dados.items() if v}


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
    params = request.GET.copy()
    params.pop("page", None)
    linhas = _linhas(rel, page)
    return render(request, "estoque/relatorio.html", {
        "rel": rel, "slug": slug, "form": form, "page": page,
        "linhas": linhas, "totais": _totais(rel, linhas),   # total da página
        "params": params.urlencode(),
        "abas": [(s, r.titulo) for s, r in RELATORIOS.items()
                 if request.user.has_perm(r.permissao)],
    })


@login_required
def exportar(request, slug, formato):
    if formato not in ("csv", "xlsx", "pdf"):
        raise Http404
    rel, form, qs = _carregar(request, slug)
    objs = list(qs[:LIMITE_EXPORT])
    linhas = _linhas(rel, objs)
    cab = [c for c, _ in rel.colunas]
    filtros = _filtros(form)
    base = f"{slug}_{timezone.localtime():%Y%m%d_%H%M}"
    audit.info("export rel=%s fmt=%s user=%s linhas=%s filtros=%s",
               slug, formato, request.user.pk, len(linhas), request.GET.dict())

    if formato == "xlsx":
        return gerar_xlsx(rel, linhas, filtros, request.user, nome_arquivo=base,
                          filial=str(getattr(request.user, "filial", "") or ""))

    if formato == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp.write("\ufeff")
        w = csv.writer(resp, delimiter=";")
        w.writerow(cab)
        for l in linhas:
            w.writerow([str(v).replace(".", ",") if isinstance(v, Decimal) else excel_safe(v)
                        for v in l])
        resp["Content-Disposition"] = f'attachment; filename="{base}.csv"'
        return resp

    from weasyprint import HTML
    html = render_to_string("estoque/pdf/relatorio.html", {
        "rel": rel, "linhas": linhas, "totais": _totais(rel, linhas),
        "filtros": filtros, "truncado": len(objs) == LIMITE_EXPORT,
        "emitido_por": request.user, "emitido_em": timezone.localtime(),
    }, request=request)
    pdf = HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf()
    resp = HttpResponse(pdf, content_type="application/pdf")
    disp = "inline" if request.GET.get("imprimir") else "attachment"
    resp["Content-Disposition"] = f'{disp}; filename="{base}.pdf"'
    return resp

