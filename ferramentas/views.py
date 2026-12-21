# ferramentas/views.py

import base64
import logging
from io import BytesIO
import json
import requests
from django.contrib.contenttypes.models import ContentType
import zipfile
from datetime import timedelta, datetime
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncMonth
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import  timezone
from django.views import View
from django.views.generic import (
    CreateView, DetailView, FormView,
    ListView, TemplateView, UpdateView
)
from django.shortcuts import render
from jsonschema import ValidationError
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from core.mixins import (
    SSTPermissionMixin, ViewFilialScopedMixin,
    AtividadeLogMixin, AppPermissionMixin
)
from core.models import TokenAssinaturaRemota
from django.conf import settings
from .forms import (
    DevolucaoForm, FerramentaForm, MovimentacaoForm, 
    UploadFileForm, MalaFerramentasForm, TermoResponsabilidadeForm
)
from .models import (
    AssinaturaMovimentacao, Atividade, Ferramenta, MalaFerramentas,
    Movimentacao, TermoDeResponsabilidade, ItemTermo
)
from .models import AssinaturaMovimentacao
from .utils import get_logo_base64
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from django.shortcuts import redirect
from django.views import View
from django.views.generic import DetailView, ListView
from django.db import IntegrityError, transaction
from .tasks import gerar_qrcodes_task
from django.core.exceptions import ValidationError
from django.http import Http404
from core.utils import get_filial_ativa, client_ip
from .pdf import render_termo_pdf




logger = logging.getLogger(__name__)

# Definir uma constante para evitar repetição:
_APP = 'ferramentas'
MESES_PT = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun',
            'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']

def _ultimos_meses(n=6):
    """Primeiro dia de cada um dos últimos n meses, do mais antigo ao atual."""
    d = timezone.localdate().replace(day=1)
    meses = []
    for _ in range(n):
        meses.append(d)
        d = (d - timedelta(days=1)).replace(day=1)
    return meses[::-1]  
# =============================================================================
# MIXINS ESPECÍFICOS DO APP
# =============================================================================

class FilialAtribuicaoMixin:
    """
    Mixin para atribuir a filial ativa ao instance antes de salvar.
    Usa a função canônica `get_filial_ativa` (fonte única de verdade).
    """
    def _atribuir_filial(self, instance):
        from core.utils import get_filial_ativa

        filial = get_filial_ativa(self.request.user, self.request)
        if filial is None:
            raise ValueError("Usuário sem filial ativa. Impossível criar registro.")
        instance.filial = filial


class ItemRetrievalMixin:
    """
    Mixin para buscar ferramenta ou mala de forma segura (filtrada por filial).
    """
    def _get_item_seguro(self, model_class, pk):
        qs = model_class.objects.for_request(self.request)
        return get_object_or_404(qs, pk=pk)


# =============================================================================
# DASHBOARD
# =============================================================================

class DashboardView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, TemplateView):
    app_label_required = _APP
    template_name = 'ferramentas/dashboard.html'

    ACOES = [
        # (url_name, texto, ícone, classe, permissão)
        ('ferramentas:ferramenta_create', 'Nova Ferramenta', 'bi-plus-circle', 'primary', 'ferramentas.add_ferramenta'),
        ('ferramentas:ferramenta_list', 'Ferramentas', 'bi-tools', 'outline-primary', 'ferramentas.view_ferramenta'),
        ('ferramentas:mala_create', 'Nova Mala', 'bi-briefcase', 'success', 'ferramentas.add_malaferramentas'),
        ('ferramentas:mala_list', 'Malas/Kits', 'bi-briefcase-fill', 'outline-success', 'ferramentas.view_malaferramentas'),
        ('ferramentas:criar_termo_responsabilidade', 'Novo Termo', 'bi-file-earmark-plus', 'warning', 'ferramentas.add_termoderesponsabilidade'),
        ('ferramentas:termoderesponsabilidade_list', 'Termos', 'bi-file-earmark-text', 'outline-warning', 'ferramentas.view_termoderesponsabilidade'),
        ('ferramentas:importar_ferramentas', 'Importar', 'bi-upload', 'outline-secondary', 'ferramentas.importar_ferramenta'),
        ('ferramentas:imprimir_qrcodes', 'Imprimir QR', 'bi-qr-code', 'outline-dark', 'ferramentas.view_ferramenta'),
        ('ferramentas:imprimir_qrcodes', 'Imprimir QR', 'bi-qr-code', 'outline-dark', 'ferramentas.view_qrcode_ferramenta'),

    ]

    def _acoes_permitidas(self):
        user = self.request.user
        return [
            {'url': reverse(u), 'texto': t, 'icone': i, 'classe': c}
            for u, t, i, c, p in self.ACOES if user.has_perm(p)
        ]


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        request = self.request

        # QuerySets base filtrados por filial
        ferramentas_qs = Ferramenta.objects.for_request(request).ativas()
        malas_qs = MalaFerramentas.objects.for_request(request)
        movimentacoes_qs = Movimentacao.objects.for_request(request)
        atividades_qs = Atividade.objects.for_request(request)

        # Stats em uma única query cada
        f_stats = self._ferramenta_stats(ferramentas_qs)
        m_stats = self._mala_stats(malas_qs)

        # Movimentações ativas (em uso)
        movs_ativas = movimentacoes_qs.filter(
            data_devolucao__isnull=True
        ).select_related('ferramenta', 'mala', 'retirado_por')

        # Movimentações atrasadas
        movs_atrasadas = movs_ativas.filter(
            data_devolucao_prevista__lt=timezone.now()
        )

        context.update({
            'titulo_pagina': "Dashboard de Operações",
            'status_ferramentas': f_stats,
            'status_malas': m_stats,
            'status_total': self._totais(f_stats, m_stats, movimentacoes_qs, atividades_qs),
            'acoes_rapidas': self._acoes_permitidas(),
            'pode_gerar_qr': self.request.user.has_perms(
                            ['ferramentas.change_ferramenta', 'ferramentas.gerar_qrcode_ferramenta']),
            # Gráficos
            'ferramentas_chart_data': {
                'labels': ['Disponível', 'Em Uso', 'Em Manutenção'],
                'data': [
                    f_stats.get('disponivel_count', 0),
                    f_stats.get('em_uso_count', 0),
                    f_stats.get('em_manutencao_count', 0),
                ],
                'title': 'Distribuição de Ferramentas'
            },
            'malas_chart_data': {
                'labels': ['Disponível', 'Em Uso'],
                'data': [
                    m_stats.get('disponivel_count', 0),
                    m_stats.get('em_uso_count', 0),
                ],
                'title': 'Distribuição de Malas/Kits'
            },

            # Listas
            'ferramentas_em_uso': movs_ativas.filter(ferramenta__isnull=False),
            'malas_em_uso': movs_ativas.filter(mala__isnull=False),
            'movimentacoes_atrasadas': movs_atrasadas,
            'total_atrasadas': movs_atrasadas.count(),
            'ultimas_atividades': atividades_qs.order_by('-timestamp')[:10],
        })
        return context

    def _ferramenta_stats(self, qs):
        em_uso_q = Q(status=Ferramenta.Status.EM_USO) | Q(mala__status=MalaFerramentas.Status.EM_USO)
        em_manutencao_q = Q(status=Ferramenta.Status.EM_MANUTENCAO)
        disponivel_q = ~em_uso_q & ~em_manutencao_q

        return qs.aggregate(
            total_count=Count('id'),
            em_uso_count=Count('id', filter=em_uso_q),
            em_manutencao_count=Count('id', filter=em_manutencao_q),
            disponivel_count=Count('id', filter=disponivel_q),
            total_sum=Sum('quantidade'),
            em_uso_sum=Sum('quantidade', filter=em_uso_q),
            disponivel_sum=Sum('quantidade', filter=disponivel_q),
        )

    def _mala_stats(self, qs):
        disponivel_q = Q(status=MalaFerramentas.Status.DISPONIVEL)
        em_uso_q = Q(status=MalaFerramentas.Status.EM_USO)

        return qs.aggregate(
            # distinct=True é obrigatório: o Sum em 'itens__' faz JOIN e
            # duplicaria as linhas de mala, inflando os Count simples.
            total_count=Count('id', distinct=True),
            disponivel_count=Count('id', filter=disponivel_q, distinct=True),
            em_uso_count=Count('id', filter=em_uso_q, distinct=True),
            total_sum=Sum('itens__quantidade'),
            disponivel_sum=Sum('itens__quantidade', filter=disponivel_q),
        )

    def _totais(self, f, m, movs_qs, ativ_qs):
        return {
            'total': (f.get('total_count') or 0) + (m.get('total_count') or 0),
            'disponivel': (f.get('disponivel_count') or 0) + (m.get('disponivel_count') or 0),
            'em_uso': (f.get('em_uso_count') or 0) + (m.get('em_uso_count') or 0),
            'em_manutencao': f.get('em_manutencao_count') or 0,
            'total_itens_ferramentas': f.get('total_sum') or 0,
            'total_itens_malas': m.get('total_sum') or 0,
            'total_itens_geral': (f.get('total_sum') or 0) + (m.get('total_sum') or 0),
            'quantidade_ferramentas_disponiveis': f.get('disponivel_count') or 0,
            'quantidade_malas_disponiveis': m.get('disponivel_count') or 0,
            'total_malas': m.get('total_count') or 0,
            'total_ferramentas': f.get('total_count') or 0,
            'total_movimentacoes': movs_qs.count(),
            'total_atividades': ativ_qs.count(),
        }


