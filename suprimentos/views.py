
# suprimentos/views.py
from importlib import import_module
import io
import json
import logging
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.contrib.auth.mixins import LoginRequiredMixin
import openpyxl
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from django.template.loader import render_to_string
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import (
    CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView, View,
)
from .services import sincronizar_material
from core.mixins import (
    AppPermissionMixin, FilialCreateMixin, RequireActiveFilialMixin,
    ViewFilialScopedMixin, escopo_filial, get_object_filial,
)
from core.utils import get_filial_ativa
from .forms import (
    AnexoPedidoForm, AprovarPedidoForm, ContratoForm, CotacaoCabecalhoForm,
    CotacaoItemValorFormSet, EntregaPedidoCompraForm, ItemPedidoFormSet,
    MaterialForm, ParceiroForm, PedidoForm, VerbaContratoForm,
)
from .models import (
    AnexoPedido, CategoriaMaterial, Contrato, Cotacao, EntregaAnexo,
    HistoricoPedido, HistoricoSolicitacao, ItemPedidoCompra, ItemSolicitacao,
    Material, Parceiro, Pedido, PedidoCompra, SolicitacaoCompra, TipoMaterial,
    UnidadeMedida, VerbaContrato,
)
from .utils import _registrar_historico, validar_cnpj

logger = logging.getLogger(__name__)

CAMPOS_VERBA = {
    CategoriaMaterial.EPI:        ("verba_epi", "saldo_epi"),
    CategoriaMaterial.CONSUMO:    ("verba_consumo", "saldo_consumo"),
    CategoriaMaterial.FERRAMENTA: ("verba_ferramenta", "saldo_ferramenta"),
}
SALDO_POR_CLASSIF = {c: v[1] for c, v in CAMPOS_VERBA.items()}
PC_FINALIZADOS = (
    PedidoCompra.StatusPC.ENTREGUE,
    PedidoCompra.StatusPC.RECEBIDO,
    PedidoCompra.StatusPC.CANCELADO,
)

SLOTS_FORNECEDOR = 2  # fornecedor 1 e fornecedor 2 (aceita ?slots=3)

def _carregar_servico_recebimento():
    """Importa o serviço sob demanda para não falhar ao carregar as views."""
    try:
        return import_module(f"{__package__}.services.recebimento")
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.services.recebimento":
            raise
        return None


# ═════════════════════ BASE ═════════════════════
class SuprimentosMixin(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin):
    app_label_required = "suprimentos"

def _materiais_filial(request):
    return escopo_filial(Material.objects.all(), request, incluir_globais=True)


def _sol(request, pk, qs=None):
    return get_object_filial(request, qs or SolicitacaoCompra, pk=pk)


def _pc(request, pk, qs=None):
    return get_object_filial(request, qs or PedidoCompra, pk=pk)


class MaterialPrecosMixin:
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        precos = dict(_materiais_filial(self.request).values_list("pk", "valor_unitario"))
        ctx["material_precos_json"] = json.dumps(
            {str(k): v for k, v in precos.items()}, cls=DjangoJSONEncoder)
        return ctx

# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def _obter_verba_do_mes(sol):
    ref = sol.data_necessaria or timezone.now().date()
    try:
        return sol.contrato.verba_do_mes(ref.year, ref.month), None
    except Exception:
        logger.exception("Falha ao obter verba (contrato=%s)", sol.contrato_id)
        return None, "Não foi possível consultar a verba do contrato."


def _agrupar_por_fornecedor(itens):
    """Agrupa itens aprovados por fornecedor (preview e impressão)."""
    grupos = {}
    for item in itens:
        cot = item.cotacao_escolhida
        g = grupos.setdefault(cot.fornecedor_id, {
            "fornecedor": cot.fornecedor, "itens": [], "total": Decimal("0.00"),
            "prazos": [], "pagamentos": set(),
        })
        item.valor_cotado, item.total_cotado = cot.valor_unitario, cot.valor_total
        g["itens"].append(item)
        g["total"] += cot.valor_total
        if cot.prazo_entrega_dias is not None:
            g["prazos"].append(cot.prazo_entrega_dias)
        if cot.condicoes_pagamento:
            g["pagamentos"].add(cot.condicoes_pagamento.strip())

    out = []
    for g in grupos.values():
        prazos, pags = g.pop("prazos"), g.pop("pagamentos")
        g["prazo"] = max(prazos) if prazos else None
        g["pagamento"] = (next(iter(pags)) if len(pags) == 1
                          else "Variadas" if pags else None)
        g["pagamentos_lista"] = " | ".join(sorted(pags))
        out.append(g)
    return sorted(out, key=lambda d: d["total"])


def _itens_aprovados(sol):
    return sol.itens.filter(
        status=ItemSolicitacao.StatusItem.APROVADO,
        cotacao_escolhida__isnull=False,
    ).select_related("cotacao_escolhida__fornecedor", "material")


# ═════════════════════════════════════════════════════════════
# DASHBOARD
# ═════════════════════════════════════════════════════════════
class SuprimentosDashboard(SuprimentosMixin, TemplateView):
    template_name = "suprimentos/dashboard.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        r = self.request
        hoje = timezone.now()
        ano, mes = hoje.year, hoje.month
        zero = Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2))
        SC, PC = SolicitacaoCompra.StatusChoices, PedidoCompra.StatusPC

        pedidos = escopo_filial(Pedido.objects.all(), r)
        sols = escopo_filial(SolicitacaoCompra.objects.all(), r)
        pcs = escopo_filial(PedidoCompra.objects.all(), r)
        itens_pc = escopo_filial(ItemPedidoCompra.objects.all(), r, "pedido_compra__filial")

        sc_counts = dict(sols.values_list("status").annotate(t=Count("id")))
        sc = lambda *s: sum(sc_counts.get(x, 0) for x in s)

        abertos = pcs.filter(status__in=[PC.ENVIADO_FORNECEDOR, PC.EMITIDO, PC.ENTREGA_PARCIAL])
        atrasados = abertos.filter(data_entrega_prevista__lt=hoje.date())
        pcs_mes = pcs.filter(data_emissao__year=ano, data_emissao__month=mes).exclude(status=PC.CANCELADO)
        labels = dict(CategoriaMaterial.choices)

        evolucao = (pcs.filter(data_emissao__gte=(hoje - timedelta(days=180)).date())
                    .exclude(status=PC.CANCELADO)
                    .annotate(m=TruncMonth("data_emissao")).values("m")
                    .annotate(t=Coalesce(Sum("valor_total"), zero)).order_by("m"))

        ctx.update({
            "pedidos_pendentes": pedidos.filter(status=Pedido.StatusChoices.PENDENTE).count(),
            "solicitacoes_cotacao": sc(SC.FAZER_COTACAO),
            "solicitacoes_aprovacao": sc(SC.EM_APROVACAO),
            "pcs_pendentes_entrega": abertos.count(),
            "pcs_atrasados": atrasados.count(),
            "valor_comprado_mes": pcs_mes.aggregate(t=Coalesce(Sum("valor_total"), zero))["t"],
            "compras_classif": [
                {"label": labels.get(x["material__classificacao"], x["material__classificacao"]),
                 "total": x["total"]}
                for x in itens_pc.filter(pedido_compra__data_emissao__year=ano,
                                         pedido_compra__data_emissao__month=mes)
                .exclude(pedido_compra__status=PC.CANCELADO)
                .values("material__classificacao")
                .annotate(total=Coalesce(Sum("valor_total"), zero)).order_by("-total")
            ],
            "evolucao_labels": [e["m"].strftime("%m/%Y") for e in evolucao if e["m"]],
            "evolucao_valores": [float(e["t"]) for e in evolucao if e["m"]],
            "top_fornecedores": pcs_mes.values("fornecedor__nome_fantasia")
                .annotate(total=Coalesce(Sum("valor_total"), zero), qtd=Count("id"))
                .order_by("-total")[:5],
            "funil": {
                "pedidos_aprovados": pedidos.filter(status=Pedido.StatusChoices.APROVADO).count(),
                "em_cotacao": sc(SC.FAZER_COTACAO, SC.COTACAO_ENVIADA),
                "em_aprovacao": sc(SC.EM_APROVACAO, SC.APROVADO),
                "pc_gerado": sc(SC.ENVIAR_PEDIDO, SC.PEDIDO_GERADO),
                "em_entrega": sc(SC.EM_ENTREGA),
                "finalizado": sc(SC.FINALIZADO),
            },
            "ultimos_pedidos": pedidos.select_related("contrato", "solicitante")
                .order_by("-data_pedido")[:8],
            "entregas_atrasadas": atrasados.select_related("fornecedor")
                .order_by("data_entrega_prevista")[:5],
        })
        return ctx


# ═════════════════════ 1. PEDIDO ═════════════════════
class PedidoListView(SuprimentosMixin, ListView):
    model = Pedido
    template_name = "suprimentos/pedido_list.html"
    context_object_name = "pedidos"
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().select_related("contrato", "solicitante").order_by("-data_pedido")
        if status := self.request.GET.get("status"):
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["status_choices"] = Pedido.StatusChoices.choices
        return ctx


class PedidoDetailView(SuprimentosMixin, DetailView):
    model = Pedido
    template_name = "suprimentos/pedido_detail.html"
    context_object_name = "pedido"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        p = self.object
        itens = list(p.itens.select_related("material"))
        ok, erros = p.verificar_verba()
        verba = VerbaContrato.objects.filter(
            contrato=p.contrato, ano=p.data_pedido.year, mes=p.data_pedido.month).first()
        saldos = {c: getattr(verba, s) for c, (_, s) in CAMPOS_VERBA.items()} if verba else {}
        for i in itens:
            i.verba_saldo = saldos.get(i.material.classificacao)
        ctx.update(anexos=p.anexos.all(), historico=p.historico.all(),
                   verba_ok=ok, verba_erros=erros, verba_mes=verba, itens=itens)
        return ctx


class _PedidoFormBase(SuprimentosMixin, MaterialPrecosMixin):
    model = Pedido
    form_class = PedidoForm
    template_name = "suprimentos/pedido_form.html"
    historico_msg = ""

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        inst = getattr(self, "object", None)
        ctx.setdefault("formset", ItemPedidoFormSet(self.request.POST or None, instance=inst))
        return ctx

    @transaction.atomic
    def form_valid(self, form):
        formset = ItemPedidoFormSet(self.request.POST, instance=form.instance)
        if not formset.is_valid():
            return self.render_to_response(self.get_context_data(form=form, formset=formset))
        self.antes_de_salvar(form)
        self.object = form.save()
        formset.instance = self.object
        formset.save()
        HistoricoPedido.registrar(pedido=self.object, descricao=self.historico_msg,
                                  responsavel=self.request.user, status_novo=self.object.status)
        messages.success(self.request, f"Pedido {self.object.numero} salvo.")
        return redirect(self.object.get_absolute_url())

    def antes_de_salvar(self, form):
        pass


