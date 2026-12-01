# dashboard/views.py

"""
Views do Dashboard — CBV com permissões granulares.
Toda lógica de queries está centralizada em dashboard.services.
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import render
from django.utils import timezone
from django.views.generic import TemplateView
from .registry import dashboards_permitidos, get_config_tv
from core.mixins import AppPermissionMixin

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.views.generic import FormView, View

from .forms import PreferenciaPainelTVForm
from .models import PreferenciaPainelTV
from .registry import dashboards_permitidos, get_config_tv

from .services import (
    get_metricas_geral,
    get_metricas_treinamentos,
    get_metricas_tarefas,
    get_metricas_epi,
    get_metricas_documentos,
    get_metricas_pgr,
    pgr_disponivel,
)
from .services import get_documentos_atualizados


# =====================================================================
# CONFIGURAÇÃO DO CARROSSEL TV
# =====================================================================

DASHBOARD_CYCLE = {
    'dashboard:dashboard_geral':        'dashboard:dashboard_treinamentos',
    'dashboard:dashboard_treinamentos': 'dashboard:dashboard_tarefas',
    'dashboard:dashboard_tarefas':      'dashboard:dashboard_epi',
    'dashboard:dashboard_epi':          'dashboard:dashboard_documentos',
    'dashboard:dashboard_documentos':   'dashboard:dashboard_pgr',
    'dashboard:dashboard_pgr':          'dashboard:dashboard_geral',
}

CYCLE_INTERVAL_MS = 15_000  # 15 segundos entre telas


# =====================================================================
# HELPERS PÚBLICOS (usados por outros apps)
# =====================================================================

def get_filial_ativa(user):
    """Retorna a filial ativa do usuário ou None.
    
    ⚠️ Função pública — importada por outros apps (ex: cliente.views).
    """
    return getattr(user, 'filial_ativa', None)


def render_erro_filial(request, mensagem=None):
    """
    Renderiza a página de erro de configuração.
    NUNCA redireciona — sempre renderiza (evita loops).
    
    ⚠️ Função pública — pode ser importada por outros apps.
    """
    messages.error(request, mensagem or "Nenhuma filial ativa definida para seu usuário.")
    return render(request, 'dashboard/erro_configuracao.html', {
        'title': 'Erro de Configuração',
    })


# =====================================================================
# BASE VIEW: LÓGICA COMUM DE TODOS OS DASHBOARDS
# =====================================================================

class BaseDashboardView(LoginRequiredMixin, AppPermissionMixin, TemplateView):
    """
    View base para todos os dashboards.
    
    Subclasses devem definir:
    - template_name: caminho do template
    - permission_required: permissão específica do dashboard
    - dashboard_url_name: nome da URL (ex: 'dashboard:dashboard_geral')
    - title: título da página
    - get_metricas(filial): método que retorna dict de métricas
    """
    app_label_required = 'dashboard'  # fallback — mas usamos permission_required específica
    dashboard_url_name = None
    title = None

    def get_metricas(self, filial):
        """Sobrescrever nas subclasses — retorna dict de métricas."""
        raise NotImplementedError(
            f"{self.__class__.__name__} deve implementar get_metricas(filial)."
        )


    def get_cycle_context(self):
        is_cycling = self.request.GET.get('cycle') == 'true'
        ctx = {
            'is_cycling': is_cycling,
            'current_dashboard': self.dashboard_url_name,
            'next_dashboard_url': None,
            'cycle_interval': 15_000,
            'cycle_total': 0,
            'cycle_posicao': 0,
        }
        if not is_cycling:
            return ctx

        seq, intervalo_ms = get_config_tv(self.request.user)
        urls = [d['url'] for d in seq]
        if not urls:
            return ctx
        idx = urls.index(self.dashboard_url_name) if self.dashboard_url_name in urls else -1
        ctx.update({
            'next_dashboard_url': urls[(idx + 1) % len(urls)],
            'cycle_interval': intervalo_ms,
            'cycle_total': len(urls),
            'cycle_posicao': idx + 1,
        })
        return ctx

    def dispatch(self, request, *args, **kwargs):
        """Verifica filial ativa ANTES de processar a view."""
        # ⚠️ LoginRequiredMixin + AppPermissionMixin já rodaram aqui
        # Mas só se o user estiver autenticado é que faz sentido checar filial
        if request.user.is_authenticated:
            self.filial = get_filial_ativa(request.user)
            if not self.filial:
                return render_erro_filial(request)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = self.get_title()
        context.update(self.get_metricas(self.filial))
        context.update(self.get_cycle_context())
        return context

    def get_title(self):
        return self.title or 'Dashboard'

class ModoTVIniciarView(LoginRequiredMixin, View):
    """Abre o primeiro painel selecionado já em modo carrossel."""
    def get(self, request):
        seq, _ = get_config_tv(request.user)
        if not seq:
            raise PermissionDenied('Nenhum painel disponível para o seu usuário.')
        return redirect(f"{reverse(seq[0]['url'])}?cycle=true")

class PreferenciaPainelTVView(LoginRequiredMixin, FormView):
    template_name = 'dashboard/preferencia_tv.html'
    form_class = PreferenciaPainelTVForm

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not dashboards_permitidos(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kw = super().get_form_kwargs()
        kw['user'] = self.request.user
        return kw

    def get_initial(self):
        pref = PreferenciaPainelTV.objects.filter(usuario=self.request.user).first()
        permitidos = [d['key'] for d in dashboards_permitidos(self.request.user)]
        return {
            'paineis': (pref.paineis if pref and pref.paineis else permitidos),
            'intervalo_segundos': pref.intervalo_segundos if pref else 15,
        }

    def form_valid(self, form):
        PreferenciaPainelTV.objects.update_or_create(
            usuario=self.request.user,
            defaults={
                'paineis': form.cleaned_data['paineis'],
                'intervalo_segundos': form.cleaned_data['intervalo_segundos'],
            },
        )
        messages.success(self.request, 'Preferências do Modo TV salvas.')
        if 'iniciar' in self.request.POST:
            return redirect('dashboard:modo_tv')
        return redirect('dashboard:preferencia_tv')

# =====================================================================
# VIEW: DASHBOARD GERAL
# =====================================================================

class DashboardGeralView(BaseDashboardView):
    template_name = 'dashboard/dashboard_geral.html'
    permission_required = 'dashboard.view_dashboard_geral'
    dashboard_url_name = 'dashboard:dashboard_geral'

    def get_title(self):
        return f'Visão Geral — {self.filial}'

    def get_metricas(self, filial):
        return get_metricas_geral(filial)


# =====================================================================
# VIEW: DASHBOARD TREINAMENTOS
# =====================================================================

class DashboardTreinamentosView(BaseDashboardView):
    template_name = 'dashboard/dashboard_treinamentos.html'
    permission_required = 'dashboard.view_dashboard_treinamentos'
    dashboard_url_name = 'dashboard:dashboard_treinamentos'
    title = 'Dashboard Treinamentos'
    

    def get_metricas(self, filial):
        return get_metricas_treinamentos(filial, dias_alerta=15)


# =====================================================================
# VIEW: DASHBOARD TAREFAS
# =====================================================================

class DashboardTarefasView(BaseDashboardView):
    template_name = 'dashboard/dashboard_tarefas.html'
    permission_required = 'dashboard.view_dashboard_tarefas'
    dashboard_url_name = 'dashboard:dashboard_tarefas'
    title = 'Dashboard Tarefas'

    def get_metricas(self, filial):
        return get_metricas_tarefas(filial)


# =====================================================================
# VIEW: DASHBOARD EPI
# =====================================================================

class DashboardEpiView(BaseDashboardView):
    template_name = 'dashboard/dashboard_epi.html'
    permission_required = 'dashboard.view_dashboard_epi'
    dashboard_url_name = 'dashboard:dashboard_epi'
    title = 'Dashboard EPI'

    def get_metricas(self, filial):
        return get_metricas_epi(filial)


# =====================================================================
# VIEW: DASHBOARD DOCUMENTOS
# =====================================================================

class DashboardDocumentosView(BaseDashboardView):
    template_name = 'dashboard/dashboard_documentos.html'
    permission_required = 'dashboard.view_dashboard_documentos'
    dashboard_url_name = 'dashboard:dashboard_documentos'
    title = 'Dashboard Documentos'

    def get_metricas(self, filial):
        return get_metricas_documentos(filial, dias_alerta=30)   # sem consulta duplicada


# =====================================================================
# VIEW: DASHBOARD PGR (comportamento especial)
# =====================================================================

class DashboardPgrView(BaseDashboardView):
    template_name = 'dashboard/dashboard_pgr.html'
    permission_required = 'dashboard.view_dashboard_pgr'
    dashboard_url_name = 'dashboard:dashboard_pgr'
    title = 'Dashboard PGR'

    def dispatch(self, request, *args, **kwargs):
        """PGR tem uma validação extra: o módulo precisa estar disponível."""
        if not pgr_disponivel():
            messages.error(request, "O módulo PGR não está disponível.")
            return render(request, 'dashboard/erro_configuracao.html', {
                'title': 'Erro de Configuração',
            })
        return super().dispatch(request, *args, **kwargs)

    def get_metricas(self, filial):
        return get_metricas_pgr(filial)


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['hoje'] = timezone.now().date()
        return context