# =============================================================================
# FERRAMENTAS — CRUD
# =============================================================================

class FerramentaListView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, ListView):
    app_label_required = _APP
    model = Ferramenta
    template_name = 'ferramentas/ferramenta_list.html'
    context_object_name = 'ferramentas'
    paginate_by = 30

    def get_queryset(self):
        qs = super().get_queryset().select_related('mala', 'filial')
        search = self.request.GET.get('q', '').strip()
        status_filter = self.request.GET.get('status', '')

        if search:
            qs = qs.filter(
                Q(nome__icontains=search) |
                Q(codigo_identificacao__icontains=search) |
                Q(patrimonio__icontains=search)
            )

        S, MS = Ferramenta.Status, MalaFerramentas.Status
        if status_filter not in S.values:
            return qs.ativas().order_by('nome')

        if status_filter == S.EM_USO:
            qs = qs.filter(Q(status=S.EM_USO) | Q(mala__status=MS.EM_USO))
        elif status_filter == S.DISPONIVEL:
            qs = qs.filter(status=S.DISPONIVEL).filter(
                Q(mala__isnull=True) | Q(mala__status=MS.DISPONIVEL)
            )
        else:
            qs = qs.filter(status=status_filter)
        return qs.order_by('nome')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            status_choices=Ferramenta.Status.choices,
            status_atual=self.request.GET.get('status', ''),
            query=self.request.GET.get('q', ''),
        )
        return context

class FerramentaDetailView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, DetailView):
    app_label_required = _APP
    model = Ferramenta
    template_name = 'ferramentas/ferramenta_detail.html'
    context_object_name = 'ferramenta'

    def get_queryset(self):
        return super().get_queryset().select_related('mala', 'filial', 'fornecedor').prefetch_related(
            'movimentacoes__assinaturas',
            'movimentacoes__retirado_por',
            'movimentacoes__recebido_por',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        f = self.object
        movs = list(f.movimentacoes.all())
        
        # Gráfico: últimos 6 meses, com zero nos meses sem uso
        meses = _ultimos_meses(6)
        contagem = {
            (d['month'].year, d['month'].month): d['count']
            for d in f.movimentacoes.filter(data_retirada__date__gte=meses[0])
                .annotate(month=TruncMonth('data_retirada'))
                .values('month').annotate(count=Count('id'))
        }

        context.update(
            status_efetivo=f.status_efetivo,
            status_efetivo_display=f.get_status_efetivo_display,
            movimentacoes=movs,
            movimentacao_ativa=next((m for m in movs if m.esta_ativa), None),
            atividades=f.atividades.select_related('usuario').order_by('-timestamp')[:20],
            chart={
                'labels': [f"{MESES_PT[m.month - 1]}/{m.year}" for m in meses],
                'data': [contagem.get((m.year, m.month), 0) for m in meses],
            },
            titulo_pagina=f"Painel de Controle: {f.nome}",
            pode_ver_qr=self.request.user.has_perm('ferramentas.view_qrcode_ferramenta'),
            pode_gerar_qr=self.request.user.has_perm('ferramentas.gerar_qrcode_ferramenta'),
        )
        return context



class FerramentaCreateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, FilialAtribuicaoMixin, AtividadeLogMixin, CreateView):
    app_label_required = _APP
    model = Ferramenta
    form_class = FerramentaForm
    template_name = 'ferramentas/ferramenta_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def form_valid(self, form):
        self._atribuir_filial(form.instance)
        response = super().form_valid(form)
        self._log_atividade(
            ferramenta=self.object,
            tipo=Atividade.TipoAtividade.CRIACAO,
            descricao=f"Ferramenta '{self.object.nome}' registrada."
        )
        messages.success(self.request, f"Ferramenta '{self.object.nome}' adicionada com sucesso.")
        return response

    def get_success_url(self):
        return self.object.get_absolute_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = "Adicionar Nova Ferramenta"
        context['is_create'] = True
        return context


class FerramentaUpdateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, AtividadeLogMixin, UpdateView):
    app_label_required = _APP
    model = Ferramenta
    form_class = FerramentaForm
    template_name = 'ferramentas/ferramenta_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def form_valid(self, form):
        response = super().form_valid(form)
        if form.has_changed():
            campos = ', '.join(form.fields[c].label or c for c in form.changed_data)
            self._log_atividade(
                ferramenta=self.object,
                tipo=Atividade.TipoAtividade.ALTERACAO,
                descricao=f"Campos alterados: {campos}.",
            )
        messages.success(self.request, f"'{self.object.nome}' atualizada com sucesso.")
        return response


    def get_success_url(self):
        return self.object.get_absolute_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = f"Editar: {self.object.nome}"
        context['is_create'] = False
        return context


# =============================================================================
# MALAS DE FERRAMENTAS — CRUD
# =============================================================================