class PedidoCreateView(RequireActiveFilialMixin, _PedidoFormBase, CreateView):
    historico_msg = "Pedido criado (rascunho)."

    def antes_de_salvar(self, form):
        form.instance.solicitante = self.request.user
        form.instance.filial = self.request.filial_ativa      # ✅ era user.filial (None)
        if form.instance.filial is None:
            raise ValidationError("Selecione uma filial específica.")


class PedidoUpdateView(_PedidoFormBase, UpdateView):
    historico_msg = "Pedido editado."

    def get_queryset(self):  # ✅ só edita rascunho/revisão
        S = Pedido.StatusChoices
        return super().get_queryset().filter(status__in=[S.RASCUNHO, S.REVISAO])


class AnexoPedidoUploadView(SuprimentosMixin, View):
    def post(self, request, pk):
        pedido = get_object_filial(request, Pedido, pk=pk)
        form = AnexoPedidoForm(request.POST, request.FILES)
        if not form.is_valid():
            messages.error(request, "Erro ao enviar anexos.")
        else:
            obs = form.cleaned_data.get("observacao", "")
            arqs = request.FILES.getlist("arquivos")
            AnexoPedido.objects.bulk_create([
                AnexoPedido(pedido=pedido, arquivo=a, observacao=obs, enviado_por=request.user)
                for a in arqs])
            messages.success(request, f"{len(arqs)} anexo(s) enviado(s).")
        return redirect("suprimentos:pedido_detalhe", pk=pedido.pk)


@require_POST
@login_required
def pedido_submeter(request, pk):
    S = Pedido.StatusChoices
    with transaction.atomic():
        pedido = get_object_filial(request, Pedido.objects.select_for_update(), pk=pk)
        if pedido.status not in (S.RASCUNHO, S.REVISAO):
            messages.error(request, "Pedido não pode ser submetido neste status.")
        elif not pedido.itens.exists():
            messages.error(request, "Adicione ao menos um item.")
        else:
            anterior, pedido.status = pedido.status, S.PENDENTE
            pedido.save(update_fields=["status", "atualizado_em"])
            HistoricoPedido.registrar(pedido=pedido, descricao="Submetido para aprovação.",
                                      responsavel=request.user,
                                      status_anterior=anterior, status_novo=pedido.status)
            messages.success(request, "Pedido enviado para aprovação.")
    return redirect(pedido.get_absolute_url())



# ═════════════════════ 2. APROVAR PEDIDO ═════════════════════
@login_required
@permission_required("suprimentos.pode_aprovar_pedido", raise_exception=True)
def pedido_aprovar(request, pk):
    S = Pedido.StatusChoices
    pedido = get_object_filial(request, Pedido, pk=pk)
    if pedido.status != S.PENDENTE:
        messages.error(request, "Apenas pedidos PENDENTES podem ser avaliados.")
        return redirect(pedido.get_absolute_url())

    form = AprovarPedidoForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        decisao, motivo = form.cleaned_data["decisao"], form.cleaned_data["motivo"]
        with transaction.atomic():
            pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
            if pedido.status != S.PENDENTE:
                messages.warning(request, "Pedido já avaliado.")
                return redirect(pedido.get_absolute_url())
            anterior, pedido.aprovador = pedido.status, request.user

            if decisao == "APROVAR":
                pedido.status, pedido.data_aprovacao = S.APROVADO, timezone.now()
                desc = "Pedido aprovado."
            elif decisao == "REVISAR":
                pedido.status, pedido.motivo_revisao = S.REVISAO, motivo
                desc = f"Devolvido para revisão: {motivo}"
            else:
                pedido.status, pedido.motivo_reprovacao = S.REPROVADO, motivo
                desc = f"Reprovado: {motivo}"
            pedido.save()
            HistoricoPedido.registrar(pedido=pedido, descricao=desc, responsavel=request.user,
                                      status_anterior=anterior, status_novo=pedido.status)

            if decisao == "APROVAR":
                try:
                    sol = pedido.gerar_solicitacao_compra(request.user)
                    messages.success(request, f"Aprovado. Solicitação {sol.numero} gerada.")
                    return redirect(sol.get_absolute_url())
                except ValidationError as e:
                    messages.warning(request, f"Aprovado, mas: {'; '.join(e.messages)}")
            else:
                messages.info(request, desc)
        return redirect(pedido.get_absolute_url())

    return render(request, "suprimentos/pedido_aprovar.html", {
        "pedido": pedido, "form": form, "itens": pedido.itens.select_related("material"),
    })

@login_required
@permission_required("suprimentos.pode_cotar", raise_exception=True)
def solicitacao_montar_cotacao(request, pk):
    """Seleciona itens por fornecedor e gera o PDF de pedido de cotação."""
    sol = _sol(request, pk, SolicitacaoCompra.objects.select_related("contrato", "filial"))
    itens = list(sol.itens.select_related("material")
                 .exclude(status=ItemSolicitacao.StatusItem.CANCELADO))
    fornecedores = escopo_filial(
        Parceiro.objects.filter(eh_fornecedor=True, ativo=True), request
    ).order_by("nome_fantasia")
    try:
        slots = max(1, min(int(request.GET.get("slots", SLOTS_FORNECEDOR)), 6))
    except ValueError:
        slots = SLOTS_FORNECEDOR

    if request.method == "POST":
        slots = int(request.POST.get("slots", slots))
        grupos, usados = [], set()
        for n in range(1, slots + 1):
            fid = request.POST.get(f"fornecedor_{n}", "")
            if not fid.isdigit() or fid in usados:
                continue
            forn = fornecedores.filter(pk=fid).first()
            ids = {int(x) for x in request.POST.getlist(f"itens_{n}") if x.isdigit()}
            sel = [i for i in itens if i.pk in ids]
            if forn and sel:
                usados.add(fid)
                grupos.append({"fornecedor": forn, "itens": sel})

        if not grupos:
            messages.error(request, "Selecione um fornecedor e ao menos um item.")
            return redirect(request.path)

        ctx = {
            "solicitacao": sol, "grupos": grupos, "emitido_em": timezone.now(),
            "prazo_resposta": request.POST.get("prazo_resposta", ""),
            "observacoes": request.POST.get("observacoes", "").strip(),
            "usuario": request.user,
        }
        html = render_to_string("suprimentos/cotacao_solicitar_pdf.html", ctx, request=request)

        if request.POST.get("acao") == "preview":
            return HttpResponse(html)

        from weasyprint import HTML
        pdf = HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf()

        _registrar_historico(
            HistoricoSolicitacao.registrar, solicitacao=sol,
            descricao="Pedido de cotação gerado (PDF): " + ", ".join(
                f"{g['fornecedor'].nome_fantasia} ({len(g['itens'])} itens)" for g in grupos),
            responsavel=request.user, status_anterior=sol.status, status_novo=sol.status,
        )
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="cotacao_{sol.numero}.pdf"'
        return resp

    return render(request, "suprimentos/cotacao_montar.html", {
        "solicitacao": sol, "itens": itens, "fornecedores": fornecedores,
        "slots": range(1, slots + 1), "qtd_slots": slots,
    })

# ═════════════════════ 3. SOLICITAÇÃO ═════════════════════
class SolicitacaoListView(SuprimentosMixin, ListView):
    model = SolicitacaoCompra
    template_name = "suprimentos/solicitacao_list.html"
    context_object_name = "solicitacoes"
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().select_related("contrato", "solicitante", "comprador")
        if status := self.request.GET.get("status"):
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["status_choices"] = SolicitacaoCompra.StatusChoices.choices
        return ctx


class SolicitacaoDetailView(SuprimentosMixin, DetailView):
    # corpo idêntico ao atual (fluxo, get_context_data, _montar_comparativo);
    # só muda a herança — o get_queryset abaixo já vem filtrado pela filial.
    model = SolicitacaoCompra
    template_name = "suprimentos/solicitacao_detail.html"
    context_object_name = "solicitacao"

    FLUXO = [
        ("Solicitação", ()),
        ("Cotação", ("COTACAO_ENVIADA", "EM_APROVACAO", "APROVADO", "ENVIAR_PEDIDO",
                     "PEDIDO_GERADO", "EM_ENTREGA", "FINALIZADO")),
        ("Aprovação", ("APROVADO", "ENVIAR_PEDIDO", "PEDIDO_GERADO", "EM_ENTREGA", "FINALIZADO")),
        ("Pedido de Compra", ("PEDIDO_GERADO", "EM_ENTREGA", "FINALIZADO")),
    ]

    def get_queryset(self):
        return super().get_queryset().select_related(
            "pedido", "pedido__contrato", "solicitante", "comprador", "aprovador_cotacao")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        sol = self.object
        itens = list(
            sol.itens.select_related("material")
            .prefetch_related("cotacoes__fornecedor")
            .exclude(status=ItemSolicitacao.StatusItem.CANCELADO)
        )
        u, S = self.request.user, SolicitacaoCompra.StatusChoices
        st = sol.status
        em_cot = st in (S.FAZER_COTACAO, S.COTACAO_ENVIADA)
        pcs = list(sol.pedidos_compra.select_related("fornecedor"))
        total_cotado = Decimal("0.00")
        for i in itens:
            cots = list(i.cotacoes.all())
            menor = min(cots, key=lambda c: c.valor_unitario, default=None)
            i.lista_cotacoes = cots
            i.menor_valor = menor.valor_unitario if menor else None
            i.menor_total = menor.valor_total if menor else None
            total_cotado += i.menor_total or Decimal("0.00")

        ctx.update(
            itens=itens,
            total_cotado=total_cotado,
            comparativo=_montar_comparativo(itens),
            #fluxo=[{"label": l, "ok": i == 0 or sol.status in st}
                   #for i, (l, st) in enumerate(self.FLUXO)],
            historico=getattr(sol, "historico", None) and sol.historico.all(),
            pode_cotar=em_cot and u.has_perm("suprimentos.pode_cotar"),
            pode_enviar_aprovacao=st == S.COTACAO_ENVIADA and sol.todos_itens_cotados
                                  and u.has_perm("suprimentos.pode_cotar"),
            pode_aprovar_cotacao=st == S.EM_APROVACAO and u.has_perm("suprimentos.pode_aprovar_cotacao"),
            pode_montar_pc=st in (S.APROVADO, S.ENVIAR_PEDIDO) and u.has_perm("suprimentos.pode_montar_pc"),
            pedidos_compra=pcs, pc_gerado=bool(pcs),
            nav_cotacao=True, nav_aprovacao=st == S.EM_APROVACAO,
            anexos_cotacao=Cotacao.objects.filter(item_solicitacao__solicitacao=sol)
                .exclude(anexo_cotacao="").exclude(anexo_cotacao__isnull=True)
                .select_related("fornecedor"),
            #step_cotacao_done=not em_cot, step_cotacao_active=em_cot,
            #=st in (S.APROVADO, S.ENVIAR_PEDIDO, S.PEDIDO_GERADO, S.EM_ENTREGA, S.FINALIZADO),
            #step_aprov_active=st == S.EM_APROVACAO,
            #step_pc_done=st in (S.EM_ENTREGA, S.FINALIZADO),
            #step_pc_active=st in (S.APROVADO, S.ENVIAR_PEDIDO, S.PEDIDO_GERADO),
        )
        return ctx


