
# cliente/views.py

import logging

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import ObjectDoesNotExist
from django.db import models as db_models
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.generic import (
    CreateView, DeleteView, DetailView, ListView, UpdateView,
)

from core.decorators import app_permission_required
from core.mixins import AppPermissionMixin, FuncionarioRequiredMixin, ViewFilialScopedMixin
from core.utils import get_filial_ativa, usuario_ve_todas_filiais, write_cell
from documentos.models import Documento
from logradouro.models import Logradouro

from .forms import ClienteForm, ImportacaoMassaForm
from .models import Cliente
from .services.importacao_massa import gerar_planilha_modelo, processar_planilha

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger('audit')

_APP = 'cliente'


# ═══════════════════════════════════════════════════════════════════════════════
# REGRAS DE VISIBILIDADE (fonte única: usadas por CBVs e FBVs)
# ═══════════════════════════════════════════════════════════════════════════════

def usuario_pode_ver_todos_clientes(user):
    """
    True se o usuário enxerga todos os clientes da(s) filial(is) a que tem acesso:
    superuser, administrador (todas as filiais) ou permissão global.
    """
    return (
        user.is_superuser
        or usuario_ve_todas_filiais(user)
        or user.has_perm('cliente.view_all_cliente')
    )


def aplicar_visibilidade_cliente(user, queryset):
    """
    Camada 2: visibilidade por perfil.
    A restrição por filial (Camada 1) já deve ter sido aplicada ao queryset.
    """
    if usuario_pode_ver_todos_clientes(user):
        return queryset

    # Usuário comum → apenas o cliente onde o Funcionario dele está alocado
    funcionario = getattr(user, 'funcionario', None)
    if funcionario and funcionario.cliente_id:
        return queryset.filter(pk=funcionario.cliente_id)

    # Sem vínculo → nada
    return queryset.none()


# ═══════════════════════════════════════════════════════════════════════════════
# MIXINS
# ═══════════════════════════════════════════════════════════════════════════════

class ClienteVisibilityMixin:
    """
    Controla a visibilidade dos clientes conforme o perfil do usuário.

    A filial ativa vem de ViewFilialScopedMixin.get_filial_ativa(), que usa
    core.utils.get_filial_ativa() como fonte única de verdade.
    """

    def can_view_all(self):
        return usuario_pode_ver_todos_clientes(self.request.user)

    def apply_visibility(self, queryset):
        return aplicar_visibilidade_cliente(self.request.user, queryset)

    def get_filial_ativa_id(self):
        filial = self.get_filial_ativa()
        return filial.id if filial else None


class ClienteBaseMixin(
    ViewFilialScopedMixin, FuncionarioRequiredMixin, AppPermissionMixin,
    ClienteVisibilityMixin,
):
    """
    Mixin base para as CBVs de Cliente.

    MRO:
      1. ViewFilialScopedMixin    → get_queryset() filtrado por filial + get_filial_ativa()
      2. FuncionarioRequiredMixin → autenticação + vínculo com Funcionario
      3. AppPermissionMixin       → permissão do app 'cliente'
      4. ClienteVisibilityMixin   → apply_visibility() / can_view_all()
    """
    model = Cliente
    form_class = ClienteForm
    success_url = reverse_lazy('cliente:lista_clientes')
    app_label_required = _APP
    modulo_nome = 'Cliente'


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD
# ═══════════════════════════════════════════════════════════════════════════════

class ClienteListView(ClienteBaseMixin, ListView):
    permission_required = 'cliente.view_cliente'
    template_name = 'cliente/cliente_list.html'
    context_object_name = 'clientes'
    paginate_by = 10

    def has_permission(self):
        user = self.request.user
        return user.is_authenticated and (
            user.is_superuser
            or user.has_perm('cliente.view_cliente')
            or user.has_perm('cliente.view_all_cliente')
        )

    def dispatch(self, request, *args, **kwargs):
        """Bloqueia usuários sem Funcionario e sem permissão global."""
        if request.user.is_authenticated and not self.can_view_all():
            try:
                _ = request.user.funcionario
            except ObjectDoesNotExist:
                return render(request, 'cliente/acesso_negado.html', {
                    'titulo': 'Acesso Restrito',
                    'mensagem': (
                        'Sua conta não está vinculada a um registro de '
                        'funcionário, por isso não pode acessar o módulo '
                        'de Clientes.'
                    ),
                }, status=403)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        # Camada 1: filial (ViewFilialScopedMixin)
        queryset = super().get_queryset().select_related('logradouro')

        # Camada 2: visibilidade por perfil
        queryset = self.apply_visibility(queryset)

        # Camada 3: busca do usuário
        termo = self.request.GET.get('q', '').strip()
        if termo:
            queryset = queryset.filter(
                Q(nome__icontains=termo)
                | Q(razao_social__icontains=termo)
                | Q(cnpj__icontains=termo)
                | Q(contrato__icontains=termo)
            )

        return queryset.order_by('nome')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['termo_pesquisa'] = self.request.GET.get('q', '')
        context['filial_ativa'] = self.get_filial_ativa()
        context['can_view_all'] = self.can_view_all()

        if context.get('paginator'):
            context['total_clientes'] = context['paginator'].count
        else:
            context['total_clientes'] = self.object_list.count()

        return context