class MalaListView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, ListView):
    app_label_required = _APP
    permission_required = 'ferramentas.view_malaferramentas'
    model = MalaFerramentas
    template_name = 'ferramentas/mala_list.html'
    context_object_name = 'malas'
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset()
        query = self.request.GET.get('q', '').strip()
        if query:
            qs = qs.filter(
                Q(nome__icontains=query) |
                Q(codigo_identificacao__icontains=query)
            )
        return qs.annotate(item_count=Count('itens')).prefetch_related('itens').order_by('nome')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['query'] = self.request.GET.get('q', '')
        return context


class MalaDetailView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, DetailView):
    app_label_required = _APP
    model = MalaFerramentas
    template_name = 'ferramentas/mala_detail.html'
    context_object_name = 'mala'

    def get_queryset(self):
        return super().get_queryset().prefetch_related(
            'movimentacoes__retirado_por',
            'atividades__usuario',
            'itens'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        mala = self.object
        user = self.request.user
        context['movimentacoes'] = mala.movimentacoes.all()
        context['atividades'] = mala.atividades.all()[:20]
        context['movimentacao_ativa'] = next(
            (m for m in context['movimentacoes'] if m.esta_ativa), None
        )
        context['titulo_pagina'] = f"Painel de Controle: {mala.nome}"
        context['total_itens'] = self.object.itens.count()
        context['movimentacoes'] = (
            self.object.movimentacoes
            .select_related('funcionario', 'recebido_por')
            .prefetch_related('assinaturas')
            .order_by('-data_retirada')
        )
        context['pode_ver_qr'] = user.has_perm('ferramentas.view_qrcode_mala')
        context['pode_gerar_qr'] = user.has_perm('ferramentas.gerar_qrcode_mala')
        return context


class MalaCreateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, FilialAtribuicaoMixin, AtividadeLogMixin, CreateView):
    app_label_required = _APP
    model = MalaFerramentas
    form_class = MalaFerramentasForm
    template_name = 'ferramentas/mala_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def form_valid(self, form):
        self._atribuir_filial(form.instance)
        response = super().form_valid(form)
        self._log_atividade(
            mala=self.object,
            tipo=Atividade.TipoAtividade.CRIACAO,
            descricao=f"Mala '{self.object.nome}' registrada."
        )
        messages.success(self.request, f"Mala '{self.object.nome}' criada com sucesso.")
        return response

    def get_success_url(self):
        return self.object.get_absolute_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = "Nova Mala de Ferramentas"
        return context


class MalaUpdateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, AtividadeLogMixin, UpdateView):
    app_label_required = _APP
    model = MalaFerramentas
    form_class = MalaFerramentasForm
    template_name = 'ferramentas/mala_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def form_valid(self, form):
        response = super().form_valid(form)
        self._log_atividade(
            mala=self.object,
            tipo=Atividade.TipoAtividade.ALTERACAO,
            descricao=f"Dados da mala '{self.object.nome}' atualizados."
        )
        messages.success(self.request, f"Mala '{self.object.nome}' atualizada com sucesso.")
        return response

    def get_success_url(self):
        return self.object.get_absolute_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = f"Editar: {self.object.nome}"
        return context


# =============================================================================
# AÇÕES DE FERRAMENTA (Manutenção, Inativação)
# =============================================================================

class AcaoFerramentaBaseView(LoginRequiredMixin, AppPermissionMixin, ItemRetrievalMixin, AtividadeLogMixin, View):
    """Base para ações rápidas (POST) sobre ferramentas."""
    app_label_required = _APP

    def get_ferramenta(self):
        return self._get_item_seguro(Ferramenta, self.kwargs['pk'])


class IniciarManutencaoView(AcaoFerramentaBaseView):
    permission_required = 'ferramentas.change_ferramenta'
    def post(self, request, *args, **kwargs):
        ferramenta = self.get_ferramenta()
        if ferramenta.status != Ferramenta.Status.DISPONIVEL:
            messages.error(request, "A ferramenta precisa estar 'Disponível' para entrar em manutenção.")
            return redirect(ferramenta.get_absolute_url())

        ferramenta.status = Ferramenta.Status.EM_MANUTENCAO
        ferramenta.save(update_fields=['status'])
        self._log_atividade(
            tipo=Atividade.TipoAtividade.MANUTENCAO_INICIO,
            descricao="Manutenção iniciada.",
            ferramenta=ferramenta,
        )
        messages.success(request, f"'{ferramenta.nome}' colocada em manutenção.")
        return redirect(ferramenta.get_absolute_url())


class FinalizarManutencaoView(AcaoFerramentaBaseView):
    permission_required = 'ferramentas.change_ferramenta'
    def post(self, request, *args, **kwargs):
        ferramenta = self.get_ferramenta()
        if ferramenta.status != Ferramenta.Status.EM_MANUTENCAO:
            messages.error(request, "A ferramenta precisa estar 'Em Manutenção'.")
            return redirect(ferramenta.get_absolute_url())

        ferramenta.status = Ferramenta.Status.DISPONIVEL
        ferramenta.save(update_fields=['status'])
        self._log_atividade(
            ferramenta=ferramenta,
            tipo=Atividade.TipoAtividade.MANUTENCAO_FIM,
            descricao="Manutenção finalizada."
        )
        messages.success(request, f"Manutenção de '{ferramenta.nome}' finalizada.")
        return redirect(ferramenta.get_absolute_url())


class InativarFerramentaView(AcaoFerramentaBaseView):
    permission_required = 'ferramentas.change_ferramenta'
    def post(self, request, *args, **kwargs):
        ferramenta = self.get_ferramenta()
        if ferramenta.status != Ferramenta.Status.DISPONIVEL:
            messages.error(request, "A ferramenta precisa estar 'Disponível' para ser inativada.")
            return redirect(ferramenta.get_absolute_url())

        ferramenta.status = Ferramenta.Status.DESCARTADA
        ferramenta.data_descarte = timezone.now().date()
        ferramenta.save(update_fields=['status', 'data_descarte'])
        self._log_atividade(
            ferramenta=ferramenta,
            tipo=Atividade.TipoAtividade.DESCARTE,
            descricao="Ferramenta marcada como descartada/inativa."
        )
        messages.success(request, f"'{ferramenta.nome}' inativada com sucesso.")
        return redirect('ferramentas:ferramenta_list')

# =============================================================================
# ferramentas/views.py — tratar IntegrityError da constraint
#    (defesa final, caso dois requests passem pela validação do form
#    ao mesmo tempo e caiam juntos na constraint do banco)
# =============================================================================

def _processar_assinatura(ass, remota, assinatura_base64, request):
    """Remoto: token do core (TokenAssinaturaRemota). Local: salva a imagem."""
    if remota:
        token = ass.gerar_token_assinatura(usuario=request.user)
        return ass.get_link_assinatura(token, request)
    ass.salvar_assinatura(assinatura_base64=assinatura_base64, ip=client_ip(request))
    return None

class MovimentacaoCreateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin,
                             ItemRetrievalMixin, AtividadeLogMixin, CreateView):
    app_label_required = _APP
    model = Movimentacao
    form_class = MovimentacaoForm
    template_name = 'ferramentas/retirada_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.ferramenta = self.mala = None
        if 'ferramenta_pk' in kwargs:
            self.ferramenta = self._get_item_seguro(Ferramenta, kwargs['ferramenta_pk'])
            self.permission_required = 'ferramentas.retirar_ferramenta'
        elif 'mala_pk' in kwargs:
            self.mala = self._get_item_seguro(MalaFerramentas, kwargs['mala_pk'])
            self.permission_required = 'ferramentas.retirar_mala'
        else:
            raise Http404("Item não informado.")
        return super().dispatch(request, *args, **kwargs)

    @property
    def item(self):
        return self.ferramenta or self.mala

    @property
    def campo_item(self):
        return 'ferramenta' if self.ferramenta else 'mala'

    def _assinatura_remota(self, form):
        return (bool(form.cleaned_data.get('assinatura_remota'))
                or self.request.POST.get('modo_assinatura') == 'remoto')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(request=self.request, ferramenta=self.ferramenta, mala=self.mala)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['item'] = self.item
        context['titulo_pagina'] = f"Checklist de Retirada: {self.item.nome}"
        return context

    @transaction.atomic
    def form_valid(self, form):
        cd = form.cleaned_data
        remota = self._assinatura_remota(form) 
        funcionario = cd['funcionario']

        item = self.item.__class__.objects.select_for_update().get(pk=self.item.pk)

        if not funcionario.esta_ativo:
            form.add_error('funcionario', f"{funcionario} não está ativo.")
            return self.form_invalid(form)

        if Movimentacao.objects.filter(**{self.campo_item: item},
                                    data_devolucao__isnull=True).exists():
            form.add_error(None, "Este item já possui uma retirada ativa. Atualize a página e tente novamente.")
            return self.form_invalid(form)

        link = None
        try:
            with transaction.atomic():
                mov = form.save(commit=False)
                setattr(mov, self.campo_item, item)
                mov.filial = item.filial
                mov.registrado_por = self.request.user
                mov.funcionario = funcionario
                mov.retirado_por = funcionario.usuario or self.request.user
                mov.save()

                item.status = item.Status.EM_USO
                item.save(update_fields=['status'])

                ass = AssinaturaMovimentacao.objects.create(
                    movimentacao=mov, tipo=AssinaturaMovimentacao.Tipo.RETIRADA,
                )
                link = _processar_assinatura(ass, remota, cd.get('assinatura_base64'), self.request)
        except IntegrityError:
            form.add_error(None, "Este item acabou de ser retirado por outro usuário. Tente novamente.")
            return self.form_invalid(form)
        except ValidationError as e:
            form.add_error(None, e.messages)
            return self.form_invalid(form)

        self.object = mov

        self._log_atividade(
            tipo=Atividade.TipoAtividade.RETIRADA,
            descricao=f"Retirada para {funcionario}, registrada por {self.request.user}.",
            ferramenta=self.ferramenta, mala=self.mala,
        )
        msg = f" Link de assinatura: {link}" if link else ""
        messages.success(self.request, f"Retirada de '{item.nome}' registrada.{msg}")
        return redirect(item.get_absolute_url())