@login_required
@permission_required("suprimentos.pode_cotar", raise_exception=True)
def cotacao_adicionar(request, solicitacao_pk):
    S = SolicitacaoCompra.StatusChoices
    solicitacao = _sol(request, solicitacao_pk)
    if solicitacao.status not in (S.FAZER_COTACAO, S.COTACAO_ENVIADA):
        messages.error(request, "Solicitação não está em cotação.")
        return redirect(solicitacao.get_absolute_url())

    itens = list(solicitacao.itens.select_related("material")
                 .exclude(status=ItemSolicitacao.StatusItem.CANCELADO))
    initial = [{"item_id": i.pk} for i in itens]
    cab_form = CotacaoCabecalhoForm(request.POST or None, request.FILES or None)
    formset = CotacaoItemValorFormSet(request.POST or None, initial=initial)

    if request.method == "POST" and cab_form.is_valid() and formset.is_valid():
        cd = cab_form.cleaned_data
        fornecedor = cd["fornecedor"]
        linhas = [f.cleaned_data for f in formset if f.cleaned_data.get("valor_unitario")]
        mapa = {i.pk: i for i in itens}
        if not linhas:
            messages.error(request, "Informe ao menos um valor por item.")
        else:
            try:
                with transaction.atomic():
                    sol = SolicitacaoCompra.objects.select_for_update().get(pk=solicitacao.pk)
                    criadas = 0
                    for linha in linhas:
                        item = mapa.get(linha["item_id"])
                        if not item:
                            continue
                        Cotacao.objects.create(   # UniqueConstraint garante duplicidade
                            item_solicitacao=item, fornecedor=fornecedor,
                            valor_unitario=linha["valor_unitario"],
                            prazo_entrega_dias=cd.get("prazo_entrega_dias"),
                            condicoes_pagamento=cd.get("condicoes_pagamento", ""),
                            validade_cotacao=cd.get("validade_cotacao"),
                            observacoes=cd.get("observacoes", ""),
                            anexo_cotacao=cd.get("anexo_cotacao") if criadas == 0 else None,
                            criado_por=request.user,
                        )
                        if item.status == ItemSolicitacao.StatusItem.PENDENTE_COTACAO:
                            item.status = ItemSolicitacao.StatusItem.COTADO
                            item.save(update_fields=["status"])
                        criadas += 1
                    if sol.status == S.FAZER_COTACAO:   # ✅ usa o objeto travado
                        sol.status = S.COTACAO_ENVIADA
                        sol.save(update_fields=["status", "atualizado_em"])
                messages.success(request, f"Cotação de {fornecedor.nome_fantasia}: {criadas} item(ns).")
                return redirect("suprimentos:solicitacao_detalhe", pk=solicitacao.pk)
            except IntegrityError:
                messages.error(request, f"'{fornecedor.nome_fantasia}' já cotou um ou mais itens.")

    return render(request, "suprimentos/cotacao_form.html", {
        "cab_form": cab_form, "formset": formset,
        "linhas": list(zip(formset.forms, itens)), "solicitacao": solicitacao,
    })


@require_POST
@login_required
@permission_required("suprimentos.pode_cotar", raise_exception=True)
def cotacao_excluir(request, pk):
    cot = get_object_filial(request, Cotacao, "item_solicitacao__solicitacao__filial", pk=pk)
    sol = cot.item_solicitacao.solicitacao
    S = SolicitacaoCompra.StatusChoices
    if sol.status not in (S.FAZER_COTACAO, S.COTACAO_ENVIADA):
        messages.error(request, "Não é possível excluir após envio para aprovação.")
    else:
        cot.delete()
        messages.success(request, "Cotação excluída.")
    return redirect(sol.get_absolute_url())


@require_POST
@login_required
@permission_required("suprimentos.pode_cotar", raise_exception=True)
def solicitacao_enviar_aprovacao(request, pk):
    S = SolicitacaoCompra.StatusChoices
    with transaction.atomic():
        sol = _sol(request, pk, SolicitacaoCompra.objects.select_for_update())
        if sol.status != S.COTACAO_ENVIADA:                 # ✅ trava de status
            messages.error(request, "Status não permite envio para aprovação.")
        elif not sol.todos_itens_cotados:
            messages.error(request, "Todos os itens precisam de ao menos 1 cotação.")
        else:
            sol.comprador, sol.data_cotacao = request.user, timezone.now().date()
            sol.status = S.EM_APROVACAO
            sol.save()
            messages.success(request, "Cotações enviadas para aprovação.")
    return redirect("suprimentos:solicitacao_detalhe", pk=sol.pk)


# ─────────────────────────────────────────────────────────────
# HELPERS — cotacao_aprovar
# ─────────────────────────────────────────────────────────────
def _coletar_escolhas(request, itens):
    """
    Lê as escolhas do POST e soma por classificação.
    Retorna: (escolhas, total_por_classif, erro_str_ou_None)
    """
    escolhas = []  # [(item, cotacao_ou_None)]
    total_por_classif = defaultdict(lambda: Decimal("0.00"))

    for item in itens:
        cotacao_id = request.POST.get(f"cotacao_{item.pk}", "").strip()

        if cotacao_id:
            # valida que o ID é numérico antes de consultar
            if not cotacao_id.isdigit():
                return [], total_por_classif, (
                    f"Cotação inválida para o item “{item.material.descricao}”."
                )
            cotacao = item.cotacoes.filter(pk=cotacao_id).first()
            if not cotacao:
                return [], total_por_classif, (
                    f"Cotação inválida para o item “{item.material.descricao}”."
                )
            escolhas.append((item, cotacao))
            total_por_classif[item.material.classificacao] += cotacao.valor_total
        else:
            escolhas.append((item, None))  # "Nenhum" → não comprar

    return escolhas, total_por_classif, None


def _checar_estouros(total_por_classif, verba, labels):
    """Retorna lista de mensagens de estouro por classificação."""
    estouros = []
    for classif, total in total_por_classif.items():
        campo_saldo = SALDO_POR_CLASSIF.get(classif)
        if not campo_saldo:
            continue
        saldo = getattr(verba, campo_saldo, None) or Decimal("0.00")
        if total > saldo:
            label = labels.get(classif, classif)
            estouros.append(
                f"{label}: escolhido R$ {total:.2f} > saldo R$ {saldo:.2f}"
            )
    return estouros


def _devolver_para_revisao(request, sol, msg_estouro, S):
    """Devolve o pedido vinculado para REVISÃO de forma atômica."""
    with transaction.atomic():
        pedido = getattr(sol, "pedido", None)
        if pedido is not None:
            status_anterior = pedido.status
            pedido.status = Pedido.StatusChoices.REVISAO
            pedido.motivo_revisao = msg_estouro
            pedido.save(update_fields=[
                "status", "motivo_revisao", "atualizado_em",
            ])
            _registrar_historico(
                HistoricoPedido.registrar,
                pedido=pedido,
                descricao=f"Devolvido para revisão (verba): {msg_estouro}",
                responsavel=request.user,
                status_anterior=status_anterior,
                status_novo=Pedido.StatusChoices.REVISAO,
            )

        _registrar_historico(
            HistoricoSolicitacao.registrar,
            solicitacao=sol,
            descricao=f"Cotação não aprovada — {msg_estouro}",
            responsavel=request.user,
            status_anterior=sol.status,
            status_novo=sol.status,
        )


def _montar_comparativo(itens):
    """Agrega cotações por fornecedor para o comparativo (GET)."""
    agg = {}
    for item in itens:
        for cot in item.cotacoes.all():
            f = cot.fornecedor
            entry = agg.setdefault(f.id, {
                "fornecedor": f,
                "total": Decimal("0.00"),
                "qtd_itens": 0,
                "prazos": [],
                "pagamentos": set(),
            })
            entry["total"] += cot.valor_total
            entry["qtd_itens"] += 1
            if cot.prazo_entrega_dias is not None:
                entry["prazos"].append(cot.prazo_entrega_dias)
            if cot.condicoes_pagamento:
                entry["pagamentos"].add(cot.condicoes_pagamento.strip())

    comparativo = []
    for entry in agg.values():
        prazos = entry.pop("prazos")
        pagamentos = entry.pop("pagamentos")
        entry["prazo"] = max(prazos) if prazos else None
        entry["pagamentos_lista"] = " | ".join(sorted(pagamentos)) if pagamentos else ""
        if len(pagamentos) == 1:
            entry["pagamento"] = next(iter(pagamentos))
        elif len(pagamentos) > 1:
            entry["pagamento"] = "Variadas"
        else:
            entry["pagamento"] = None
        comparativo.append(entry)

    comparativo.sort(key=lambda d: d["total"])
    return comparativo


def _montar_painel_verba(sol, labels):
    """Monta o painel de verba e o dict de saldos para o JS (GET)."""
    verba, _ = _obter_verba_do_mes(sol)

    painel_verba = []
    saldos_json = {}
    for classif, (campo_verba, campo_saldo) in CAMPOS_VERBA.items():
        v_verba = (getattr(verba, campo_verba, None) or Decimal("0.00")) if verba else Decimal("0.00")
        v_saldo = (getattr(verba, campo_saldo, None) or Decimal("0.00")) if verba else Decimal("0.00")
        painel_verba.append({
            "classif": classif,
            "label": labels.get(classif, classif),
            "verba": v_verba,
            "saldo": v_saldo,
            "estimado": Decimal("0.00"),
        })
        saldos_json[classif] = float(v_saldo)

    return painel_verba, saldos_json