class ClienteCreateView(ClienteBaseMixin, SuccessMessageMixin, CreateView):
    permission_required = 'cliente.add_cliente'
    template_name = 'cliente/cliente_form.html'
    success_message = "✅ Cliente cadastrado com sucesso!"

    def form_valid(self, form):
        filial_ativa = self.get_filial_ativa()
        if not filial_ativa:
            messages.error(
                self.request,
                "Nenhuma filial selecionada. Escolha uma filial no menu superior."
            )
            return self.form_invalid(form)

        form.instance.filial = filial_ativa
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        return context


class ClienteUpdateView(ClienteBaseMixin, SuccessMessageMixin, UpdateView):
    permission_required = 'cliente.change_cliente'
    template_name = 'cliente/cliente_form.html'
    success_message = "🔄 Cliente atualizado com sucesso!"

    def get_queryset(self):
        """Só edita clientes que o usuário pode ver."""
        return self.apply_visibility(super().get_queryset())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        return context


class ClienteDeleteView(ClienteBaseMixin, DeleteView):
    permission_required = 'cliente.delete_cliente'
    template_name = 'cliente/cliente_confirm_delete.html'

    def get_queryset(self):
        """Só exclui clientes que o usuário pode ver."""
        return self.apply_visibility(super().get_queryset())

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        cliente_pk = self.object.pk
        nome_cliente = str(self.object)

        try:
            self.object.delete()
            audit_logger.warning(
                "DELETE_CLIENTE user_id=%s cliente_id=%s filial=%s ip=%s",
                request.user.pk, cliente_pk, self.get_filial_ativa_id(),
                request.META.get('REMOTE_ADDR', '-'),
            )
            messages.success(request, f'🗑️ Cliente "{nome_cliente}" excluído com sucesso!')
            return redirect(self.get_success_url())

        except db_models.ProtectedError:
            messages.error(
                request,
                "❌ Não foi possível excluir este cliente. "
                "Existem registros vinculados (funcionários, contratos, atas, etc.) "
                "que impedem a exclusão."
            )
            return redirect('cliente:lista_clientes')

        except Exception:
            logger.exception("Erro ao excluir cliente pk=%s", cliente_pk)
            messages.error(request, "❌ Erro inesperado ao excluir. Contate o suporte.")
            return redirect('cliente:lista_clientes')


class ClienteDetailView(ClienteBaseMixin, DetailView):
    permission_required = 'cliente.view_cliente'
    template_name = 'cliente/cliente_detail.html'
    context_object_name = 'cliente'

    def get_queryset(self):
        """Só mostra detalhes de clientes que o usuário pode ver."""
        return self.apply_visibility(super().get_queryset())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['arquivos_cliente'] = (
            self.object.documentos_cliente
            .filter(excluido_em__isnull=True)
            .exclude(status__in=[Documento.StatusChoices.RENOVADO,
                                 Documento.StatusChoices.ARQUIVADO])
            .order_by('data_vencimento')
        )
        context['filial_ativa'] = self.get_filial_ativa()
        return context


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTAÇÃO
# ═══════════════════════════════════════════════════════════════════════════════