class DevolucaoUpdateView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin,
                          AtividadeLogMixin, UpdateView):
    app_label_required = _APP
    model = Movimentacao
    form_class = DevolucaoForm
    template_name = 'ferramentas/devolucao_form.html'
    context_object_name = 'movimentacao'

    def get_queryset(self):
        return (super().get_queryset()
                .filter(data_devolucao__isnull=True)
                .select_related('ferramenta', 'mala', 'retirado_por')
                .prefetch_related('mala__itens'))

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.object = self.get_object()
        self.permission_required = (
            'ferramentas.devolver_mala' if self.object.mala_id else 'ferramentas.devolver_ferramenta'
        )
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        return getattr(self, 'object', None) or super().get_object(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['item'] = self.object.ferramenta or self.object.mala
        return context


    @transaction.atomic
    def form_valid(self, form):
        cd = form.cleaned_data

        # Trava a movimentação para impedir duas devoluções ao mesmo tempo
        mov_atual = (Movimentacao.objects.select_for_update()
                     .filter(pk=self.object.pk, data_devolucao__isnull=True)
                     .first())
        if mov_atual is None:
            item = self.object.ferramenta or self.object.mala
            messages.warning(self.request, "Esta movimentação já foi devolvida.")
            return redirect(item.get_absolute_url())

        item_ref = mov_atual.ferramenta or mov_atual.mala
        item = item_ref.__class__.objects.select_for_update().get(pk=item_ref.pk)

        link = None
        try:
            with transaction.atomic():  # savepoint: em caso de erro, desfaz só este bloco
                mov = form.save(commit=False)
                mov.data_devolucao = timezone.now()
                mov.recebido_por = self.request.user
                mov.save()

                item.status = item.Status.DISPONIVEL
                item.save(update_fields=['status'])

                ass, _ = AssinaturaMovimentacao.objects.get_or_create(
                    movimentacao=mov, tipo=AssinaturaMovimentacao.Tipo.DEVOLUCAO,
                )
                link = _processar_assinatura(
                    ass, cd['assinatura_remota'], cd.get('assinatura_base64'), self.request
                )
        except ValidationError as e:
            self.object.data_devolucao = None  # limpa o valor que ficou na memória
            form.add_error(None, e.messages)
            return self.form_invalid(form)

        self.object = mov

        self._log_atividade(
            tipo=Atividade.TipoAtividade.DEVOLUCAO,
            descricao=f"Devolvido, recebido por {self.request.user}.",
            ferramenta=mov.ferramenta, mala=mov.mala,
        )

        msg = f" Link de assinatura: {link}" if link else ""
        messages.success(self.request, f"Devolução registrada.{msg}")
        return redirect(item.get_absolute_url())



# =============================================================================
# IMPORTAÇÃO E UTILITÁRIOS
# =============================================================================

class DownloadTemplateView(LoginRequiredMixin, AppPermissionMixin, View):
    app_label_required = _APP

    HEADERS = [
        "Nome da Ferramenta*", "Código de Identificação*",
        "Data de Aquisição (dd/mm/aaaa)*", "Localização Padrão*",
        "Nº de Patrimônio", "Fabricante", "Modelo", "Série",
        "Tamanho da Polegada", "Numero Laudo Técnico",
        "Mala", "Filial", "Quantidade", "Observações",
    ]

    # 🆕 Linha de exemplo — mostra ao usuário o formato esperado de cada coluna
    EXEMPLO = [
        "Furadeira de Impacto", "FUR-0001", "15/03/2024", "Armário A - Gaveta 3",
        "PAT-98765", "Bosch", "GSB 550", "SN123456XYZ",
        "1/2 pol.", "LT-2024-001",
        "Mala Elétrica 01", "Matriz", 1, "Ferramenta revisada na aquisição",
    ]

    # 🆕 Notas explicativas por coluna (exibidas como comentário na célula do cabeçalho)
    NOTAS = {
        1: "Nome descritivo da ferramenta. Campo obrigatório.",
        2: "Código único de identificação (ex: QR Code). Não pode repetir. Campo obrigatório.",
        3: "Use o formato dd/mm/aaaa. Ex: 15/03/2024. Campo obrigatório.",
        4: "Onde a ferramenta fica guardada normalmente. Campo obrigatório.",
        5: "Número de patrimônio da empresa, se houver. Opcional.",
        6: "Marca/fabricante da ferramenta. Opcional.",
        7: "Modelo específico. Opcional.",
        8: "Número de série do fabricante. Opcional.",
        9: "Tamanho ou polegada, se aplicável (ex: 1/2 pol.). Opcional.",
        10: "Número de laudo técnico, se houver. Opcional.",
        11: "Nome exato de uma Mala já cadastrada no sistema, se a ferramenta pertencer a uma. Deixe em branco se não pertencer a nenhuma mala.",
        12: "Nome exato de uma Filial-SP já cadastrada. Se deixado em branco, será usada a filial ativa no momento da importação.",
        13: "Quantidade de unidades desta ferramenta. Se em branco, será considerado 0.",
        14: "Observações gerais. Opcional.",
    }

    def get(self, request, *args, **kwargs):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Modelo de Importação"

        header_font = Font(name='Calibri', bold=True, color='FFFFFF', size=12)
        header_fill = PatternFill(start_color='004C99', end_color='004C99', fill_type='solid')
        header_align = Alignment(horizontal='center', vertical='center')
        thin_border = Border(
            left=Side(style='thin'), right=Side(style='thin'),
            top=Side(style='thin'), bottom=Side(style='thin')
        )

        # 🆕 estilo da linha de exemplo
        exemplo_font = Font(name='Calibri', italic=True, color='666666', size=11)
        exemplo_fill = PatternFill(start_color='FFF9E6', end_color='FFF9E6', fill_type='solid')
        exemplo_align = Alignment(horizontal='center', vertical='center')

        from openpyxl.comments import Comment  # 🆕

        for col_num, title in enumerate(self.HEADERS, 1):
            cell = ws.cell(row=1, column=col_num, value=title)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            cell.border = thin_border
            ws.column_dimensions[get_column_letter(col_num)].width = 30

            # 🆕 comentário explicativo no cabeçalho
            nota = self.NOTAS.get(col_num)
            if nota:
                comment = Comment(nota, "Sistema")
                comment.width = 250
                comment.height = 80
                cell.comment = comment

        # 🆕 linha 2 — exemplo preenchido
        for col_num, valor in enumerate(self.EXEMPLO, 1):
            cell = ws.cell(row=2, column=col_num, value=valor)
            cell.font = exemplo_font
            cell.fill = exemplo_fill
            cell.alignment = exemplo_align
            cell.border = thin_border

        ws.freeze_panes = "A2"  # 🆕 mantém cabeçalho visível ao rolar

        # 🆕 aba de instruções detalhadas
        ws_instrucoes = wb.create_sheet("Instruções")
        ws_instrucoes.column_dimensions['A'].width = 100
        instrucoes = [
            "COMO PREENCHER A PLANILHA DE IMPORTAÇÃO DE FERRAMENTAS",
            "",
            "1. Não altere a ordem ou o nome das colunas na aba 'Modelo de Importação'.",
            "2. A linha 2 (em itálico e destacada) é apenas um EXEMPLO — apague-a ou substitua pelos seus dados reais.",
            "3. Campos marcados com * no cabeçalho são obrigatórios.",
            "4. 'Código de Identificação' deve ser único — não pode repetir nem na planilha nem no sistema.",
            "5. 'Data de Aquisição' deve estar no formato dd/mm/aaaa (ex: 15/03/2024).",
            "6. 'Mala' deve conter o nome EXATO de uma mala já cadastrada no sistema (na mesma filial). Deixe em branco se a ferramenta não pertence a nenhuma mala.",
            "7. 'Filial-SP' deve conter o nome EXATO de uma filial já cadastrada. Se deixado em branco, será usada a filial ativa da sua sessão no momento do upload.",
            "8. Passe o mouse sobre o cabeçalho de cada coluna (triângulo vermelho no canto) para ver a explicação de cada campo.",
            "9. Salve o arquivo em formato .xlsx antes de fazer o upload.",
            "10. Após o upload, o sistema informará linha a linha quaisquer erros encontrados (dados faltando, duplicados, etc.).",
        ]
        for i, linha in enumerate(instrucoes, 1):
            cell = ws_instrucoes.cell(row=i, column=1, value=linha)
            if i == 1:
                cell.font = Font(bold=True, size=13, color='004C99')
            else:
                cell.font = Font(size=11)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="modelo_importacao_ferramentas.xlsx"'
        wb.save(response)
        return response

class ImportarFerramentasView(LoginRequiredMixin, AppPermissionMixin, FormView):
    """Importa ferramentas via planilha Excel."""
    app_label_required = _APP
    template_name = 'ferramentas/importar_ferramentas.html'
    form_class = UploadFileForm
    success_url = reverse_lazy('ferramentas:ferramenta_list')
    permission_required = 'ferramentas.importar_ferramenta'

    def form_valid(self, form):
        from core.utils import get_filial_ativa
        filial = get_filial_ativa(self.request.user, self.request)
        if filial is None:
            messages.error(self.request, "Selecione uma filial ativa antes de importar.")
            return self.form_invalid(form)
        try:
            result = self._processar_planilha(form.cleaned_data['file'], filial)
        except Exception:
            logger.exception("Falha na importação de ferramentas")
            messages.error(self.request, "Arquivo inválido ou corrompido.")
            return self.form_invalid(form)
        if result['erros']:
            for e in result['erros'][:50]:
                messages.error(self.request, e)
            return self.form_invalid(form)
        with transaction.atomic():
            for f in result['ferramentas']:
                f.save()                       # gera QR (bulk_create não chama save)
        messages.success(self.request, f"{len(result['ferramentas'])} ferramentas importadas.")
        return redirect(self.success_url)

    def _resolver_filial(self, nome, filial_ativa, linha, erros):
        if nome and str(nome).strip().lower() != filial_ativa.nome.lower():
            erros.append(f"Linha {linha}: só é permitido importar para '{filial_ativa.nome}'.")
            return None
        return filial_ativa

    def _resolver_mala(self, nome, filial, linha, erros):
        if nome and filial:
            try:
                return MalaFerramentas.objects.get(nome__iexact=str(nome).strip(), filial=filial)
            except MalaFerramentas.DoesNotExist:
                erros.append(f"Linha {linha}: Mala '{nome}' não encontrada na filial '{filial.nome}'.")
                return None
        return None


    def _processar_planilha(self, file, active_filial_id):
        """Processa planilha e retorna dict com ferramentas e erros."""
        wb = openpyxl.load_workbook(file, read_only=True, data_only=True)
        ws = wb.active
        ferramentas, erros = [], []
        codigos_processados = set()
    
        for i, row in enumerate(ws.iter_rows(min_row=2, max_col=14, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue

            (
                nome, codigo, data_str, localizacao, patrimonio,
                fabricante, modelo, serie, tamanho, laudo,
                mala_nome, filial_nome, quantidade, observacoes
            ) = row

            # Validação de campos obrigatórios
            if not all([nome, codigo, data_str, localizacao]):
                erros.append(f"Linha {i}: Dados obrigatórios faltando.")
                continue

            codigo = str(codigo).strip()
            if codigo in codigos_processados:
                erros.append(f"Linha {i}: Código '{codigo}' duplicado na planilha.")
                continue

            # Parse da data
            try:
                if isinstance(data_str, datetime):
                    data_aquisicao = data_str.date()
                else:
                    data_aquisicao = datetime.strptime(str(data_str).split(" ")[0], '%d/%m/%Y').date()
            except (ValueError, TypeError):
                erros.append(f"Linha {i}: Data inválida '{data_str}'. Use dd/mm/aaaa.")
                continue

            # Verifica duplicidade no banco
            if Ferramenta._base_manager.filter(codigo_identificacao__iexact=codigo).exists():
                erros.append(f"Linha {i}: Código '{codigo}' já existe no sistema.")
                continue

            # Resolve filial
            filial_obj = self._resolver_filial(filial_nome, active_filial_id, i, erros)
            if filial_obj is None and filial_nome:
                continue

            # Resolve mala
            mala_obj = self._resolver_mala(mala_nome, filial_obj, i, erros)
            if mala_obj is None and mala_nome:
                continue

            ferramentas.append(Ferramenta(
                nome=nome,
                codigo_identificacao=codigo.upper(),
                data_aquisicao=data_aquisicao,
                localizacao_padrao=localizacao,
                patrimonio=patrimonio or None,
                fabricante_marca=fabricante or None,
                modelo=modelo or None,
                serie=serie or None,
                tamanho_polegadas=tamanho or None,
                numero_laudo_tecnico=laudo or None,
                quantidade=quantidade or 0,
                mala=mala_obj,
                filial=filial_obj,
                observacoes=observacoes or None,
            ))
            codigos_processados.add(codigo)

        return {'ferramentas': ferramentas, 'erros': erros}



# ============================================================
# ferramentas/views.py  (substitua as 3 views)
# Remova os imports não usados: subprocess, sys, settings (se só eram usados aqui)
# ============================================================
class ImprimirQRCodesView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, ListView):
    app_label_required = _APP
    permission_required = 'ferramentas.view_qrcode_ferramenta'
    model = Ferramenta
    template_name = 'ferramentas/imprimir_qrcodes.html'
    context_object_name = 'ferramentas'

    def get_queryset(self):
        return (
            super().get_queryset()
            .ativas()
            .com_qr_code()
            .select_related('mala')
            .order_by('nome')
        )


class ResultadoScanView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, DetailView):
    app_label_required = _APP
    model = Ferramenta
    template_name = 'ferramentas/resultado_scan.html'
    context_object_name = 'ferramenta'
    slug_field = 'codigo_identificacao'
    slug_url_kwarg = 'codigo_identificacao'

    def get_queryset(self):
        return super().get_queryset().select_related('mala')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        ferramenta = self.object

        # Movimentação ativa pode estar na ferramenta OU na mala à qual ela pertence
        filtro = Q(ferramenta=ferramenta)
        if ferramenta.mala_id:
            filtro |= Q(mala_id=ferramenta.mala_id)

        context['movimentacao_ativa'] = (
            Movimentacao.objects
            .filter(filtro, data_devolucao__isnull=True)
            .select_related('retirado_por', 'termo_responsabilidade')
            .first()
        )
        return context


class GerarQRCodesView(LoginRequiredMixin, AppPermissionMixin, SSTPermissionMixin, View):
    app_label_required = _APP
    permission_required = 'ferramentas.gerar_qrcode_ferramenta'

    def post(self, request, *args, **kwargs):
        forcar = request.POST.get('forcar') == '1'
        filial = get_filial_ativa(request.user, request)
        if filial is None and not request.user.is_superuser:
            messages.error(request, "Selecione uma filial.")
            return redirect('ferramentas:ferramenta_list')
        gerar_qrcodes_task.delay(forcar=forcar, filial_id=getattr(filial, 'pk', None))
  
        messages.error(request, "Erro ao gerar QR Code. Contate o suporte.")
        return redirect('ferramentas:ferramenta_list')

class GerarQRCodeItemView(LoginRequiredMixin, AppPermissionMixin, ItemRetrievalMixin, View):
    """Gera/regera o QR de uma ferramenta ou mala específica."""
    app_label_required = _APP
    permission_required = 'ferramentas.gerar_qrcode_ferramenta'  # default, ajustado no dispatch

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.model = MalaFerramentas if kwargs.get('tipo') == 'mala' else Ferramenta
        self.permission_required = (
            'ferramentas.gerar_qrcode_mala' if self.model is MalaFerramentas
            else 'ferramentas.gerar_qrcode_ferramenta'
        )
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, tipo, pk):
        item = self._get_item_seguro(self.model, pk)
        try:
            item.regenerar_qr()
            messages.success(request, f"QR Code de '{item.nome}' gerado com sucesso.")
        except Exception as e:
            logger.exception("Erro ao gerar QR de %s #%s", tipo, pk)
            messages.error(request, f"Erro ao gerar QR Code: {e}")
        return redirect(item.get_absolute_url())