# ─────────────────────────────────────────────────────────────
# 4. APROVAR COTAÇÃO (escolha por item) + CHECAGEM DE VERBA
# ─────────────────────────────────────────────────────────────
@login_required
@permission_required("suprimentos.pode_aprovar_cotacao", raise_exception=True)
def cotacao_aprovar(request, pk):
    """
    Gerente escolhe a cotação vencedora de cada item.

    Reforço de servidor:
        - Só processa se a solicitação estiver EM_APROVACAO (idempotência).
        - select_for_update() evita aprovação concorrente (duplo clique / abas).
        - Toda gravação é atômica; verba insuficiente devolve para REVISÃO.

    Regra de verba (por classificação EPI/CONSUMO/FERRAMENTA):
        - Verba suficiente   → APROVA a solicitação.
        - Verba insuficiente → devolve o Pedido para REVISÃO.
    """
    sol = _sol(request, pk, SolicitacaoCompra.objects.select_related("contrato"))
  

    S = SolicitacaoCompra.StatusChoices

    # ═════════════════════════════════════════════════════════
    # 🔒 GUARDA DE STATUS (server-side, antes de qualquer coisa)
    # ═════════════════════════════════════════════════════════
    if sol.status != S.EM_APROVACAO:
        messages.warning(
            request,
            f"Esta solicitação não está disponível para aprovação "
            f"(status atual: {sol.get_status_display()}).",
        )
        return redirect(sol.get_absolute_url())

    itens = (
        sol.itens
        .select_related("material")
        .prefetch_related("cotacoes__fornecedor")
    )
    labels = dict(CategoriaMaterial.choices)

    # ═════════════════════════════════════════════════════════
    # POST — coleta escolhas → valida verba → grava (atômico)
    # ═════════════════════════════════════════════════════════
    if request.method == "POST":
        escolhas, total_por_classif, erro_post = _coletar_escolhas(request, itens)
        if erro_post:
            messages.error(request, erro_post)
            return redirect(request.path)

        # Exige ao menos uma cotação escolhida
        if not any(cot for _, cot in escolhas):
            messages.warning(request, "Escolha ao menos uma cotação para aprovar.")
            return redirect(request.path)

        # ── Verba do mês (defensivo) ─────────────────────────
        verba, erro = _obter_verba_do_mes(sol)
        if erro:
            messages.error(request, erro)
            return redirect(request.path)
        if verba is None:
            messages.error(
                request,
                "Verba do contrato não cadastrada para o período da solicitação.",
            )
            return redirect(request.path)

        # ── Checagem de saldo por classificação ──────────────
        estouros = _checar_estouros(total_por_classif, verba, labels)

        # ── VERBA INSUFICIENTE → devolve para REVISÃO ────────
        if estouros:
            msg_estouro = "Verba insuficiente — " + " | ".join(estouros)
            _devolver_para_revisao(request, sol, msg_estouro, S)
            messages.error(
                request,
                f"❌ {msg_estouro}. Pedido devolvido para revisão do solicitante.",
            )
            return redirect(sol.get_absolute_url())

        # ── VERBA OK → grava tudo de forma atômica e APROVA ──
        try:
            with transaction.atomic():
                # 🔒 Lock + revalidação do status sob trava (anti-concorrência)
                sol_locked = (
                    SolicitacaoCompra.objects
                    .select_for_update()
                    .get(pk=sol.pk)
                )
                if sol_locked.status != S.EM_APROVACAO:
                    messages.warning(
                        request,
                        "Esta solicitação já foi processada por outro usuário.",
                    )
                    return redirect(sol_locked.get_absolute_url())

                for item, cot in escolhas:
                    if cot:
                        item.cotacao_escolhida = cot
                        item.status = ItemSolicitacao.StatusItem.APROVADO
                    else:
                        item.cotacao_escolhida = None
                        item.status = ItemSolicitacao.StatusItem.REPROVADO  # "não comprar"
                    item.save(update_fields=[
                        "cotacao_escolhida", "status", "atualizado_em",
                    ])

                sol_locked.status = S.APROVADO
                sol_locked.aprovador_cotacao = request.user
                sol_locked.data_validacao_cotacao = timezone.now().date()
                sol_locked.save(update_fields=[
                    "status", "aprovador_cotacao",
                    "data_validacao_cotacao", "atualizado_em",
                ])

                _registrar_historico(
                    HistoricoSolicitacao.registrar,
                    solicitacao=sol_locked,
                    descricao="Cotações aprovadas dentro da verba.",
                    responsavel=request.user,
                    status_anterior=S.EM_APROVACAO,
                    status_novo=S.APROVADO,
                )
        except SolicitacaoCompra.DoesNotExist:
            messages.error(request, "Solicitação não encontrada.")
            return redirect("suprimentos:cotacao_aprovar", pk=sol.pk)

        messages.success(
            request,
            "✅ Cotações aprovadas dentro da verba. Monte os Pedidos de Compra.",
        )
        return redirect("suprimentos:montar_pedido_compra", pk=sol.pk)

    # ═════════════════════════════════════════════════════════
    # GET — comparativo por fornecedor + painel de verba + saldos
    # ═════════════════════════════════════════════════════════
    comparativo = _montar_comparativo(itens)
    painel_verba, saldos_json = _montar_painel_verba(sol, labels)

    return render(request, "suprimentos/cotacao_aprovar.html", {
        "solicitacao": sol,
        "itens": itens,
        "comparativo": comparativo,
        "painel_verba": painel_verba,
        "saldos_json": saldos_json,
    })

# 5. MONTAR PEDIDO DE COMPRA (NxN — agrupa por fornecedor)
@login_required
@permission_required("suprimentos.pode_montar_pc", raise_exception=True)
def montar_pedido_compra(request, pk):
    S = SolicitacaoCompra.StatusChoices
    sol = _sol(request, pk)

    if request.method == "POST":
        with transaction.atomic():                         # ✅ atomic só no POST
            sol = SolicitacaoCompra.objects.select_for_update().get(pk=sol.pk)
            if sol.status == S.PEDIDO_GERADO:
                messages.info(request, "Os PCs já foram gerados.")
                return redirect(sol.get_absolute_url())
            if sol.status not in (S.APROVADO, S.ENVIAR_PEDIDO):
                messages.error(request, "Solicitação não está aprovada.")
                return redirect(sol.get_absolute_url())

            sel = set(request.POST.getlist("fornecedores"))
            grupos = [g for g in _agrupar_por_fornecedor(_itens_aprovados(sol))
                      if not sel or str(g["fornecedor"].pk) in sel]
            if not grupos:
                messages.error(request, "Selecione ao menos um fornecedor.")
                return redirect(request.path)

            obs, anterior, pcs = request.POST.get("observacoes", "").strip(), sol.status, []
            for g in grupos:
                pc = PedidoCompra.objects.create(
                    solicitacao=sol, fornecedor=g["fornecedor"], filial=sol.filial,
                    status=PedidoCompra.StatusPC.EMITIDO, data_emissao=timezone.now().date(),
                    criado_por=request.user, observacoes=obs)
                ItemPedidoCompra.objects.bulk_create([
                    ItemPedidoCompra(
                        pedido_compra=pc, cotacao=i.cotacao_escolhida,
                        item_solicitacao=i, material=i.material,
                        quantidade=i.quantidade,
                        valor_unitario=i.cotacao_escolhida.valor_unitario,
                        valor_total=i.quantidade * i.cotacao_escolhida.valor_unitario,  # ✅
                    )
                    for i in g["itens"]])

                pc.recalcular_total()
                pcs.append(pc)

            sol.status, sol.data_criacao_pedido = S.PEDIDO_GERADO, timezone.now().date()
            sol.save(update_fields=["status", "data_criacao_pedido", "atualizado_em"])
            _registrar_historico(
                HistoricoSolicitacao.registrar, solicitacao=sol,
                descricao=f"{len(pcs)} PC(s) emitido(s): " + ", ".join(p.numero for p in pcs),
                responsavel=request.user, status_anterior=anterior, status_novo=S.PEDIDO_GERADO)

        messages.success(request, f"{len(pcs)} Pedido(s) de Compra emitido(s).")
        return redirect(pcs[0].get_absolute_url() if len(pcs) == 1 else sol.get_absolute_url())

    itens = list(_itens_aprovados(sol))
    if not itens:
        messages.error(request, "Nenhum item aprovado com cotação escolhida.")
        return redirect(sol.get_absolute_url())
    return render(request, "suprimentos/montar_pc.html", {
        "solicitacao": sol, "grupos_fornecedor": _agrupar_por_fornecedor(itens),
        "itens": itens, "verba_disponivel": sol.valor_estimado,
    })


# 6. PEDIDO DE COMPRA
class PedidoCompraDetailView(SuprimentosMixin, DetailView):
    model = PedidoCompra
    template_name = "suprimentos/pedido_compra_detail.html"
    context_object_name = "pc"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["itens"] = self.object.itens.select_related("material")
        ctx["anexos_entrega"] = self.object.anexos_entrega.all()
        return ctx


def _render_entrega(request, pc, itens, form):
    context = {
        'pc': pc,
        'itens': itens,
        'form': form,
    }
    return render(request, 'suprimentos/pc_entrega.html', context)

@require_POST
@login_required
@permission_required("suprimentos.pode_receber_pedido_compra", raise_exception=True)
@transaction.atomic
def pc_finalizar(request, pk):
    pc = _pc(request, pk, PedidoCompra.objects.select_for_update())
    if pc.status in PC_FINALIZADOS:                         # ✅ bloqueia cancelado/recebido
        messages.warning(request, f"PC já está {pc.get_status_display()}.")
        return redirect(pc.get_absolute_url())
    pc.status, pc.recebido_por = PedidoCompra.StatusPC.RECEBIDO, request.user
    pc.data_entrega_efetiva = pc.data_entrega_efetiva or timezone.now().date()
    pc.save()
    itens = [i for i in pc.itens.all() if (i.quantidade_recebida or 0) < i.quantidade]
    for i in itens:
        i.quantidade_recebida = i.quantidade
    ItemPedidoCompra.objects.bulk_update(itens, ["quantidade_recebida"])
    pc.solicitacao.sincronizar_status_entrega(responsavel=request.user)
    messages.success(request, "PC recebido." + (
        " Solicitação CONCLUÍDA!" if pc.solicitacao.status == SolicitacaoCompra.StatusChoices.FINALIZADO else ""))
    return redirect(pc.get_absolute_url())


@require_POST
@login_required
@permission_required("suprimentos.pode_emitir_pedido_compra", raise_exception=True)
def pc_enviar_fornecedor(request, pk):
    S = SolicitacaoCompra.StatusChoices
    with transaction.atomic():
        pc = _pc(request, pk, PedidoCompra.objects.select_for_update())
        if pc.status != PedidoCompra.StatusPC.EMITIDO:      # ✅ trava
            messages.error(request, "Apenas PCs emitidos podem ser enviados.")
            return redirect(pc.get_absolute_url())
        pc.status, pc.data_envio = PedidoCompra.StatusPC.ENVIADO_FORNECEDOR, timezone.now().date()
        pc.save(update_fields=["status", "data_envio", "atualizado_em"])
        sol = pc.solicitacao
        if sol.status == S.PEDIDO_GERADO:
            sol.status = S.EM_ENTREGA
            sol.save(update_fields=["status", "atualizado_em"])
            _registrar_historico(HistoricoSolicitacao.registrar, solicitacao=sol,
                                 descricao=f"PC {pc.numero} enviado — em entrega.",
                                 responsavel=request.user,
                                 status_anterior=S.PEDIDO_GERADO, status_novo=S.EM_ENTREGA)
    messages.success(request, "Pedido enviado ao fornecedor.")
    return redirect(pc.get_absolute_url())