class ExportarClientesExcelView(ClienteBaseMixin, ListView):
    """Exporta clientes para Excel respeitando filial + visibilidade."""
    permission_required = 'cliente.exportar_cliente'

    def get_queryset(self):
        qs = super().get_queryset().select_related('logradouro')
        return self.apply_visibility(qs).order_by('nome')

    def get(self, request, *args, **kwargs):
        clientes = self.get_queryset()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Clientes"

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(
            start_color="0d6efd", end_color="0d6efd", fill_type="solid"
        )

        headers = [
            "ID", "Nome Fantasia", "Razão Social", "CNPJ", "Contrato",
            "Data de Início", "Endereço", "Telefone", "Email", "Status",
        ]

        for col_num, header_title in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.value = header_title
            cell.font = header_font
            cell.fill = header_fill
            ws.column_dimensions[get_column_letter(col_num)].width = 25

        total_linhas = 0
        for row_num, cliente in enumerate(clientes, 2):
            valores = [
                cliente.pk,
                cliente.nome,
                cliente.razao_social,
                cliente.cnpj_formatado,
                cliente.contrato,
                cliente.data_de_inicio,
                str(cliente.logradouro) if cliente.logradouro else "-",
                cliente.telefone,
                cliente.email,
                "Ativo" if cliente.estatus else "Inativo",
            ]
            for col_num, valor in enumerate(valores, 1):
                write_cell(ws, row_num, col_num, valor)
            total_linhas += 1

        audit_logger.info(
            "EXPORT_CLIENTES user_id=%s filial=%s linhas=%s ip=%s",
            request.user.pk, self.get_filial_ativa_id(), total_linhas,
            request.META.get('REMOTE_ADDR', '-'),
        )

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="clientes.xlsx"'
        wb.save(response)
        return response


# ═══════════════════════════════════════════════════════════════════════════════
# VIEWS AJAX / AUTOCOMPLETE
# ═══════════════════════════════════════════════════════════════════════════════

@login_required
@app_permission_required(_APP)
def cliente_autocomplete_view(request):
    """
    Retorna clientes para o Select2 respeitando filial + visibilidade.
    GET /cliente/autocomplete/?term=termo
    """
    term = request.GET.get('term', '').strip()

    # Camada 1: filial (FilialManager)
    qs = Cliente.objects.for_request(request)

    # Camada 2: visibilidade por perfil
    qs = aplicar_visibilidade_cliente(request.user, qs)

    # Camada 3: busca
    if term:
        qs = qs.filter(
            Q(razao_social__icontains=term) | Q(nome__icontains=term)
        )

    clientes = qs.order_by('razao_social').values('id', 'razao_social')[:10]
    return JsonResponse(list(clientes), safe=False)


@login_required
def ajax_buscar_logradouros(request):
    if not (request.user.has_perm('cliente.add_cliente')
            or request.user.has_perm('cliente.change_cliente')):
        return JsonResponse([], safe=False, status=403)

    q = request.GET.get("q", "").strip()
    if len(q) < 2:
        return JsonResponse([], safe=False)

    qs = Logradouro.objects.for_request(request).filter(
        Q(endereco__icontains=q)
        | Q(bairro__icontains=q)
        | Q(cidade__icontains=q)
        | Q(cep__icontains=q)
    )[:20]

    results = [
        {
            "id": log.pk,
            "text": (
                f"{log.endereco}, {log.numero} - {log.bairro} - "
                f"{log.cidade}/{log.estado} - CEP: {log.cep}"
            ),
        }
        for log in qs
    ]
    return JsonResponse(results, safe=False)


# ═══════════════════════════════════════════════════════════════════════════════
# IMPORTAÇÃO EM MASSA
# ═══════════════════════════════════════════════════════════════════════════════

@login_required
@app_permission_required(_APP)
def download_modelo_view(request):
    """Gera e retorna a planilha modelo para download."""
    buffer = gerar_planilha_modelo()
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        'attachment; filename="modelo_importacao_clientes.xlsx"'
    )
    return response


@login_required
@app_permission_required(_APP)
def importacao_massa_view(request):
    """Upload e processamento da planilha de clientes."""
    if not request.user.has_perm('cliente.add_cliente'):
        messages.error(
            request,
            "Você não tem permissão para importar clientes em massa."
        )
        return redirect('cliente:lista_clientes')

    # Mesma fonte de verdade das CBVs (core.utils)
    filial = get_filial_ativa(request.user, request)

    if request.method == "POST":
        form = ImportacaoMassaForm(request.POST, request.FILES)
        if form.is_valid():
            if not filial and not request.user.is_superuser:
                messages.error(
                    request,
                    "Nenhuma filial selecionada. Escolha uma filial no menu superior."
                )
                return redirect(request.path)

            arquivo = form.cleaned_data["arquivo"]
            resultado = processar_planilha(arquivo, filial)
            audit_logger.info(
                "IMPORT_CLIENTES user_id=%s filial=%s total=%s ok=%s erros=%s ip=%s",
                request.user.pk, filial.pk if filial else None,
                resultado["total"], resultado["sucessos"], resultado["erros"],
                request.META.get("REMOTE_ADDR", "-"),
            )

            return render(
                request,
                "cliente/importacao_massa_resultado.html",
                {"resultado": resultado, "form": ImportacaoMassaForm()},
            )
    else:
        form = ImportacaoMassaForm()

    return render(request, "cliente/importacao_massa.html", {
        "form": form,
        "filial_ativa": filial,
    })