# =============================================================================
# TERMOS DE RESPONSABILIDADE
# =============================================================================

class TermoListView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, ListView):
    app_label_required = _APP
    model = TermoDeResponsabilidade
    template_name = 'ferramentas/termo_list.html'
    context_object_name = 'termos'
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().select_related('responsavel', 'filial', 'movimentado_por')

        # Filtros
        status = self.request.GET.get('status', '')
        search = self.request.GET.get('q', '').strip()

        if status:
            qs = qs.filter(status=status)
        if search:
            qs = qs.filter(
                Q(contrato__icontains=search) |
                Q(responsavel__nome_completo__icontains=search) |
                Q(pk__icontains=search)
            )

        return qs.order_by('-data_emissao')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['status_choices'] = TermoDeResponsabilidade.StatusTermo.choices
        context['status_atual'] = self.request.GET.get('status', '')
        context['query'] = self.request.GET.get('q', '')
        return context

# helper -------------------
def _token_valido(obj):
    ct = ContentType.objects.get_for_model(obj)
    for t in (TokenAssinaturaRemota.objects
              .filter(content_type=ct, object_id=obj.pk, usado_em__isnull=True)
              .order_by('-pk')):
        if t.valido:
            return t
    return None

class TermoDetailView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, DetailView):
    app_label_required = _APP
    model = TermoDeResponsabilidade
    template_name = 'ferramentas/termo_detail.html'
    context_object_name = 'termo'
    

    def get_queryset(self):
        return super().get_queryset().prefetch_related(
            'itens__ferramenta', 'itens__mala',
            'movimentacoes_geradas__retirado_por'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        termo = self.object
        context['pode_reverter'] = termo.pode_reverter
        context['titulo_pagina'] = f"Termo de Responsabilidade #{termo.pk}"
        context['itens'] = self.object.itens.select_related('ferramenta', 'mala')

        # ✅ Busca token remoto pendente e válido (mesma lógica do EnviarLinkAssinaturaView)
        link_assinatura = None
        if termo.pode_ser_assinado() and self.request.user.has_perm('ferramentas.enviar_link_assinatura'):
            token_obj = _token_valido(termo)
            if token_obj:
                link_assinatura = termo.get_link_assinatura(token_obj, self.request)
        context['link_assinatura'] = link_assinatura
        return context

class CriarTermoResponsabilidadeView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, FormView):
    app_label_required = _APP
    template_name = 'ferramentas/termo_responsabilidade_form.html'
    form_class = TermoResponsabilidadeForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['ferramentas'] = Ferramenta.objects.for_request(self.request).disponiveis()
        context['malas'] = MalaFerramentas.objects.for_request(self.request).filter(
            status=MalaFerramentas.Status.DISPONIVEL
        )
        ferramentas_qs = context['form'].fields['ferramentas_selecionadas'].queryset
        context['ferramentas_meta'] = {
            str(f.pk): {
                'localizacao': f.localizacao_padrao or '',
                'patrimonio': f.patrimonio or '',
            }
            for f in ferramentas_qs
        }
        return context

    def get_success_url(self):
        return reverse_lazy(
            'ferramentas:termo_detail',
            kwargs={'pk': self.termo_criado.pk}
        )

    def _parse_itens(self, raw):
        """Retorna {pk: {'quantidade': int, 'unidade': str}} ou lança ValidationError."""
        try:
            dados = json.loads(raw or '[]')
            if not isinstance(dados, list) or len(dados) > 200:
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            raise ValidationError("Itens inválidos.")

        itens = {}
        for d in dados:
            try:
                pk = int(d['pk'])
                qtd = int(d.get('quantidade', 1))
            except (KeyError, TypeError, ValueError):
                raise ValidationError("Item com dados inválidos.")
            unidade = str(d.get('unidade', 'UN')).strip().upper()
            if not 1 <= qtd <= 999:
                raise ValidationError("Quantidade deve estar entre 1 e 999.")
            if unidade not in TermoDeResponsabilidade.UNIDADES:
                raise ValidationError(f"Unidade inválida: {unidade}.")
            itens[pk] = {'quantidade': qtd, 'unidade': unidade}
        if not itens:
            raise ValidationError("Nenhum item selecionado.")
        return itens

    def form_valid(self, form):
        modo = self.request.POST.get('modo_assinatura', 'local')
        if modo not in ('local', 'remoto'):
            modo = 'local'
        assinatura_b64 = self.request.POST.get('assinatura_base64')
        if modo == 'local' and not assinatura_b64:
            form.add_error(None, "É obrigatório que o responsável assine o termo.")
            return self.form_invalid(form)

        filial = get_filial_ativa(self.request.user, self.request)
        if filial is None:
            form.add_error(None, "Selecione uma filial ativa.")
            return self.form_invalid(form)

        try:
            itens = self._parse_itens(self.request.POST.get('itens_termo_json'))
            with transaction.atomic():
                termo = self._criar_termo(form, filial, itens, modo, assinatura_b64)
        except ValidationError as e:
            form.add_error(None, e.messages)
            return self.form_invalid(form)

        self.termo_criado = termo
        messages.success(self.request, f"Termo #{termo.pk} criado." +
                        (" Envie o link de assinatura." if modo == 'remoto' else ""))
        return redirect(self.get_success_url())

    def _criar_termo(self, form, filial, pks, modo, assinatura_b64):
        termo = form.save(commit=False)
        termo.movimentado_por = self.request.user
        termo.filial = filial
        termo.save()

        is_mala = termo.tipo_uso == TermoDeResponsabilidade.TipoUso.MALA
        Model = MalaFerramentas if is_mala else Ferramenta
        itens = list(Model.objects.for_request(self.request)
                    .select_for_update().filter(pk__in=pks, filial=filial))

        if len(itens) != len(pks):
            raise ValidationError("Algum item não pertence à sua filial ou não existe.")
        indisponiveis = [str(i) for i in itens if i.status != Model.Status.DISPONIVEL]
        if indisponiveis:
            raise ValidationError(f"Indisponíveis: {', '.join(indisponiveis)}")

        hoje, prevista = timezone.localdate(), timezone.now() + timedelta(days=7)
        funcionario = termo.responsavel
        for obj in itens:
            kw = {'mala': obj} if is_mala else {'ferramenta': obj}
            info = itens[obj.pk]
            ItemTermo.objects.create(
                termo=termo, quantidade=info['quantidade'], unidade=info['unidade'],
                item=str(obj),  # descrição vem sempre do banco
                data_separacao=hoje, separado_por=termo.separado_por, **kw,
            )
            mov = Movimentacao(
                termo_responsabilidade=termo, funcionario=funcionario,
                retirado_por=funcionario.usuario or self.request.user,
                registrado_por=self.request.user,
                data_devolucao_prevista=prevista,
                condicoes_retirada=f"Retirada via Termo #{termo.pk}",
                filial=filial, **kw,
            )
            mov.save()
            obj.status = Model.Status.EM_USO
            obj.save(update_fields=['status'])
            Atividade.objects.create(
                tipo_atividade=Atividade.TipoAtividade.RETIRADA, usuario=self.request.user,
                descricao=f"Retirada por {funcionario} via Termo #{termo.pk}.",
                filial=filial, **kw,
            )

        if modo == 'local':
            termo.salvar_assinatura(assinatura_base64=assinatura_b64, ip=client_ip(self.request))
        else:
            termo.gerar_token_assinatura(usuario=self.request.user, horas_validade=48)
        return termo