@login_required
@permission_required("suprimentos.pode_receber_pedido_compra", raise_exception=True)
@transaction.atomic
def pc_acompanhar_entrega(request, pk):
    """
    Registra recebimento de um Pedido de Compra.

    Reforço de servidor:
        - Bloqueia GET/POST se o PC estiver ENTREGUE / RECEBIDO / CANCELADO.
        - select_for_update() evita recebimento concorrente.
    """
    pc = _pc(request, pk, PedidoCompra.objects.prefetch_related("itens__material"))

    S = PedidoCompra.StatusPC

    # Status que impedem novo recebimento
    PC_FINALIZADOS = (S.ENTREGUE, S.RECEBIDO, S.CANCELADO)

    # ═════════════════════════════════════════════════════════
    # 🔒 GUARDA DE STATUS
    # ═════════════════════════════════════════════════════════
    if pc.status in PC_FINALIZADOS:
        messages.warning(
            request,
            f"Este pedido não está disponível para entrega "
            f"(status atual: {pc.get_status_display()}).",
        )
        return redirect("suprimentos:pc_detalhe", pk=pc.pk)

    itens = list(pc.itens.select_related("material"))

    if request.method == "POST":
        print("POST:", dict(request.POST))
        form = EntregaPedidoCompraForm(request.POST, request.FILES, instance=pc)

        if form.is_valid():
            # Lock + revalidação sob trava
            pc_locked = (
                PedidoCompra.objects
                .select_for_update()
                .get(pk=pc.pk)
            )
            if pc_locked.status in PC_FINALIZADOS:
                messages.warning(
                    request,
                    "Este pedido já foi finalizado por outro usuário.",
                )
                return redirect("suprimentos:pc_detalhe", pk=pc.pk)

            pc = form.save()

            # 1) Processa recebimento item a item
            houve_recebimento = False
            for item in itens:
                raw = request.POST.get(f"recebido_{item.pk}", "").strip()
                if not raw:
                    continue
                try:
                    qtd = Decimal(raw.replace(",", "."))
                except (InvalidOperation, AttributeError):
                    messages.warning(
                        request,
                        f"Valor inválido para o item {item.material.descricao}.",
                    )
                    continue

                if qtd <= 0:
                    continue
                if qtd > item.saldo:
                    messages.error(
                        request,
                        f"Quantidade recebida ({qtd}) maior que o saldo "
                        f"({item.saldo}) para {item.material.descricao}.",
                    )
                    transaction.set_rollback(True)
                    return redirect(
                        "suprimentos:pc_acompanhar_entrega", pk=pc.pk
                    )  # ✅ redireciona, sai do atomic

                item.quantidade_recebida = (item.quantidade_recebida or Decimal("0")) + qtd
                item.save(update_fields=["quantidade_recebida"])
                houve_recebimento = True

            # 2) Salva anexos
            for arquivo in form.cleaned_data.get("anexos", []):
                EntregaAnexo.objects.create(
                    pedido_compra=pc,
                    arquivo=arquivo,
                    nota_fiscal=pc.numero_nota_fiscal or "",
                    enviado_por=request.user,
                )

            # 3) Registra quem recebeu + atualiza status
            if houve_recebimento and not pc.recebido_por:
                pc.recebido_por = request.user
                pc.save(update_fields=["recebido_por", "atualizado_em"])

            pc.atualizar_status_entrega()
            pc.solicitacao.sincronizar_status_entrega(responsavel=request.user)

            if houve_recebimento:
                messages.success(request, "Recebimento registrado com sucesso!")
            else:
                messages.info(request, "Dados de entrega atualizados.")
            return redirect("suprimentos:pc_detalhe", pk=pc.pk)
    else:
        form = EntregaPedidoCompraForm(instance=pc)

    return _render_entrega(request, pc, itens, form)


@login_required
@permission_required("suprimentos.pode_visualizar_pedido_compra", raise_exception=True)
def pc_detalhe(request, pk):
    """Detalhe do Pedido de Compra com todas as entregas/anexos e progresso."""
    pc = _pc(request, pk, PedidoCompra.objects.select_related("fornecedor", "filial"))
    itens = list(pc.itens.select_related("material"))

    # Anexos de entrega (ordenados do mais recente p/ o mais antigo)
    anexos = (
        pc.anexos_entrega
        .select_related("enviado_por")
        .order_by("enviado_em")  # ajuste se o campo de data tiver outro nome
    )

    # Totais agregados
    total_pedido = sum((i.quantidade or Decimal("0") for i in itens), Decimal("0"))
    total_recebido = sum((i.quantidade_recebida or Decimal("0") for i in itens), Decimal("0"))
    total_saldo = total_pedido - total_recebido

    progresso_pct = Decimal("0")
    if total_pedido > 0:
        progresso_pct = (total_recebido / total_pedido * 100).quantize(Decimal("0.1"))

    valor_total = sum(
        ((i.quantidade or Decimal("0")) * (i.valor_unitario or Decimal("0")) for i in itens),
        Decimal("0"),
    )

    # Agrupa anexos por nota fiscal (cada "recebimento" = uma NF)
    entregas = {}
    for anexo in anexos:
        chave = anexo.nota_fiscal or "Sem NF"
        entregas.setdefault(chave, []).append(anexo)

    context = {
        "pc": pc,
        "itens": itens,
        "anexos": anexos,
        "entregas": entregas,
        "total_pedido": total_pedido,
        "total_recebido": total_recebido,
        "total_saldo": total_saldo,
        "progresso_pct": progresso_pct,
        "valor_total": valor_total,
    }
    return render(request, "suprimentos/pc_detalhe.html", context)


class PedidoCompraListView(SuprimentosMixin, ListView):
    model = PedidoCompra
    template_name = "suprimentos/pc_list.html"
    context_object_name = "pedidos_compra"
    paginate_by = 20

    def _base(self):
        return escopo_filial(PedidoCompra.objects.all(), self.request)

    def get_queryset(self):
        g = self.request.GET
        qs = (super().get_queryset().select_related("fornecedor", "filial", "solicitacao")
              .prefetch_related("itens").order_by("-criado_em"))
        if s := g.get("status"):
            qs = qs.filter(status=s)
        if q := g.get("q"):
            qs = qs.filter(Q(numero__icontains=q) | Q(numero_pedido__icontains=q)
                           | Q(fornecedor__nome_fantasia__icontains=q)
                           | Q(numero_nota_fiscal__icontains=q))
        if g.get("atrasados") == "1":
            qs = qs.filter(data_entrega_prevista__lt=timezone.now().date()).exclude(status__in=PC_FINALIZADOS)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        S, base, g = PedidoCompra.StatusPC, self._base(), self.request.GET
        ctx.update(
            status_choices=S.choices, status_atual=g.get("status", ""),
            busca_atual=g.get("q", ""), atrasados_atual=g.get("atrasados", ""),
            total_pcs=base.count(),
            pcs_abertos=base.filter(status__in=[S.EMITIDO, S.ENVIADO_FORNECEDOR, S.ENTREGA_PARCIAL]).count(),
            pcs_recebidos=base.filter(status__in=[S.ENTREGUE, S.RECEBIDO]).count(),
            pcs_atrasados=base.filter(data_entrega_prevista__lt=timezone.now().date())
                .exclude(status__in=PC_FINALIZADOS).count(),
        )
        return ctx

# CADASTROS AUXILIARES (Parceiro / Material / Contrato)
# PARCEIRO — CRUD
# ═════════════════════════════════════════════════════════════
class ParceiroListView(SuprimentosMixin, ListView):
    model = Parceiro
    template_name = "suprimentos/parceiro_list.html"
    context_object_name = "parceiros"
    paginate_by = 25

    def get_queryset(self):
        qs = super().get_queryset().select_related("endereco", "filial")
        if q := self.request.GET.get("q"):
            qs = qs.filter(Q(nome_fantasia__icontains=q) | Q(razao_social__icontains=q) | Q(cnpj__icontains=q))
        tipo = self.request.GET.get("tipo")
        if tipo in ("fornecedor", "fabricante"):
            qs = qs.filter(**{f"eh_{tipo}": True})
        return qs


class ParceiroDetailView(SuprimentosMixin, DetailView):
    model = Parceiro
    template_name = "suprimentos/parceiro_detail.html"
    context_object_name = "parceiro"

class _ParceiroFormMixin(SuprimentosMixin):
    model = Parceiro
    form_class = ParceiroForm
    template_name = "suprimentos/parceiro_form.html"

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "filial_ativa": self.get_filial_ativa()}

class ParceiroCreateView(RequireActiveFilialMixin, FilialCreateMixin, _ParceiroFormMixin, CreateView):
    permission_required = "suprimentos.add_parceiro"
    success_url = reverse_lazy("suprimentos:parceiro_list")
    extra_context = {"titulo_pagina": "Novo Parceiro"}
    model = Parceiro
    form_class = ParceiroForm
    template_name = "suprimentos/parceiro_form.html"


    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["filial_ativa"] = self.get_filial_ativa()  # do FilialCreateMixin/ViewFilialScopedMixin
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = "Novo Parceiro"
        return ctx

class ParceiroUpdateView(SuccessMessageMixin, _ParceiroFormMixin, UpdateView):
    permission_required = "suprimentos.change_parceiro"
    success_message = "Parceiro atualizado com sucesso!"
    model = Parceiro
    form_class = ParceiroForm
    template_name = "suprimentos/parceiro_form.html"
  

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["filial_ativa"] = self.get_filial_ativa()  # do FilialCreateMixin/ViewFilialScopedMixin
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = f"Editar Parceiro: {self.object.nome_fantasia}"
        return ctx

    def get_success_url(self):
        return reverse_lazy("suprimentos:parceiro_detail", kwargs={"pk": self.object.pk})



# ═════════════════════════════════════════════════════════════
# PARCEIRO — IMPORTAÇÃO EM MASSA (.xlsx)
# ═════════════════════════════════════════════════════════════
class ParceiroUploadMassaView(LoginRequiredMixin, AppPermissionMixin,
                              RequireActiveFilialMixin, View):
    template_name = "suprimentos/parceiro_upload_massa.html"
    permission_required = "suprimentos.add_parceiro"

    COLUNAS = [
        "razao_social", "nome_fantasia", "cnpj", "inscricao_estadual",
        "contato", "telefone", "celular", "email", "site",
        "observacoes", "eh_fabricante", "eh_fornecedor", "ativo",
    ]
    BOOLEANOS = {"eh_fabricante", "eh_fornecedor", "ativo"}

    def _mapear_linha(self, linha):
        dados = {}
        for idx, campo in enumerate(self.COLUNAS):
            valor = linha[idx] if idx < len(linha) else None

            if campo == "cnpj" and isinstance(valor, (int, float)):
                digitos = str(int(valor)).zfill(14)
                valor = f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:14]}"
            elif isinstance(valor, str):
                valor = valor.strip()
                if valor == "":
                    valor = None

            if campo in self.BOOLEANOS:
                if valor is None:
                    valor = True
                elif isinstance(valor, str):
                    valor = valor.strip().lower() in ("sim", "s", "true", "1", "yes")
                else:
                    valor = bool(valor)

            dados[campo] = valor

        return dados


    def get(self, request):
        filial = request.filial_ativa
        if filial is None:
            messages.error(
                request,
                "Selecione uma filial específica no menu superior para gerar o modelo "
                "(esta operação não está disponível em 'Todas as Filiais')."
            )
            return redirect("usuario:profile")
        return render(request, self.template_name)

    def post(self, request):
        arquivo = request.FILES.get("planilha")
        filial = request.filial_ativa
        if filial is None:
            messages.error(
                request,
                "Selecione uma filial específica no menu superior para gerar o modelo "
                "(esta operação não está disponível em 'Todas as Filiais')."
            )
            return redirect("usuario:profile")

        if not arquivo:
            messages.error(request, "Selecione um arquivo .xlsx para importar.")
            return redirect("suprimentos:parceiro_upload_massa")

        MAX_UPLOAD_SIZE = 5 * 1024 * 1024  # 5MB
        if arquivo.size > MAX_UPLOAD_SIZE:
            messages.error(request, "Arquivo muito grande (máx. 5MB).")
            return redirect("suprimentos:parceiro_upload_massa")

        if not arquivo.name.lower().endswith(".xlsx"):
            messages.error(request, "Formato inválido. Envie um arquivo Excel (.xlsx).")
            return redirect("suprimentos:parceiro_upload_massa")

        try:
            wb = openpyxl.load_workbook(arquivo, data_only=True)
            ws = wb.active
        except Exception:
            messages.error(request, "Não foi possível ler a planilha. Verifique o arquivo.")
            return redirect("suprimentos:parceiro_upload_massa")

        criados, atualizados, erros = 0, 0, []
        linhas = list(ws.iter_rows(min_row=2, values_only=True))

        try:
            with transaction.atomic():
                for idx, linha in enumerate(linhas, start=2):
                    if linha is None or all(c is None or str(c).strip() == "" for c in linha):
                        continue

                    dados = self._mapear_linha(linha)

                    if not dados.get("nome_fantasia"):
                        erros.append(f"Linha {idx}: 'nome_fantasia' é obrigatório.")
                        continue

                    cnpj_bruto = dados.get("cnpj") or None
                    cnpj = None
                    if cnpj_bruto:
                        try:
                            cnpj = validar_cnpj(cnpj_bruto)
                        except ValidationError as e:
                            erros.append(f"Linha {idx}: CNPJ inválido — {e.messages[0]}")
                            continue

                    defaults = {k: v for k, v in dados.items() if k != "cnpj"}

                    try:
                        if cnpj:
                            # ── CNPJ é ÚNICO GLOBALMENTE (Opção A) ──
                            # Lookup SEM filial: se já existir em qualquer filial, atualiza.
                            # A filial original do parceiro é preservada (não sobrescrita
                            # silenciosamente por uma importação feita de outra filial).
                            obj = Parceiro.objects.filter(cnpj=cnpj).first()
                            if obj:
                                for campo, valor in defaults.items():
                                    setattr(obj, campo, valor)
                                obj.save()
                                created = False
                            else:
                                defaults["filial"] = filial  # nova filial só na criação
                                Parceiro.objects.create(cnpj=cnpj, **defaults)
                                created = True
                        else:
                            # Sem CNPJ: sempre cria novo (não há chave para localizar duplicata)
                            defaults["filial"] = filial
                            Parceiro.objects.create(cnpj=None, **defaults)
                            created = True

                        criados += 1 if created else 0
                        atualizados += 0 if created else 1
                    except Exception:
                        logger.exception(f"Erro ao importar linha {idx} da planilha de parceiros")
                        erros.append(f"Linha {idx}: dados inválidos ou duplicados.")
        except Exception:
            logger.exception("Importação de parceiros cancelada por erro geral")
            messages.error(request, "Importação cancelada devido a um erro inesperado. Tente novamente.")
            return redirect("suprimentos:parceiro_upload_massa")

        if criados:
            messages.success(request, f"{criados} parceiro(s) criado(s).")
        if atualizados:
            messages.info(request, f"{atualizados} parceiro(s) atualizado(s).")
        if erros:
            preview = " | ".join(erros[:10])
            messages.warning(
                request,
                f"{len(erros)} linha(s) com problema: {preview}"
                + (" ..." if len(erros) > 10 else "")
            )
        if not criados and not atualizados and not erros:
            messages.info(request, "Nenhum dado importável encontrado na planilha.")

        return redirect("suprimentos:parceiro_list")

    
class ParceiroModeloDownloadView(LoginRequiredMixin, AppPermissionMixin,
                                 RequireActiveFilialMixin, View):
    """
    Gera um modelo .xlsx formatado para importação em massa de Parceiros:
      - Cabeçalhos estilizados com comentários (dicas)
      - Dropdowns (Sim/Não) para os campos booleanos
      - Linha de exemplo
      - Aba de instruções detalhadas
    """
    permission_required = "suprimentos.add_parceiro"

    COLUNAS = [
        ("razao_social",       "Razão social completa do parceiro."),
        ("nome_fantasia",      "OBRIGATÓRIO. Nome fantasia / nome usual."),
        ("cnpj",               "CNPJ. Se já existir na filial, atualiza o registro."),
        ("inscricao_estadual", "Inscrição estadual (deixe em branco se isento)."),
        ("contato",            "Nome da pessoa de contato."),
        ("telefone",           "Telefone fixo. Ex: (11) 3000-0000"),
        ("celular",            "Celular. Ex: (11) 99999-0000"),
        ("email",              "E-mail de contato válido."),
        ("site",               "Site institucional (opcional)."),
        ("observacoes",        "Observações livres (opcional)."),
        ("eh_fabricante",      "Selecione Sim ou Não no menu suspenso."),
        ("eh_fornecedor",      "Selecione Sim ou Não no menu suspenso."),
        ("ativo",              "Selecione Sim ou Não no menu suspenso."),
    ]

    EXEMPLO = [
        "ACME Comércio de Materiais LTDA", "ACME Materiais", "12.345.678/0001-90",
        "123.456.789.000", "João da Silva", "(11) 3000-0000", "(11) 99999-0000",
        "contato@acme.com.br", "https://www.acme.com.br", "Fornecedor homologado",
        "Sim", "Sim", "Sim",
    ]

    BOOLEANOS = {"eh_fabricante", "eh_fornecedor", "ativo"}

    def get(self, request):
        filial = request.filial_ativa
        if filial is None:
            messages.error(
                request,
                "Selecione uma filial específica no menu superior para gerar o modelo "
                "(esta operação não está disponível em 'Todas as Filiais')."
            )
            return redirect("usuario:profile")
        wb = Workbook()

        # ── Estilos ──────────────────────────────────────────
        header_font = Font(bold=True, color="FFFFFF", size=11)
        header_fill = PatternFill("solid", fgColor="0D6EFD")
        obrig_fill = PatternFill("solid", fgColor="DC3545")  # vermelho p/ obrigatório
        center = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin = Side(style="thin", color="CCCCCC")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)

        # ═════════════════════════════════════════════════════
        # ABA 1 — Parceiros
        # ═════════════════════════════════════════════════════
        ws = wb.active
        ws.title = "Parceiros"

        for col_idx, (nome, dica) in enumerate(self.COLUNAS, start=1):
            cell = ws.cell(row=1, column=col_idx, value=nome)
            cell.font = header_font
            cell.fill = obrig_fill if nome == "nome_fantasia" else header_fill
            cell.alignment = center
            cell.border = border
            cell.comment = Comment(dica, "Sistema")
            largura = max(len(nome), len(str(self.EXEMPLO[col_idx - 1]))) + 4
            ws.column_dimensions[get_column_letter(col_idx)].width = min(largura, 42)

        # Linha de exemplo (cinza claro/itálico)
        exemplo_font = Font(italic=True, color="888888")
        for col_idx, valor in enumerate(self.EXEMPLO, start=1):
            cell = ws.cell(row=2, column=col_idx, value=valor)
            cell.font = exemplo_font
            cell.border = border

        ws.row_dimensions[1].height = 32
        ws.freeze_panes = "A3"  # congela cabeçalho + linha de exemplo

        # ── Dropdowns Sim/Não para campos booleanos ──────────
        dv = DataValidation(type="list", formula1='"Sim,Não"', allow_blank=True)
        dv.error = "Selecione Sim ou Não."
        dv.errorTitle = "Valor inválido"
        dv.prompt = "Escolha Sim ou Não"
        dv.promptTitle = "Campo Sim/Não"
        ws.add_data_validation(dv)

        for col_idx, (nome, _) in enumerate(self.COLUNAS, start=1):
            if nome in self.BOOLEANOS:
                letra = get_column_letter(col_idx)
                dv.add(f"{letra}3:{letra}1000")  # da linha 3 em diante

        # ═════════════════════════════════════════════════════
        # ABA 2 — Instruções
        # ═════════════════════════════════════════════════════
        ws_info = wb.create_sheet("Instruções")
        ws_info.column_dimensions["A"].width = 24
        ws_info.column_dimensions["B"].width = 70

        titulo = ws_info.cell(row=1, column=1, value="COMO PREENCHER")
        titulo.font = Font(bold=True, size=14, color="0D6EFD")
        ws_info.merge_cells("A1:B1")

        ws_info.cell(row=3, column=1, value="Campo").font = header_font
        ws_info.cell(row=3, column=1).fill = header_fill
        ws_info.cell(row=3, column=2, value="Descrição").font = header_font
        ws_info.cell(row=3, column=2).fill = header_fill

        for i, (nome, dica) in enumerate(self.COLUNAS, start=4):
            ws_info.cell(row=i, column=1, value=nome).font = Font(bold=True)
            ws_info.cell(row=i, column=2, value=dica)

        notas_inicio = len(self.COLUNAS) + 6
        notas = [
            "OBSERVAÇÕES GERAIS:",
            "• A linha 2 é um EXEMPLO — apague-a antes de importar seus dados reais.",
            "• Não altere os nomes dos cabeçalhos (linha 1).",
            f"• Os parceiros serão importados na filial ativa: {filial.nome if filial else '—'}.",
            "• Se o CNPJ já existir nesta filial, o cadastro será atualizado.",
            "• Erros em uma linha não impedem o processamento das demais.",
        ]
        for j, texto in enumerate(notas, start=notas_inicio):
            cell = ws_info.cell(row=j, column=1, value=texto)
            ws_info.merge_cells(start_row=j, start_column=1, end_row=j, end_column=2)
            if j == notas_inicio:
                cell.font = Font(bold=True, color="DC3545")

        # ═════════════════════════════════════════════════════
        # ABA 3 — Referência (dados cadastrados na filial)
        # ═════════════════════════════════════════════════════
        ws_ref = wb.create_sheet("Referência")
        ws_ref.column_dimensions["A"].width = 50
        ws_ref.cell(row=1, column=1, value="Parceiros já cadastrados nesta filial").font = header_font
        ws_ref.cell(row=1, column=1).fill = header_fill

        if filial:
            existentes = (
                Parceiro.objects.filter(filial=filial)
                .order_by("nome_fantasia")
                .values_list("nome_fantasia", "cnpj")
            )
            ws_ref.cell(row=2, column=1, value="Nome Fantasia").font = Font(bold=True)
            ws_ref.cell(row=2, column=2, value="CNPJ").font = Font(bold=True)
            ws_ref.column_dimensions["B"].width = 24
            for r, (nome_f, cnpj) in enumerate(existentes, start=3):
                ws_ref.cell(row=r, column=1, value=nome_f)
                ws_ref.cell(row=r, column=2, value=cnpj or "—")

        # ── Resposta HTTP ────────────────────────────────────
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = (
            'attachment; filename="modelo_importacao_parceiros.xlsx"'
        )
        wb.save(response)
        return response

  