class EnviarLinkAssinaturaView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, View):
    app_label_required = _APP
    permission_required = 'ferramentas.enviar_link_assinatura'
    

    def post(self, request, pk, *args, **kwargs):
        termo = get_object_or_404(TermoDeResponsabilidade.objects.for_request(request), pk=pk)

        if not termo.pode_ser_assinado():   
            messages.warning(request, "Este termo já está assinado.")
            return redirect('ferramentas:termo_detail', pk=termo.pk)

        # Gera (ou reaproveita) token válido
        ct = ContentType.objects.get_for_model(TermoDeResponsabilidade) 
        token_obj = _token_valido(termo) or termo.gerar_token_assinatura(
            usuario=request.user, horas_validade=48)

        if not token_obj or not token_obj.valido:
            token_obj = termo.gerar_token_assinatura(usuario=request.user, horas_validade=48)

        link = termo.get_link_assinatura(token_obj, request)
        canal = request.POST.get('canal')

        if canal == 'email':
            email_destino = (request.POST.get('email', '').strip()
                 or termo.responsavel.email_pessoal
                 or getattr(termo.responsavel.usuario, 'email', None))
            if not email_destino:
                messages.error(request, "Informe um e-mail válido para envio.")
                return redirect('ferramentas:termo_detail', pk=termo.pk)

            from django.core.mail import send_mail
            try:
                send_mail(
                    subject=f"Assinatura pendente — Termo de Responsabilidade #{termo.pk}",
                    message=(
                        f"Olá {termo.responsavel.nome_completo},\n\n"
                        f"Você possui um Termo de Responsabilidade pendente de assinatura.\n"
                        f"Acesse o link (válido por 48h) para assinar:\n\n{link}\n\n"
                        f"Contrato: {termo.contrato}\n\nCETEST"
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[email_destino],
                    fail_silently=False,
                )
                messages.success(request, f"Link enviado por e-mail para {email_destino}.")
            except Exception as e:
                logger.info("Link termo #%s enviado por %s para %s", termo.pk, request.user, email_destino)
                messages.error(request, "Erro ao enviar e-mail. Verifique as configurações de SMTP.")

            return redirect('ferramentas:termo_detail', pk=termo.pk)

        elif canal == 'whatsapp':
            import urllib.parse
            telefone_limpo = ''.join(filter(str.isdigit, request.POST.get('telefone', '')))
            if not telefone_limpo:
                messages.error(request, "Informe um telefone válido para envio via WhatsApp.")
                return redirect('ferramentas:termo_detail', pk=termo.pk)

            texto = (
                f"Olá {termo.responsavel.nome_completo}, você possui um Termo de "
                f"Responsabilidade (Contrato {termo.contrato}) pendente de assinatura. "
                f"Assine pelo link (válido 48h): {link}"
            )
            return redirect(f"https://wa.me/{telefone_limpo}?text={urllib.parse.quote(texto)}")

        messages.error(request, "Canal de envio inválido.")
        return redirect('ferramentas:termo_detail', pk=termo.pk)

    
class ReverterTermoView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, View):
    app_label_required = _APP
    permission_required = 'ferramentas.reverter_termo'

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        termo = get_object_or_404(
            TermoDeResponsabilidade.objects.for_request(request),
            pk=self.kwargs['pk']
        )

        if not termo.pode_reverter:
            messages.warning(request, "Este termo não pode ser revertido.")
            return redirect('ferramentas:termo_detail', pk=termo.pk)

        movs_ativas = termo.movimentacoes_geradas.filter(data_devolucao__isnull=True)

        for mov in termo.movimentacoes_geradas.select_for_update().filter(data_devolucao__isnull=True):
            item = mov.ferramenta or mov.mala
            if item:
                item = type(item).objects.select_for_update().get(pk=item.pk)
                if getattr(item.Status, 'EM_MANUTENCAO', None) != item.status:
                    item.status = item.Status.DISPONIVEL
                    item.save(update_fields=['status'])
            mov.data_devolucao = timezone.now()
            mov.recebido_por = request.user
            mov.condicoes_devolucao = f"Estorno automático do Termo #{termo.pk}."
            mov.save()
            Atividade.objects.create(
                ferramenta=mov.ferramenta, mala=mov.mala, filial=termo.filial,
                tipo_atividade=Atividade.TipoAtividade.DEVOLUCAO, usuario=request.user,
                descricao=f"Estorno do Termo #{termo.pk}.",
            )


        # Atualiza status do termo
        termo.status = TermoDeResponsabilidade.StatusTermo.ESTORNADO
        termo.save(update_fields=['status'])

        Atividade.objects.create(
            descricao=f"Termo #{termo.pk} estornado por {request.user.get_username()}.",
            tipo_atividade=Atividade.TipoAtividade.DEVOLUCAO,
            usuario=request.user,
            filial=termo.filial,
        )
        termo.revogar_tokens_assinatura()

        messages.success(request, f"Termo #{termo.pk} estornado. Itens devolvidos.")
        return redirect('ferramentas:termo_detail', pk=termo.pk)