# Contrato
class ContratoListView(SuprimentosMixin, ListView):
    model = Contrato
    template_name = "suprimentos/contrato_list.html"
    context_object_name = "contratos"
    paginate_by = 25
    extra_context = {"titulo_pagina": "Lista de Contratos"}

    def get_queryset(self):
        qs = super().get_queryset().select_related("filial")
        if q := self.request.GET.get("q", "").strip():
            qs = qs.filter(Q(cm__icontains=q) | Q(cliente__icontains=q))
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = "Lista de Contratos"
        return ctx


class ContratoDetailView(SuprimentosMixin, DetailView):
    model = Contrato
    template_name = "suprimentos/contrato_detail.html"
    context_object_name = "contrato"

    def get_queryset(self):
        return super().get_queryset().select_related("filial").prefetch_related("verbas")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(titulo_pagina=f"Contrato {self.object.cm}", verba_mes=self.object.verba_do_mes())
        return ctx


class ContratoCreateView(SuccessMessageMixin, RequireActiveFilialMixin, FilialCreateMixin,
                         SuprimentosMixin, CreateView):
    model = Contrato
    form_class = ContratoForm
    template_name = "suprimentos/contrato_form.html"
    permission_required = "suprimentos.add_contrato"
    success_message = "Contrato %(cm)s criado com sucesso!"
    extra_context = {"titulo_pagina": "Novo Contrato"}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = "Novo Contrato"
        return ctx


class ContratoUpdateView(SuccessMessageMixin, SuprimentosMixin, UpdateView):
    model = Contrato
    form_class = ContratoForm
    template_name = "suprimentos/contrato_form.html"
    permission_required = "suprimentos.change_contrato"
    success_message = "Contrato %(cm)s atualizado com sucesso!"
    extra_context = {"titulo_pagina": "Editar Contrato"}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = f"Editar Contrato {self.object.cm}"
        return ctx


class ContratoDeleteView(SuccessMessageMixin, SuprimentosMixin, DeleteView):
    model = Contrato
    template_name = "suprimentos/contrato_confirm_delete.html"
    permission_required = "suprimentos.delete_contrato"
    success_url = reverse_lazy("suprimentos:contrato_list")      # ✅ era contrato_lista
    success_message = "Contrato excluído com sucesso!"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = f"Excluir Contrato {self.object.cm}"
        return ctx


class PedidoCompraImprimirView(SuprimentosMixin, DetailView):   # ✅ sem form_valid
    model = PedidoCompra
    template_name = "suprimentos/pc_imprimir.html"
    context_object_name = "pc"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(itens=self.object.itens.select_related("material", "cotacao"),
                   valor_total=self.object.valor_total, emitido_em=timezone.now())
        return ctx

@login_required
@permission_required("suprimentos.pode_montar_pc", raise_exception=True)
def montar_pedido_compra_imprimir(request, pk):
    sol = _sol(request, pk)
    itens = list(_itens_aprovados(sol))
    if not itens:
        messages.error(request, "Nenhum item aprovado com cotação escolhida.")
        return redirect(sol.get_absolute_url())
    grupos = _agrupar_por_fornecedor(itens)
    return render(request, "suprimentos/montar_pc_imprimir.html", {
        "solicitacao": sol, "grupos_fornecedor": grupos,
        "total_geral": sum((g["total"] for g in grupos), Decimal("0.00")),
        "emitido_em": timezone.now(),
    })

# ═════════════════════ MATERIAL ═════════════════════
class _MaterialBase(SuprimentosMixin):
    model = Material
    filial_incluir_globais = True  

class MaterialListView(RequireActiveFilialMixin, _MaterialBase, ListView):
    template_name = "suprimentos/material_list.html"
    context_object_name = "materiais"
    paginate_by = 25
    app_label_required = "suprimentos"
    model = Material


    def get_queryset(self):
        g = self.request.GET
        qs = super().get_queryset().select_related("ncm", "grupo_tributario", "filial")
        if b := g.get("q", "").strip():
            qs = qs.filter(Q(descricao__icontains=b) | Q(codigo__icontains=b) | Q(marca__icontains=b))
        for campo in ("classificacao", "tipo"):
            if v := g.get(campo, "").strip():
                qs = qs.filter(**{campo: v})
        if (a := g.get("ativo", "")) in ("0", "1"):
            qs = qs.filter(ativo=a == "1")
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from django.db.models import Count, Q

        resumo = self.object_list.aggregate(
            total=Count("pk"),
            com_grupo=Count("pk", filter=Q(grupo_tributario__isnull=False)),
            sem_grupo=Count("pk", filter=Q(grupo_tributario__isnull=True)),
            com_ncm=Count("pk", filter=Q(ncm__isnull=False)),
        )

        context.update({
            "total_materiais": resumo["total"],
            "com_grupo_tributario": resumo["com_grupo"],
            "sem_grupo_tributario": resumo["sem_grupo"],
            "com_ncm": resumo["com_ncm"],
        })

        return context


class MaterialDetailView(RequireActiveFilialMixin, _MaterialBase, DetailView):
    template_name = "suprimentos/material_detail.html"
    context_object_name = "material"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["info_tributaria"] = self.object.info_tributaria_unitaria
        return ctx

class _MaterialFormMixin(_MaterialBase):
    form_class = MaterialForm
    template_name = "suprimentos/material_form.html"
    success_url = reverse_lazy("suprimentos:material_list")

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "filial": self.get_filial_ativa()}
class MaterialCreateView(RequireActiveFilialMixin, FilialCreateMixin, _MaterialFormMixin, CreateView):
    success_message = "Material cadastrado com sucesso!"

    def form_valid(self, form):
        with transaction.atomic():
            resp = super().form_valid(form)
            sincronizar_material(self.object, self.get_filial_ativa(), form)
        messages.success(self.request, self.success_message)
        return resp

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo"] = "Novo Material"
        ctx["material_unidades_json"] = json.dumps(           # ✅ JSON + escopo
            {str(pk): u for pk, u in _materiais_filial(self.request).values_list("pk", "unidade")})
        return ctx



class MaterialUpdateView(SuccessMessageMixin, RequireActiveFilialMixin, _MaterialFormMixin, UpdateView):
    success_message = "Material atualizado com sucesso!"
    extra_context = {"titulo": "Editar Material"}
    app_label_required = "suprimentos"
    model = Material
    form_class = MaterialForm
    template_name = "suprimentos/material_form.html"

    def form_valid(self, form):
        with transaction.atomic():
            resp = super().form_valid(form)
            sincronizar_material(self.object, self.get_filial_ativa(), form)
        return resp

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo"] = "Editar Material"
        return ctx


class MaterialDeleteView(SuccessMessageMixin, RequireActiveFilialMixin, _MaterialBase, DeleteView):
    template_name = "suprimentos/material_confirm_delete.html"
    success_url = reverse_lazy("suprimentos:material_list")
    success_message = "Material excluído com sucesso!"
    app_label_required = "suprimentos"
    model = Material

    
# ─────────────────────────────────────────────────────────────────────────────
# LANÇAMENTO EM MASSA — MATERIAL
# ─────────────────────────────────────────────────────────────────────────────
HEADER_FILL = PatternFill("solid", fgColor="2563EB")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
THIN = Side(style="thin", color="D1D5DB")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)

COLUNAS = [
    ("descricao",       "Descrição*",            45, "Descrição do material (obrigatório)"),
    ("classificacao",   "Classificação*",        20, "EPI / CONSUMO / FERRAMENTA"),
    ("tipo",            "Tipo*",                 25, "Tipo do material"),
    ("marca",           "Marca",                 20, "Marca (opcional)"),
    ("unidade",         "Unidade*",              15, "PÇ, UN, KG, etc."),
    ("valor_unitario",  "Valor Unitário (R$)",   18, "Ex.: 12.50"),
    ("ncm",             "NCM",                   18, "Código NCM (opcional)"),
    ("ativo",           "Ativo",                 12, "Sim / Não"),
]