class DownloadTermoPDFView(LoginRequiredMixin, AppPermissionMixin, ViewFilialScopedMixin, View):
    app_label_required = _APP
    permission_required = 'ferramentas.download_termo_pdf'

    def get(self, request, *args, **kwargs):
        termo = get_object_or_404(
            TermoDeResponsabilidade.objects.for_request(request)
            .select_related('responsavel').prefetch_related('itens'),
            pk=self.kwargs['pk'],
        )
        pdf_bytes = render_termo_pdf(termo, request)

        # Persiste uma única vez, só a versão final assinada (auditoria)
        if termo.data_assinatura and not termo.pdf_arquivo:
            try:
                termo.salvar_pdf(pdf_bytes)
            except Exception:
                logger.warning("Falha ao persistir PDF do termo #%s", termo.pk)

        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="termo_{termo.pk}.pdf"'
        resp['Cache-Control'] = 'no-store'
        return resp

    def _get_assinatura_base64(self, termo):
        """Converte a imagem de assinatura para base64 (compatível com storage local ou Cloudinary)."""
        if not termo.assinatura_imagem:
            return None
        try:
            # Storage remoto (Cloudinary) — melhor buscar via URL pública HTTPS
            if hasattr(termo.assinatura_imagem, 'url') and termo.assinatura_imagem.url.startswith('http'):
                resp = requests.get(termo.assinatura_imagem.url, timeout=10)
                resp.raise_for_status()
                dados = resp.content
            else:
                with termo.assinatura_imagem.open('rb') as f:
                    dados = f.read()
            return f"data:image/png;base64,{base64.b64encode(dados).decode()}"
        except Exception as e:
            logger.warning("Não foi possível ler a assinatura do termo #%s: %s", termo.pk, e)
            return None

    def _gerar_pdf(self, html_string, request):
        """Tenta WeasyPrint (lib), depois xhtml2pdf como fallback."""

        # ── Tentativa 1: WeasyPrint como biblioteca ──
        try:
            from weasyprint import HTML
            return HTML(
                string=html_string,
                base_url=request.build_absolute_uri('/')
            ).write_pdf()
        except (ImportError, OSError) as e:
            logger.warning("WeasyPrint indisponível (%s). Tentando xhtml2pdf...", e)

        # ── Tentativa 2: xhtml2pdf (sem dependência de GTK) ──
        try:
            from xhtml2pdf import pisa

            buffer = BytesIO()
            pisa_status = pisa.CreatePDF(html_string, dest=buffer)

            if pisa_status.err:
                raise RuntimeError(
                    f"xhtml2pdf retornou {pisa_status.err} erro(s) na geração."
                )

            return buffer.getvalue()
        except ImportError:
            raise RuntimeError(
                "Nenhum gerador de PDF disponível. "
                "Instale com: pip install xhtml2pdf"
            )


class DownloadTermosLoteView(LoginRequiredMixin, AppPermissionMixin, View):
    app_label_required = _APP
    permission_required = 'ferramentas.download_termo_pdf'
    MAX_LOTE = 50

    def post(self, request, *args, **kwargs):
        try:
            ids = [int(i) for i in request.POST.getlist('termo_ids')][:self.MAX_LOTE]
        except ValueError:
            ids = []
        if not ids:
            messages.warning(request, "Nenhum termo selecionado.")
            return redirect('ferramentas:termo_list')

        qs = (TermoDeResponsabilidade.objects.for_request(request)
              .filter(pk__in=ids).select_related('responsavel').prefetch_related('itens'))
        logo = get_logo_base64()

        buf = BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for termo in qs:
                try:
                    zf.writestr(f'termo_{termo.pk}.pdf', render_termo_pdf(termo, request, logo))
                except Exception:
                    logger.exception("Falha no PDF do termo #%s (lote)", termo.pk)

        buf.seek(0)
        resp = HttpResponse(buf, content_type='application/zip')
        resp['Content-Disposition'] = 'attachment; filename="termos_responsabilidade.zip"'
        resp['Cache-Control'] = 'no-store'
        return resp

    def _gerar_pdf(self, html_string, request):
        """Reutiliza a mesma lógica com fallback do DownloadTermoPDFView."""
        try:
            from weasyprint import HTML
            return HTML(
                string=html_string,
                base_url=request.build_absolute_uri('/')
            ).write_pdf()
        except (ImportError, OSError) as e:
            logger.warning("WeasyPrint indisponível (%s). Tentando xhtml2pdf...", e)

        try:
            from xhtml2pdf import pisa
            buffer = BytesIO()
            pisa_status = pisa.CreatePDF(html_string, dest=buffer)
            if pisa_status.err:
                raise RuntimeError(f"xhtml2pdf retornou {pisa_status.err} erro(s).")
            return buffer.getvalue()
        except ImportError:
            raise RuntimeError(
                "Nenhum gerador de PDF disponível. Instale com: pip install xhtml2pdf"
            )

    