class MaterialUploadMassaView(
    LoginRequiredMixin,
    AppPermissionMixin,
    RequireActiveFilialMixin,
    View,
):
    """Tela e processamento de importação em massa de materiais."""
    app_label_required = "suprimentos"
    template_name = "suprimentos/material_upload_massa.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name)

    def post(self, request, *args, **kwargs):
        arquivo = request.FILES.get("planilha")
        if not arquivo:
            messages.error(request, "Nenhum arquivo enviado.")
            return redirect("suprimentos:material_upload_massa")

        MAX_UPLOAD_SIZE = 5 * 1024 * 1024  # 5MB
        if arquivo.size > MAX_UPLOAD_SIZE:
            messages.error(request, "Arquivo muito grande (máx. 5MB).")
            return redirect("suprimentos:material_upload_massa")

        if not arquivo.name.lower().endswith(".xlsx"):
            messages.error(request, "Envie um arquivo no formato .xlsx.")
            return redirect("suprimentos:material_upload_massa")

        try:
            wb = openpyxl.load_workbook(arquivo, data_only=True)
            ws = wb["Materiais"] if "Materiais" in wb.sheetnames else wb.active
        except Exception as exc:
            messages.error(request, f"Erro ao abrir a planilha: {exc}")
            return redirect("suprimentos:material_upload_massa")


        # Filial ativa via mixin global (RequireActiveFilialMixin já garante != None)
        filial = get_filial_ativa(request.user, request)
        criados, atualizados, erros = 0, 0, []

        map_class = self._build_choice_map(CategoriaMaterial.choices)
        map_tipo = self._build_choice_map(TipoMaterial.choices)
        map_unidade = self._build_choice_map(UnidadeMedida.choices)

        for idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            row = list(row) + [None] * (len(COLUNAS) - len(row))

            (descricao, classificacao, tipo, marca, unidade,
             valor_unitario, ncm_codigo, ativo) = row[:8]

            try:
                descricao = (str(descricao).strip() if descricao else "")
                if not descricao:
                    raise ValueError("Descrição é obrigatória.")

                classificacao_val = map_class.get(
                    str(classificacao).strip().upper() if classificacao else ""
                )
                if not classificacao_val:
                    raise ValueError(f"Classificação inválida: '{classificacao}'.")

                tipo_val = map_tipo.get(
                    str(tipo).strip().upper() if tipo else ""
                )
                if not tipo_val:
                    raise ValueError(f"Tipo inválido: '{tipo}'.")

                unidade_val = map_unidade.get(
                    str(unidade).strip().upper() if unidade else ""
                ) or UnidadeMedida.PÇ

                valor = Decimal("0.00")
                if valor_unitario not in (None, ""):
                    try:
                        valor = Decimal(
                            str(valor_unitario).replace(".", "").replace(",", ".")
                            if "," in str(valor_unitario)
                            else str(valor_unitario)
                        )
                    except (InvalidOperation, ValueError):
                        raise ValueError(f"Valor unitário inválido: '{valor_unitario}'.")

                ncm_obj = None
                if ncm_codigo:
                    from tributacao.models import NCM
                    ncm_obj = NCM.objects.filter(
                        codigo=str(ncm_codigo).strip()
                    ).first()

                ativo_bool = True
                if ativo is not None:
                    ativo_bool = str(ativo).strip().lower() in (
                        "sim", "s", "1", "true", "verdadeiro"
                    )

                material, created = Material.objects.update_or_create(
                    descricao=descricao,
                    marca=(str(marca).strip() if marca else ""),
                    filial=filial,
                    defaults={
                        "classificacao": classificacao_val,
                        "tipo": tipo_val,
                        "unidade": unidade_val,
                        "valor_unitario": valor,
                        "ncm": ncm_obj,
                        "ativo": ativo_bool,
                    },
                )
                if created:
                    criados += 1
                else:
                    atualizados += 1

            except Exception as exc:
                erros.append(f"Linha {idx}: {exc}")

        if criados:
            messages.success(request, f"{criados} material(is) criado(s).")
        if atualizados:
            messages.info(request, f"{atualizados} material(is) atualizado(s).")
        if erros:
            preview = "; ".join(erros[:10])
            extra = f" (+{len(erros) - 10} erros)" if len(erros) > 10 else ""
            messages.warning(request, f"Erros encontrados: {preview}{extra}")
        if not criados and not atualizados and not erros:
            messages.warning(request, "Nenhuma linha válida encontrada na planilha.")

        return redirect("suprimentos:material_list")

    @staticmethod
    def _build_choice_map(choices):
        m = {}
        for value, label in choices:
            m[str(value).strip().upper()] = value
            m[str(label).strip().upper()] = value
        return m


class MaterialModeloDownloadView(
    LoginRequiredMixin,
    AppPermissionMixin,
    RequireActiveFilialMixin,
    View,
):
    """Gera e baixa a planilha modelo .xlsx para importação de materiais."""
    app_label_required = "suprimentos"

    def get(self, request, *args, **kwargs):
        wb = openpyxl.Workbook()

        ws = wb.active
        ws.title = "Materiais"

        for col_idx, (_, header, width, dica) in enumerate(COLUNAS, start=1):
            cell = ws.cell(row=1, column=col_idx, value=header)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = CENTER
            cell.border = BORDER
            cell.comment = openpyxl.comments.Comment(dica, "Sistema")
            ws.column_dimensions[get_column_letter(col_idx)].width = width
        ws.row_dimensions[1].height = 32
        ws.freeze_panes = "A2"

        exemplo = [
            "Luva de Segurança Nitrílica", "EPI", "Proteção das Mãos",
            "Volk", "PÇ", "12.50", "40159000", "Sim",
        ]
        for col_idx, val in enumerate(exemplo, start=1):
            c = ws.cell(row=2, column=col_idx, value=val)
            c.font = Font(italic=True, color="9CA3AF")
            c.border = BORDER

        self._add_dropdown(ws, "B", [v for v, _ in CategoriaMaterial.choices])
        self._add_dropdown(ws, "C", [v for v, _ in TipoMaterial.choices])
        self._add_dropdown(ws, "E", [v for v, _ in UnidadeMedida.choices])
        self._add_dropdown(ws, "H", ["Sim", "Não"])

        ws_inst = wb.create_sheet("Instruções")
        instrucoes = [
            "INSTRUÇÕES PARA IMPORTAÇÃO DE MATERIAIS",
            "",
            "1. Preencha uma linha por material.",
            "2. Campos com * são obrigatórios.",
            "3. Apague a linha de exemplo antes de importar.",
            "4. Classificação aceita: " +
            ", ".join(v for v, _ in CategoriaMaterial.choices),
            "5. Tipo aceita: " + ", ".join(v for v, _ in TipoMaterial.choices),
            "6. Unidade aceita: " + ", ".join(v for v, _ in UnidadeMedida.choices),
            "7. Valor unitário: use ponto ou vírgula (ex.: 12.50 ou 12,50).",
            "8. NCM: informe o código existente no cadastro de tributação.",
            "9. Materiais com mesma Descrição + Marca serão ATUALIZADOS.",
            "10. Erros em uma linha não impedem o processamento das demais.",
        ]
        for i, txt in enumerate(instrucoes, start=1):
            c = ws_inst.cell(row=i, column=1, value=txt)
            if i == 1:
                c.font = Font(bold=True, size=13, color="2563EB")
        ws_inst.column_dimensions["A"].width = 90

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        resp = HttpResponse(
            buffer.read(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
        )
        resp["Content-Disposition"] = (
            'attachment; filename="modelo_importacao_materiais.xlsx"'
        )
        return resp

    @staticmethod
    def _add_dropdown(ws, coluna, valores):
        formula = '"{}"'.format(",".join(valores))
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        dv.error = "Selecione um valor válido da lista."
        dv.errorTitle = "Valor inválido"
        ws.add_data_validation(dv)
        dv.add(f"{coluna}2:{coluna}1000")

# ═════════════════════ VERBA ═════════════════════
class _VerbaBase(SuprimentosMixin):
    model = VerbaContrato
    filial_field = "contrato__filial"

class _VerbaFormBase(SuccessMessageMixin, _VerbaBase):
    form_class = VerbaContratoForm
    template_name = "suprimentos/verba_form.html"
    success_url = reverse_lazy("suprimentos:verba_list")

class VerbaContratoListView(_VerbaBase, ListView):
    template_name = "suprimentos/verba_list.html"
    context_object_name = "verbas"
    paginate_by = 25

    def get_queryset(self):
        g = self.request.GET
        qs = super().get_queryset().select_related("contrato", "contrato__filial") \
                                   .order_by("-ano", "-mes", "contrato__cm")
        if c := g.get("contrato"):
            qs = qs.filter(contrato_id=c)
        if a := g.get("ano"):
            qs = qs.filter(ano=a)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(titulo_pagina="Verbas Mensais",
                   contratos=escopo_filial(Contrato.objects.filter(ativo=True), self.request).order_by("cm"),
                   contrato_atual=self.request.GET.get("contrato", ""),
                   ano_atual=self.request.GET.get("ano", ""))
        return ctx

class VerbaContratoDetailView(_VerbaBase, DetailView):
    template_name = "suprimentos/verba_detail.html"
    context_object_name = "verba"
    template_name = "suprimentos/verba_detail.html"
    context_object_name = "verba"
    model = VerbaContrato

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        v = self.object
        ctx["titulo_pagina"] = f"Verba {v.mes:02d}/{v.ano} — {v.contrato.cm}"

        def pct(compra, verba):
            """Percentual consumido da verba (0-100+)."""
            if verba and verba > 0:
                return round((compra / verba) * 100, 1)
            return 0

        ctx["linhas"] = [
            {
                "label": "EPI",
                "verba": v.verba_epi,
                "compra": v.compra_epi,
                "saldo": v.saldo_epi,
                "pct": pct(v.compra_epi, v.verba_epi),
            },
            {
                "label": "Consumo",
                "verba": v.verba_consumo,
                "compra": v.compra_consumo,
                "saldo": v.saldo_consumo,
                "pct": pct(v.compra_consumo, v.verba_consumo),
            },
            {
                "label": "Ferramenta",
                "verba": v.verba_ferramenta,
                "compra": v.compra_ferramenta,
                "saldo": v.saldo_ferramenta,
                "pct": pct(v.compra_ferramenta, v.verba_ferramenta),
            },
        ]
        ctx["pct_total"] = pct(v.compra_total, v.verba_total)

        # ── Verba do mês anterior ──────────────────────────────
        if v.mes == 1:
            ano_ant, mes_ant = v.ano - 1, 12
        else:
            ano_ant, mes_ant = v.ano, v.mes - 1

        anterior = (
            VerbaContrato.objects
            .filter(contrato=v.contrato, ano=ano_ant, mes=mes_ant)
            .first()
        )
        ctx["verba_anterior"] = anterior
        ctx["mes_anterior"] = f"{mes_ant:02d}/{ano_ant}"
        if anterior:
            ctx["linhas_anterior"] = [
                {"label": "EPI", "verba": anterior.verba_epi, "compra": anterior.compra_epi, "saldo": anterior.saldo_epi},
                {"label": "Consumo", "verba": anterior.verba_consumo, "compra": anterior.compra_consumo, "saldo": anterior.saldo_consumo},
                {"label": "Ferramenta", "verba": anterior.verba_ferramenta, "compra": anterior.compra_ferramenta, "saldo": anterior.saldo_ferramenta},
            ]
        return ctx


class VerbaContratoCreateView(_VerbaFormBase, CreateView):
    permission_required = "suprimentos.add_verbacontrato"
    success_message = "Verba mensal cadastrada com sucesso!"
    extra_context = {"titulo_pagina": "Nova Verba Mensal"}

    def get_initial(self):
        initial = super().get_initial()
        if c := self.request.GET.get("contrato"):
            initial["contrato"] = c
        return initial


class VerbaContratoUpdateView(_VerbaFormBase, UpdateView):
    permission_required = "suprimentos.change_verbacontrato"
    success_message = "Verba mensal atualizada com sucesso!"
    model = VerbaContrato

    def get_initial(self):
        initial = super().get_initial()
        contrato_id = self.request.GET.get("contrato")
        if contrato_id:
            initial["contrato"] = contrato_id
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = f"Editar Verba {self.object.mes:02d}/{self.object.ano}"
        return ctx

    def form_valid(self, form):
        messages.success(self.request, "Verba mensal cadastrada com sucesso!")
        return super().form_valid(form)


class VerbaContratoDeleteView(SuccessMessageMixin, _VerbaBase, DeleteView):
    template_name = "suprimentos/verba_confirm_delete.html"
    permission_required = "suprimentos.delete_verbacontrato"
    success_url = reverse_lazy("suprimentos:verba_list")
    success_message = "Verba excluída com sucesso!"
    extra_context = {"titulo_pagina": "Excluir Verba"}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_pagina"] = f"Editar Verba {self.object.mes:02d}/{self.object.ano}"
        return ctx

    def form_valid(self, form):
        messages.success(self.request, "Verba mensal atualizada com sucesso!")
        return super().form_valid(form)
   

