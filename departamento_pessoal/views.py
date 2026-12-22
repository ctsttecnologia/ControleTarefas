
# departamento_pessoal/views.py
"""
Views do módulo Departamento Pessoal.

Camadas de acesso (todas as CBVs via DPBaseMixin):
    1. FuncionarioRequiredMixin → login + vínculo
    2. AppPermissionMixin       → permissão do app / da view
    3. DPVisibilityMixin        → perfil (próprio x filial)
    4. ViewFilialScopedMixin    → filial ativa (core.mixins.escopo_filial)
"""

import io
import logging
import mimetypes
import os
from datetime import timedelta
import urllib.request

import pandas as pd
from django.conf import settings
from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied, SuspiciousFileOperation, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Prefetch, Q
from django.db.models.functions import ExtractMonth, ExtractYear
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.generic import (
    CreateView, DeleteView, DetailView, FormView, ListView, TemplateView, UpdateView,
)
from django.views.generic.detail import SingleObjectMixin
from django_ratelimit.decorators import ratelimit
from docx import Document as PyDocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from openpyxl.styles import Alignment, Font, NamedStyle, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from weasyprint import HTML

from core.decorators import app_permission_required
from core.mixins import (
    AppPermissionMixin, FilialCreateMixin, FuncionarioRequiredMixin,
    ViewFilialScopedMixin, escopo_filial, get_object_filial,
)

from django.contrib.auth.mixins import LoginRequiredMixin
from django.utils.http import url_has_allowed_host_and_scheme
from core.utils import get_filial_ativa as resolver_filial_ativa, usuario_ve_todas_filiais
from seguranca_trabalho.models import Funcao

from .forms import (
    AdmissaoForm, CargoForm, DepartamentoForm, DocumentoForm, FuncionarioForm,
    ImportacaoMassaFuncionarioForm, TransferenciaContratoForm, UploadFuncionariosForm,
)
from .models import (
    AlocacaoContrato, Cargo, Cliente, Departamento, Documento, Funcionario, hash_documento,
)
from .services.contratos import trocar_contrato
from .services.importacao_massa import gerar_planilha_modelo, processar_planilha
from django.utils.cache import patch_vary_headers
from django.views import View
from django.views.decorators.cache import cache_control
from .models import Funcionario


audit = logging.getLogger('lgpd.auditoria')
logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════════
# CONSTANTES
# ═══════════════════════════════════════════════════════════════════════════════
_SEM_CACHE = object()

APP_LABEL = 'departamento_pessoal'
MODULO_NOME = 'Departamento Pessoal'
LIMITE_REGISTROS = 500

PERM_VIEW_ALL = f'{APP_LABEL}.view_all_departamento_pessoal'
PERM_VIEW_ALL_FUNC = f'{APP_LABEL}.view_all_funcionario'
PERM_VIEW_SALARIO = f'{APP_LABEL}.view_salario'
PERM_VIEW_ASO = f'{APP_LABEL}.view_aso'

COLUNAS_ESPERADAS = [
    'matricula', 'nome_completo', 'data_admissao', 'data_nascimento',
    'email_pessoal', 'telefone', 'salario', 'status', 'sexo',
    'nome_cargo', 'cbo', 'nome_funcao', 'nome_departamento', 'nome_filial', 'nome_cliente',
]
MODOS_DUPLICIDADE = ('atualizar', 'pular')

_FORMULA_PREFIXOS = ('=', '+', '-', '@', '\t', '\r')
XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'

# Tipos que podem abrir no navegador. SVG/HTML nunca: sempre download.
_INLINE_SEGURO = {'application/pdf', 'image/jpeg', 'image/png', 'image/webp', 'image/gif'}
_FOTO_MIMES = {'image/jpeg', 'image/png', 'image/webp'}


# ═══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def _celula_segura(valor):
    """Neutraliza injeção de fórmula (CSV/Excel injection)."""
    if isinstance(valor, str) and valor.startswith(_FORMULA_PREFIXOS):
        return "'" + valor
    return valor


def _tem_campo(model, nome):
    return any(f.name == nome for f in model._meta.get_fields())


def _pode_ver_salario(user):
    return bool(user.is_authenticated and (user.is_superuser or user.has_perm(PERM_VIEW_SALARIO)))


def _pode_ver_aso(user):
    return bool(user.is_authenticated and (user.is_superuser or user.has_perm(PERM_VIEW_ASO)))


def _filtrar_aso(qs, user, campo_usuario='funcionario__usuario'):
    """ASO (dado de saúde – LGPD art. 11): só o titular ou quem tem view_aso."""
    if _pode_ver_aso(user):
        return qs
    return qs.exclude(Q(tipo_documento='ASO') & ~Q(**{campo_usuario: user}))


def _arquivo_response(conteudo, content_type, filename):
    response = HttpResponse(conteudo, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'no-store, private'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _url_fetcher_seguro(request):
    """WeasyPrint: só data: URIs e arquivos estáticos locais (bloqueia SSRF)."""
    static_base = request.build_absolute_uri(settings.STATIC_URL)
    static_root = os.path.realpath(settings.STATIC_ROOT) if settings.STATIC_ROOT else None

    def fetch(url, *args, **kwargs):
        # data: URI — decodificado pelo próprio urllib (sem rede)
        if url.startswith('data:'):
            with urllib.request.urlopen(url) as resp:  # noqa: S310 (somente data:)
                return {
                    'string': resp.read(),
                    'mime_type': resp.headers.get_content_type(),
                }

        if url.startswith(static_base):
            rel = url[len(static_base):].split('?', 1)[0].split('#', 1)[0]
            try:
                caminho = finders.find(rel)
            except SuspiciousFileOperation:
                caminho = None
            if not caminho and static_root:
                candidato = os.path.realpath(os.path.join(static_root, rel))
                if candidato.startswith(static_root + os.sep) and os.path.isfile(candidato):
                    caminho = candidato
            if caminho:
                with open(caminho, 'rb') as fh:
                    return {
                        'string': fh.read(),
                        'mime_type': mimetypes.guess_type(caminho)[0] or 'application/octet-stream',
                        'filename': os.path.basename(caminho),
                    }

        logger.warning('WeasyPrint: URL bloqueada (%s)', url[:200])
        raise ValueError('URL bloqueada')

    return fetch



class ImportacaoError(Exception):
    def __init__(self, message, column_name=None):
        self.message = message
        self.column_name = column_name
        super().__init__(message)

    def __str__(self):
        return f"Coluna '{self.column_name}': {self.message}" if self.column_name else self.message


# ═══════════════════════════════════════════════════════════════════════════════
# MIXINS
# ═══════════════════════════════════════════════════════════════════════════════

class FilialAtivaMixin:
    """Filial ativa com cache por request (fallback: filial do vínculo)."""

    def get_filial_ativa(self, request=None):
        cache = getattr(self, '_filial_ativa_cache', _SEM_CACHE)
        if cache is not _SEM_CACHE:
            return cache
        request = request or self.request
        user = request.user
        filial = None
        if user.is_authenticated:
            filial = resolver_filial_ativa(user, request)
            if filial is None:
                funcionario = getattr(user, 'funcionario', None)
                filial = getattr(funcionario, 'filial', None)
        self._filial_ativa_cache = filial
        return filial

    def filter_queryset_by_filial(self, queryset, filial_field='filial'):
        return escopo_filial(queryset, self.request, filial_field)


class DPVisibilityMixin(FilialAtivaMixin):
    """Superuser/view_all → tudo da filial; comum → só o próprio; sem vínculo → nada."""

    view_all_permissions = (PERM_VIEW_ALL,)

    def pode_ver_tudo(self):
        user = self.request.user
        if not user.is_authenticated:
            return False
        return user.is_superuser or any(user.has_perm(p) for p in self.view_all_permissions)

    def apply_visibility(self, queryset, funcionario_field=None):
        if self.pode_ver_tudo():
            return queryset
        funcionario = getattr(self.request.user, 'funcionario', None)
        if not funcionario:
            return queryset.none()
        if funcionario_field:
            return queryset.filter(**{funcionario_field: funcionario})
        if queryset.model is Funcionario:
            return queryset.filter(pk=funcionario.pk)
        return queryset  # auxiliares (Cargo, Departamento): filial já aplicada

    def funcionarios_escopo(self):
        """Funcionários acessíveis: filial ativa + perfil. Fonte única."""
        qs = escopo_filial(Funcionario.objects.all(), self.request)
        return self.apply_visibility(qs)


class DPBaseMixin(
    FuncionarioRequiredMixin,
    AppPermissionMixin,
    DPVisibilityMixin,
    ViewFilialScopedMixin,
):
    app_label_required = APP_LABEL
    modulo_nome = MODULO_NOME
    raise_exception = False


class RequerVisaoFilialMixin:
    """Exige poder ver a filial inteira (exportação, painel, histórico)."""

    def has_permission(self):
        return super().has_permission() and self.pode_ver_tudo()


class RequestFormKwargsMixin:
    """Injeta o request no form (escopo de filial + permissão de salário)."""

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'request': self.request}


# ═══════════════════════════════════════════════════════════════════════════════
# UPLOAD LEGADO
# ═══════════════════════════════════════════════════════════════════════════════

@method_decorator(never_cache, name='dispatch')
class UploadFuncionariosView(DPBaseMixin, RequerVisaoFilialMixin, View):
    permission_required = f'{APP_LABEL}.add_funcionario'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)
    form_class = UploadFuncionariosForm
    template_name = 'departamento_pessoal/upload_funcionarios.html'

    def _render(self, form):
        return render(self.request, self.template_name, {
            'form': form, 'filial_ativa': self.get_filial_ativa(),
        })

    def get(self, request, *args, **kwargs):
        return self._render(self.form_class())

    @method_decorator(ratelimit(key='user', rate='5/h', method='POST', block=True))
    def post(self, request, *args, **kwargs):
        form = self.form_class(request.POST, request.FILES)
        if not form.is_valid():
            return self._render(form)

        filial = resolver_filial_ativa(request.user, request)
        if filial is None:
            messages.error(request, 'Selecione uma filial ativa antes de importar.')
            return self._render(form)

        try:
            df = self._ler_e_validar_planilha(form.cleaned_data['arquivo'])
        except ValueError as e:
            messages.error(request, str(e))
            return self._render(form)

        modo = request.POST.get('duplicidade')
        if modo not in MODOS_DUPLICIDADE:
            modo = 'atualizar'

        self._pode_salario = _pode_ver_salario(request.user)
        sucessos, erros = self._processar_dataframe(df, filial, modo)

        if erros:
            # Sessão guarda só linha/matrícula/erro — nunca a linha completa (PII)
            request.session['upload_erros'] = erros
            messages.error(request, f'A importação falhou: {len(erros)} erro(s). '
                                    'Nenhum funcionário foi salvo. Baixe o relatório.')
        else:
            messages.success(request, f'Importação concluída! {sucessos} funcionário(s).')
        audit.info('IMPORT_LEGADO user=%s filial=%s ok=%s erros=%s',
                   request.user.pk, filial.pk, sucessos, len(erros))
        return redirect('departamento_pessoal:upload_funcionarios')

    def _ler_e_validar_planilha(self, arquivo):
        nome = arquivo.name.lower()
        try:
            if nome.endswith('.csv'):
                conteudo = arquivo.read()
                for encoding in ('utf-8', 'latin-1', 'cp1252'):
                    try:
                        df = pd.read_csv(io.BytesIO(conteudo), dtype=str, encoding=encoding,
                                         sep=None, engine='python').fillna('')
                        break
                    except (UnicodeDecodeError, pd.errors.ParserError):
                        continue
                else:
                    raise ValueError('Não foi possível ler o CSV (use UTF-8).')
            elif nome.endswith('.xlsx'):
                df = pd.read_excel(arquivo, dtype=str).fillna('')
            else:
                raise ValueError('Formato não suportado. Use .xlsx ou .csv')
        except ValueError:
            raise
        except Exception:
            logger.exception('Erro ao ler planilha de upload')
            raise ValueError('Erro ao ler o arquivo. Verifique o formato.')

        df.columns = df.columns.str.strip().str.lower().str.replace(' ', '_')
        faltantes = set(COLUNAS_ESPERADAS) - set(df.columns)
        if faltantes:
            raise ValueError(f"Colunas obrigatórias ausentes: {', '.join(sorted(faltantes))}")

        df = df.loc[~(df == '').all(axis=1)]
        if df.empty:
            raise ValueError('A planilha está vazia.')
        if len(df) > LIMITE_REGISTROS:
            raise ValueError(f'Limite de {LIMITE_REGISTROS} registros excedido.')
        return df

    def _processar_dataframe(self, df, filial, modo):
        erros, sucessos = [], 0
        try:
            with transaction.atomic():
                for index, row in df.iterrows():
                    linha = index + 2
                    matricula = _celula_segura(str(row.get('matricula', '')).strip())
                    try:
                        self._processar_linha(row, filial, modo)
                        sucessos += 1
                    except ImportacaoError as e:
                        erros.append({'Linha': linha, 'Matrícula': matricula, 'Erro': str(e)})
                    except Exception as e:
                        logger.exception('Erro inesperado no upload (linha %s)', linha)
                        erros.append({'Linha': linha, 'Matrícula': matricula,
                                      'Erro': f'Erro inesperado ({type(e).__name__})'})
                if erros:
                    raise IntegrityError('rollback')
        except IntegrityError:
            return 0, erros
        return sucessos, erros

    def _processar_linha(self, row, filial, modo):
        get = lambda c: str(row.get(c, '')).strip()

        matricula = get('matricula')
        if not matricula:
            raise ImportacaoError('Este campo é obrigatório.', 'matricula')
        nome_completo = get('nome_completo')
        if not nome_completo:
            raise ImportacaoError('Este campo é obrigatório.', 'nome_completo')

        # Filial: sempre a ativa; planilha só pode confirmá-la
        nome_filial = get('nome_filial')
        if nome_filial and nome_filial.lower() != filial.nome.lower():
            raise ImportacaoError('Filial diferente da filial ativa.', 'nome_filial')

        # Matrícula de outra filial: bloqueia sem revelar dados
        if Funcionario._base_manager.filter(matricula=matricula).exclude(filial=filial).exists():
            raise ImportacaoError('Matrícula inválida para esta filial.', 'matricula')

        if modo == 'pular' and Funcionario._base_manager.filter(
                matricula=matricula, filial=filial).exists():
            raise ImportacaoError('Matrícula já existe. Linha pulada.', 'matricula')

        data_admissao = self._parse_data(get('data_admissao'), 'data_admissao', True)
        data_nascimento = self._parse_data(get('data_nascimento'), 'data_nascimento', False)

        nome_cargo = get('nome_cargo')
        if not nome_cargo:
            raise ImportacaoError('Este campo é obrigatório.', 'nome_cargo')
        cargo, _ = Cargo.objects.get_or_create(
            nome__iexact=nome_cargo, filial=filial,
            defaults={'nome': nome_cargo.title(), 'filial': filial, 'cbo': get('cbo')},
        )

        funcao = None
        if (nome_funcao := get('nome_funcao')):
            funcao, _ = Funcao.objects.get_or_create(
                nome__iexact=nome_funcao, filial=filial,
                defaults={'nome': nome_funcao.title(), 'filial': filial},
            )

        nome_dpto = get('nome_departamento')
        if not nome_dpto:
            raise ImportacaoError('Este campo é obrigatório.', 'nome_departamento')
        departamento, _ = Departamento.objects.get_or_create(
            nome__iexact=nome_dpto, filial=filial,
            defaults={'nome': nome_dpto.title(), 'filial': filial},
        )

        cliente = None
        if (nome_cliente := get('nome_cliente')):
            qs = Cliente.objects.filter(nome__iexact=nome_cliente)
            if _tem_campo(Cliente, 'filial'):
                qs = qs.filter(filial=filial)
            cliente = qs.first()
            if cliente is None:
                raise ImportacaoError('Cliente não encontrado nesta filial.', 'nome_cliente')

        status = get('status').upper()
        if status not in Funcionario.Status.values:
            raise ImportacaoError(
                f"Inválido. Opções: {', '.join(Funcionario.Status.values)}",
        )
        sexo = get('sexo').upper() or None
        if sexo and sexo not in dict(Funcionario.SEXO_CHOICES):
            raise ImportacaoError(
                f"Inválido. Opções: {', '.join(dict(Funcionario.SEXO_CHOICES))}", 'sexo')

        email = (get('email_pessoal') or '').lower() or None
        if email and Funcionario._base_manager.filter(email_pessoal__iexact=email) \
                .exclude(matricula=matricula, filial=filial).exists():
            raise ImportacaoError('E-mail inválido para esta filial.', 'email_pessoal')

        defaults = {
            'nome_completo': nome_completo.upper(),
            'data_admissao': data_admissao.date(),
            'data_nascimento': data_nascimento.date() if data_nascimento is not None else None,
            'cargo': cargo, 'funcao': funcao, 'departamento': departamento,
            'cliente': cliente, 'status': status,
            'email_pessoal': email, 'telefone': get('telefone'), 'sexo': sexo,
        }

        # Salário: só com permissão e só se informado (célula vazia não zera)
        if self._pode_salario and (salario_str := get('salario')):
            try:
                defaults['salario'] = float(salario_str.replace('.', '').replace(',', '.')
                                            if ',' in salario_str else salario_str)
            except ValueError:
                raise ImportacaoError('Valor numérico inválido.', 'salario')
            if defaults['salario'] < 0:
                raise ImportacaoError('Valor não pode ser negativo.', 'salario')

        Funcionario.objects.update_or_create(matricula=matricula, filial=filial, defaults=defaults)

    @staticmethod
    def _parse_data(valor, campo, obrigatorio):
        if not valor:
            if obrigatorio:
                raise ImportacaoError('Este campo é obrigatório.', campo)
            return None
        data = pd.to_datetime(valor, dayfirst=True, errors='coerce')
        if pd.isna(data):
            raise ImportacaoError('Formato inválido. Use DD-MM-AAAA.', campo)
        return data


@never_cache
@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', block=True)
def baixar_modelo_funcionarios(request):
    df = pd.DataFrame(columns=COLUNAS_ESPERADAS)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Funcionarios')
        wb, ws = writer.book, writer.sheets['Funcionarios']
        wb.add_named_style(NamedStyle(name='text_style', number_format='@'))

        for col, titulo in enumerate(df.columns, 1):
            cell = ws.cell(row=1, column=col)
            cell.font = Font(bold=True, color='FFFFFF', name='Calibri')
            cell.fill = PatternFill(start_color='4F81BD', end_color='4F81BD', fill_type='solid')
            cell.alignment = Alignment(horizontal='center', vertical='center')
            if 'data_' in titulo:
                for r in range(2, 5000):
                    ws.cell(row=r, column=col).style = 'text_style'
            ws.column_dimensions[cell.column_letter].width = len(titulo) + 5

        for choices, ref in ((Funcionario.Status.choices, 'H2:H1048576'),
                             (Funcionario.SEXO_CHOICES, 'I2:I1048576')):
            dv = DataValidation(type='list', allow_blank=True,
                                formula1=f'"{",".join(c[0] for c in choices)}"')
            dv.add(ref)
            ws.add_data_validation(dv)
        ws.freeze_panes = 'A2'

    return _arquivo_response(output.getvalue(), XLSX_MIME, 'modelo_importacao_funcionarios.xlsx')


@never_cache
@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', block=True)
def baixar_relatorio_erros(request):
    erros = request.session.pop('upload_erros', [])
    if not erros:
        messages.warning(request, 'Não há relatório de erros para baixar.')
        return redirect('departamento_pessoal:upload_funcionarios')

    df = pd.DataFrame(erros).map(_celula_segura)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Erros')
    return _arquivo_response(output.getvalue(), XLSX_MIME, 'relatorio_erros_importacao.xlsx')


# ═══════════════════════════════════════════════════════════════════════════════
# FUNCIONÁRIOS
# ═══════════════════════════════════════════════════════════════════════════════

class FuncionarioListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_funcionario'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)
    model = Funcionario
    template_name = 'departamento_pessoal/lista_funcionarios.html'
    context_object_name = 'funcionarios'
    paginate_by = 15

    def has_permission(self):
        u = self.request.user
        return u.is_authenticated and (
            u.is_superuser or u.has_perm(self.permission_required) or self.pode_ver_tudo()
        )

    def _base_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def get_queryset(self):
        qs = self._base_queryset().select_related('cargo', 'departamento', 'cliente')
        p = self.request.GET

        if (q := p.get('q', '').strip()[:100]):
            qs = qs.filter(Q(nome_completo__icontains=q) | Q(matricula__icontains=q) |
                           Q(cargo__nome__icontains=q) | Q(cliente__contrato__icontains=q))
        if (nome := p.get('nome', '').strip()[:100]):
            qs = qs.filter(nome_completo__icontains=nome)
        if (contrato := p.get('contrato', '').strip()[:100]):
            qs = qs.filter(cliente__contrato=contrato)
        if (cargo := p.get('cargo', '').strip()).isdigit():
            qs = qs.filter(cargo_id=int(cargo))
        return qs.order_by('nome_completo')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        g = self.request.GET
        base = self._base_queryset()
        ctx.update({
            'filial_ativa': self.get_filial_ativa(),
            'can_view_all': self.pode_ver_tudo(),
            'current_q': g.get('q', ''),
            'filtro_nome': g.get('nome', ''),
            'filtro_contrato': g.get('contrato', ''),
            'filtro_cargo': g.get('cargo', ''),
            'cargos_disponiveis': Cargo.objects.filter(
                id__in=base.values_list('cargo_id', flat=True)).order_by('nome'),
            'contratos_disponiveis': base.exclude(cliente__contrato__isnull=True)
                .exclude(cliente__contrato='')
                .values_list('cliente__contrato', flat=True).distinct().order_by('cliente__contrato'),
        })
        params = g.copy()
        params.pop('page', None)
        ctx['query_string'] = params.urlencode()
        return ctx


class FuncionarioCreateView(DPBaseMixin, RequestFormKwargsMixin, FilialCreateMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_funcionario'
    model = Funcionario
    form_class = FuncionarioForm
    template_name = 'departamento_pessoal/funcionario_form.html'
    extra_context = {'titulo_pagina': 'Cadastrar Novo Funcionário'}

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        # Alocação inicial é criada pelo Funcionario.save() — não chamar o service aqui
        inst = form.instance
        inst._usuario_alocacao = self.request.user
        inst._data_alocacao = form.cleaned_data.get('data_alteracao_contrato')
        inst._obs_alocacao = form.cleaned_data.get('observacao_contrato') or ''
        response = super().form_valid(form)
        messages.success(self.request, '✅ Funcionário cadastrado com sucesso!')
        return response


class FuncionarioDetailView(DPBaseMixin, DetailView):
    permission_required = f'{APP_LABEL}.view_detalhe_funcionario'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)
    model = Funcionario
    template_name = 'departamento_pessoal/detalhe_funcionario.html'
    context_object_name = 'funcionario'

    def has_permission(self):
        u = self.request.user
        return u.is_authenticated and (
            u.is_superuser or u.has_perm(self.permission_required) or self.pode_ver_tudo()
        )

    def get(self, request, *args, **kwargs):
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            messages.warning(request, 'Funcionário não encontrado ou fora do seu escopo.')
            return redirect('departamento_pessoal:lista_funcionarios')

    def get_queryset(self):
        docs = _filtrar_aso(Documento.objects.all(), self.request.user)
        qs = super().get_queryset().select_related(
            'usuario', 'cargo', 'departamento', 'funcao', 'cliente', 'filial',
        ).prefetch_related(
            Prefetch('alocacoes', queryset=AlocacaoContrato.objects
                     .select_related('cliente', 'registrado_por')
                     .order_by('-data_inicio', '-criado_em')),
            Prefetch('documentos_dp', queryset=docs),
        )
        return self.apply_visibility(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['filial_ativa'] = self.get_filial_ativa()
        ctx['pode_ver_salario'] = _pode_ver_salario(self.request.user)
        ctx['pode_ver_aso'] = _pode_ver_aso(self.request.user)
        ctx['alocacoes'] = self.object.alocacoes.all()
        ctx['transferencias'] = self.object.transferencias.select_related(
            'contrato_origem', 'contrato_destino', 'registrado_por')
        return ctx


class FuncionarioUpdateView(DPBaseMixin, RequestFormKwargsMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    model = Funcionario
    form_class = FuncionarioForm
    template_name = 'departamento_pessoal/funcionario_form.html'
    success_message = '🔄 Dados do funcionário atualizados com sucesso!'

    def get_queryset(self):
        qs = super().get_queryset().select_related(
            'usuario', 'cargo', 'departamento', 'funcao', 'cliente')
        return self.apply_visibility(qs)

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario', kwargs={'pk': self.object.pk})

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo_pagina'] = f'Editar: {self.object.nome_completo}'
        ctx['filial_ativa'] = self.get_filial_ativa()
        return ctx

    @transaction.atomic
    def form_valid(self, form):
        cliente_antigo_id = Funcionario._base_manager.filter(pk=self.object.pk) \
            .values_list('cliente_id', flat=True).first()
        novo_cliente = form.cleaned_data.get('cliente')
        mudou = (novo_cliente.pk if novo_cliente else None) != cliente_antigo_id

        # Salva sem trocar o cliente: o service é a fonte única da troca
        if mudou:
            form.instance.cliente_id = cliente_antigo_id
        response = super().form_valid(form)

        if mudou:
            try:
                trocar_contrato(
                    self.object, novo_cliente, usuario=self.request.user,
                    data_inicio=form.cleaned_data.get('data_alteracao_contrato'),
                    observacao=form.cleaned_data.get('observacao_contrato')
                               or 'Alterado via edição do cadastro',
                )
            except ValidationError as e:
                transaction.set_rollback(True)
                form.add_error('data_alteracao_contrato', e.messages[0])
                return self.form_invalid(form)
        return response


class FuncionarioDeleteView(DPBaseMixin, DeleteView):
    permission_required = f'{APP_LABEL}.delete_funcionario'
    model = Funcionario
    template_name = 'departamento_pessoal/confirm_delete.html'
    context_object_name = 'funcionario'
    success_url = reverse_lazy('departamento_pessoal:lista_funcionarios')

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def form_valid(self, form):
        funcionario = self.object
        if self.request.POST.get('action') == 'inativar':
            funcionario.status = 'INATIVO'
            campos = ['status']
            if not funcionario.data_demissao:
                funcionario.data_demissao = timezone.localdate()
                campos.append('data_demissao')
            funcionario.save(update_fields=campos)
            audit.info('INATIVAR user=%s Funcionario:%s', self.request.user.pk, funcionario.pk)
            messages.warning(self.request, f"⚠️ '{funcionario.nome_completo}' foi INATIVADO.")
            return redirect(self.success_url)

        nome, pk = funcionario.nome_completo, funcionario.pk
        response = super().form_valid(form)
        audit.info('EXCLUIR user=%s Funcionario:%s', self.request.user.pk, pk)
        messages.error(self.request, f"🗑️ '{nome}' foi EXCLUÍDO PERMANENTEMENTE.")
        return response


class TransferirContratoView(DPBaseMixin, FormView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    form_class = TransferenciaContratoForm
    template_name = 'departamento_pessoal/transferir_contrato.html'

    @property
    def funcionario(self):
        # Resolvido só após login/permissão (não no dispatch)
        if not hasattr(self, '_funcionario'):
            self._funcionario = get_object_or_404(
                self.funcionarios_escopo().select_related('cliente'), pk=self.kwargs['pk'])
        return self._funcionario

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(),
                'request': self.request, 'funcionario': self.funcionario}

    def get_context_data(self, **kwargs):
        return super().get_context_data(funcionario=self.funcionario, **kwargs)

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario',
                       kwargs={'pk': self.funcionario.pk}) + '#contratos-pane'

    @transaction.atomic
    def form_valid(self, form):
        destino = form.cleaned_data['cliente']  # "mesmo contrato" já validado no form
        try:
            trocar_contrato(
                self.funcionario, destino, usuario=self.request.user,
                data_inicio=form.cleaned_data['data_inicio'],
                observacao=form.cleaned_data.get('observacao') or '',
            )
        except ValidationError as e:
            transaction.set_rollback(True)
            form.add_error('data_inicio', e.messages[0])
            return self.form_invalid(form)

        messages.success(self.request, 'Transferência registrada com sucesso.')
        return redirect(self.get_success_url())


class FuncionarioAdmissaoView(DPBaseMixin, RequestFormKwargsMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    model = Funcionario
    form_class = AdmissaoForm
    template_name = 'departamento_pessoal/admissao_form.html'

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def get_success_message(self, cleaned_data):
        return f"✅ Dados de admissão de '{self.object.nome_completo}' salvos com sucesso!"

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario', kwargs={'pk': self.object.pk})

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        prefixo = 'Editar Admissão de' if self.object.data_admissao else 'Registrar Admissão para'
        ctx['titulo_pagina'] = f'{prefixo} {self.object.nome_completo}'
        ctx['filial_ativa'] = self.get_filial_ativa()
        return ctx


class FuncionarioHistoricoView(DPBaseMixin, RequerVisaoFilialMixin, DetailView):
    permission_required = PERM_VIEW_ALL
    model = Funcionario
    template_name = 'departamento_pessoal/historico_funcionario.html'

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['historico'] = self.object.history.select_related('history_user')
        ctx['pode_ver_salario'] = _pode_ver_salario(self.request.user)
        return ctx


# ═══════════════════════════════════════════════════════════════════════════════
# DEPARTAMENTOS / CARGOS
# ═══════════════════════════════════════════════════════════════════════════════

class DepartamentoListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_departamento'
    model = Departamento
    template_name = 'departamento_pessoal/lista_departamento.html'
    context_object_name = 'departamentos'

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset().filter(ativo=True)).order_by('nome')


class DepartamentoCreateView(DPBaseMixin, FilialCreateMixin, SuccessMessageMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_departamento'
    model = Departamento
    form_class = DepartamentoForm
    template_name = 'departamento_pessoal/departamento_form.html'
    success_url = reverse_lazy('departamento_pessoal:lista_departamento')
    success_message = '✅ Departamento criado com sucesso!'
    extra_context = {'titulo_pagina': 'Novo Departamento'}


class DepartamentoUpdateView(DPBaseMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_departamento'
    model = Departamento
    form_class = DepartamentoForm
    template_name = 'departamento_pessoal/departamento_form.html'
    success_url = reverse_lazy('departamento_pessoal:lista_departamento')
    success_message = '🔄 Departamento atualizado com sucesso!'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo_pagina'] = f'Editar Departamento: {self.object.nome}'
        return ctx


class CargoListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_cargo'
    model = Cargo
    template_name = 'departamento_pessoal/lista_cargo.html'
    context_object_name = 'cargos'
    paginate_by = 20

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset().filter(ativo=True)).order_by('nome')


class CargoCreateView(DPBaseMixin, FilialCreateMixin, SuccessMessageMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_cargo'
    model = Cargo
    form_class = CargoForm
    template_name = 'departamento_pessoal/cargo_form.html'
    success_url = reverse_lazy('departamento_pessoal:lista_cargo')
    success_message = '✅ Cargo criado com sucesso!'
    extra_context = {'titulo_pagina': 'Novo Cargo'}


class CargoUpdateView(DPBaseMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_cargo'
    model = Cargo
    form_class = CargoForm
    template_name = 'departamento_pessoal/cargo_form.html'
    success_url = reverse_lazy('departamento_pessoal:lista_cargo')
    success_message = '🔄 Cargo atualizado com sucesso!'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo_pagina'] = f'Editar Cargo: {self.object.nome}'
        return ctx


# ═══════════════════════════════════════════════════════════════════════════════
# DOCUMENTOS
# ═══════════════════════════════════════════════════════════════════════════════

class DocumentoScopeMixin:
    """Documento: filial via funcionário + perfil + restrição de ASO."""
    model = Documento
    filial_field = 'funcionario__filial'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)

    def get_queryset(self):
        qs = super().get_queryset().select_related('funcionario', 'funcionario__cargo')
        qs = self.apply_visibility(qs, funcionario_field='funcionario')
        return _filtrar_aso(qs, self.request.user)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'funcionarios_qs': self.funcionarios_escopo()}

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario',
                       kwargs={'pk': self.object.funcionario_id})


class DocumentoListView(DocumentoScopeMixin, DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_documento'
    template_name = 'departamento_pessoal/lista_documentos.html'
    context_object_name = 'documentos'
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset()
        tipo = self.request.GET.get('tipo', '')
        if tipo in dict(Documento.TIPO_CHOICES):
            qs = qs.filter(tipo_documento=tipo)
        if (q := self.request.GET.get('q', '').strip()[:100]):
            qs = qs.filter(Q(funcionario__nome_completo__icontains=q) |
                           Q(numero_hash=hash_documento(q)))
        return qs.order_by('funcionario__nome_completo', 'tipo_documento')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        tipos = Documento.TIPO_CHOICES
        if not _pode_ver_aso(self.request.user):
            tipos = [t for t in tipos if t[0] != 'ASO']
        ctx.update({
            'tipos_documento': tipos,
            'filial_ativa': self.get_filial_ativa(),
            'current_q': self.request.GET.get('q', ''),
            'current_tipo': self.request.GET.get('tipo', ''),
        })
        return ctx


class DocumentoCreateView(DocumentoScopeMixin, DPBaseMixin, FilialCreateMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_documento'
    form_class = DocumentoForm
    template_name = 'departamento_pessoal/documento_form.html'

    def _funcionario_alvo(self):
        if not hasattr(self, '_alvo'):
            pk = self.kwargs.get('funcionario_pk')
            self._alvo = get_object_or_404(self.funcionarios_escopo(), pk=pk) if pk else None
        return self._alvo

    def get_initial(self):
        initial = super().get_initial()
        if (f := self._funcionario_alvo()):
            initial['funcionario'] = f
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['funcionario'] = self._funcionario_alvo()
        ctx['filial_ativa'] = self.get_filial_ativa()
        return ctx

    def form_valid(self, form):
        if form.cleaned_data.get('tipo_documento') == 'ASO' and not _pode_ver_aso(self.request.user):
            form.add_error('tipo_documento', 'Você não tem permissão para registrar ASO.')
            return self.form_invalid(form)
        try:
            with transaction.atomic():
                response = super().form_valid(form)
        except IntegrityError:
            form.add_error(None, 'Este funcionário já possui um documento deste tipo com o mesmo número.')
            return self.form_invalid(form)
        messages.success(self.request, '✅ Documento adicionado com sucesso.')
        return response


class DocumentoUpdateView(DocumentoScopeMixin, DPBaseMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_documento'
    form_class = DocumentoForm
    template_name = 'departamento_pessoal/documento_form.html'

    def form_valid(self, form):
        if form.cleaned_data.get('tipo_documento') == 'ASO' and not _pode_ver_aso(self.request.user):
            form.add_error('tipo_documento', 'Você não tem permissão para registrar ASO.')
            return self.form_invalid(form)
        try:
            with transaction.atomic():
                response = super().form_valid(form)
        except IntegrityError:
            form.add_error('tipo_documento', 'Já existe outro registro deste tipo para este funcionário.')
            return self.form_invalid(form)
        messages.success(self.request, '🔄 Documento atualizado com sucesso.')
        return response


class DocumentoDeleteView(DocumentoScopeMixin, DPBaseMixin, DeleteView):
    permission_required = f'{APP_LABEL}.delete_documento'
    template_name = 'departamento_pessoal/confirm_delete.html'
    context_object_name = 'documento'

    def form_valid(self, form):
        doc = self.object
        funcionario_id = doc.funcionario_id
        nome, storage = (doc.anexo.name, doc.anexo.storage) if doc.anexo else (None, None)
        with transaction.atomic():
            doc.delete()
            if nome:
                transaction.on_commit(lambda: storage.delete(nome))
        audit.info('EXCLUIR_DOC user=%s Documento:%s', self.request.user.pk, self.kwargs.get('pk'))
        messages.success(self.request, '🗑️ Documento excluído com sucesso.')
        return redirect('departamento_pessoal:detalhe_funcionario', pk=funcionario_id)


# ═══════════════════════════════════════════════════════════════════════════════
# PAINEL
# ═══════════════════════════════════════════════════════════════════════════════

class PainelDPView(DPBaseMixin, RequerVisaoFilialMixin, TemplateView):
    permission_required = f'{APP_LABEL}.view_funcionario'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)
    template_name = 'departamento_pessoal/painel_dp.html'
    STATUS_CORES = {'ATIVO': '#10b981', 'FERIAS': '#f59e0b',
                    'AFASTADO': '#64748b', 'INATIVO': '#ef4444'}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo_pagina'] = 'Painel de RH'
        filial = self.get_filial_ativa()
        ctx['filial_ativa'] = filial

        if not filial and not usuario_ve_todas_filiais(self.request.user):
            ctx['sem_filial'] = True
            messages.error(self.request, 'Selecione uma filial para visualizar o painel.')
            return ctx

        func_qs = self.filter_queryset_by_filial(Funcionario.objects.all())
        depto_qs = self.filter_queryset_by_filial(Departamento.objects.filter(ativo=True))
        cargo_qs = self.filter_queryset_by_filial(Cargo.objects.filter(ativo=True))
        hoje = timezone.localdate()
        ativos = func_qs.filter(status='ATIVO')

        ctx.update({
            'total_funcionarios_ativos': ativos.count(),
            'total_departamentos': depto_qs.count(),
            'total_cargos': cargo_qs.count(),
            'admissoes_30_dias': func_qs.filter(
                data_admissao__range=(hoje - timedelta(days=30), hoje)).count(),
            'ultimos_funcionarios': func_qs.select_related('cargo', 'departamento')
                .order_by('-criado_em', '-data_admissao', '-pk')[:5],
            'pode_ver_salario': _pode_ver_salario(self.request.user),
            'pode_ver_tudo': True,
        })
        if ctx['pode_ver_salario']:
            ctx['salario_medio'] = ativos.filter(salario__gt=0).aggregate(m=Avg('salario'))['m'] or 0

        # Conta só funcionários do escopo (evita contar de outras filiais via relação reversa)
        por_depto = depto_qs.annotate(
            total=Count('funcionarios', filter=Q(funcionarios__status='ATIVO',
                                                 funcionarios__in=func_qs))
        ).filter(total__gt=0).values('nome', 'total').order_by('-total')
        ctx['depto_labels'] = [d['nome'] for d in por_depto]
        ctx['depto_data'] = [d['total'] for d in por_depto]

        status_map = dict(Funcionario.Status.choices)
        por_status = func_qs.values('status').annotate(total=Count('id')).order_by('status')
        ctx['status_labels'] = [str(status_map.get(s['status'], s['status'])) for s in por_status]
        ctx['status_data'] = [s['total'] for s in por_status]
        ctx['status_cores'] = [self.STATUS_CORES.get(s['status'], '#94a3b8') for s in por_status]

        inicio = (hoje.replace(day=1) - timedelta(days=335)).replace(day=1)
        por_mes = {
            (a['ano'], a['mes']): a['total']
            for a in func_qs.filter(data_admissao__range=(inicio, hoje))
            .annotate(ano=ExtractYear('data_admissao'), mes=ExtractMonth('data_admissao'))
            .values('ano', 'mes').annotate(total=Count('id'))
        }
        labels, data = [], []
        ano, mes = inicio.year, inicio.month
        for _ in range(12):
            labels.append(f'{mes:02d}/{ano}')
            data.append(por_mes.get((ano, mes), 0))
            mes, ano = (1, ano + 1) if mes == 12 else (mes + 1, ano)
        ctx['admissoes_labels'], ctx['admissoes_data'] = labels, data
        return ctx


# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTAÇÕES
# ═══════════════════════════════════════════════════════════════════════════════

@method_decorator(never_cache, name='dispatch')
@method_decorator(ratelimit(key='user', rate='20/h', block=True), name='dispatch')
class _BaseExportView(DPBaseMixin, RequerVisaoFilialMixin, View):
    permission_required = f'{APP_LABEL}.view_funcionario'
    view_all_permissions = (PERM_VIEW_ALL, PERM_VIEW_ALL_FUNC)

    def get_scoped_queryset(self):
        if self.get_filial_ativa() is None and not usuario_ve_todas_filiais(self.request.user):
            raise PermissionDenied('Selecione uma filial para exportar dados.')
        return self.funcionarios_escopo().select_related(
            'cargo', 'departamento', 'funcao', 'cliente', 'filial').order_by('nome_completo')

    @staticmethod
    def tempo_empresa(admissao, demissao=None):
        if not admissao:
            return None
        return round(((demissao or timezone.localdate()) - admissao).days / 365.25, 1)

    def _auditar(self, formato, total):
        audit.info('EXPORT_%s user=%s ip=%s filial=%s registros=%s', formato,
                   self.request.user.pk, self.request.META.get('REMOTE_ADDR'),
                   getattr(self.get_filial_ativa(), 'pk', None), total)


class ExportarFuncionariosExcelView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        import openpyxl
        from openpyxl.styles import Border, Side
        from openpyxl.utils import get_column_letter

        funcionarios = list(self.get_scoped_queryset())
        ver_salario = _pode_ver_salario(request.user)

        colunas = [
            ('Matrícula', 15), ('Nome Completo', 32), ('Sexo', 12), ('Data de Nascimento', 16),
            ('Idade', 8), ('Email Pessoal', 28), ('Telefone', 16), ('Cargo', 26),
            ('Função (SST)', 22), ('Departamento', 22), ('Cliente/Contrato', 24), ('Filial', 20),
            ('Data de Admissão', 16), ('Data de Demissão', 16), ('Tempo de Empresa (anos)', 12),
        ]
        if ver_salario:
            colunas.append(('Salário', 14))
        colunas.append(('Status', 14))
        col_salario = len(colunas) - 1 if ver_salario else None
        col_status = len(colunas)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Funcionários'

        thin = Side(style='thin', color='B7B7B7')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        centro = Alignment(horizontal='center', vertical='center')
        zebra = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
        status_estilo = {
            'Ativo': ('C6EFCE', '006100'), 'Inativo': ('FFC7CE', '9C0006'),
            'Férias': ('FFEB9C', '9C6500'), 'Afastado': ('D9D9D9', '595959'),
        }

        for i, (titulo, largura) in enumerate(colunas, 1):
            c = ws.cell(row=1, column=i, value=titulo)
            c.fill = PatternFill(start_color='1F4E78', end_color='1F4E78', fill_type='solid')
            c.font = Font(color='FFFFFF', bold=True, size=11, name='Calibri')
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            c.border = border
            ws.column_dimensions[get_column_letter(i)].width = largura
        ws.row_dimensions[1].height = 28
        ws.freeze_panes = 'A2'

        fmt = lambda d: d.strftime('%d/%m/%Y') if d else '-'
        for linha, f in enumerate(funcionarios, start=2):
            status = str(f.get_status_display())
            tempo = self.tempo_empresa(f.data_admissao, f.data_demissao)
            valores = [
                f.matricula, f.nome_completo,
                f.get_sexo_display() if f.sexo else '-', fmt(f.data_nascimento),
                f.idade if f.idade is not None else '-',
                f.email_pessoal or '-', f.telefone or '-',
                f.cargo.nome if f.cargo else '-', f.funcao.nome if f.funcao else '-',
                f.departamento.nome if f.departamento else '-',
                f.cliente.nome if f.cliente else '-', f.filial.nome if f.filial else '-',
                fmt(f.data_admissao), fmt(f.data_demissao),
                tempo if tempo is not None else '-',
            ]
            if ver_salario:
                valores.append(float(f.salario) if f.salario is not None else 0)
            valores.append(status)

            for i, valor in enumerate(valores, 1):
                c = ws.cell(row=linha, column=i, value=_celula_segura(valor))
                c.border = border
                c.alignment = Alignment(vertical='center')
                if linha % 2 == 0:
                    c.fill = zebra
                if i == col_salario:
                    c.number_format = 'R$ #,##0.00'
                    c.alignment = Alignment(horizontal='right', vertical='center')
                elif i in (5, 15):
                    c.alignment = centro
                elif i == col_status and status in status_estilo:
                    bg, fg = status_estilo[status]
                    c.fill = PatternFill(start_color=bg, end_color=bg, fill_type='solid')
                    c.font = Font(color=fg, bold=True)
                    c.alignment = centro

        ultima = len(funcionarios) + 1
        ws.cell(row=ultima + 2, column=1, value='Total de Funcionários:').font = Font(bold=True)
        ws.cell(row=ultima + 2, column=2, value=len(funcionarios)).font = Font(bold=True)
        ws.auto_filter.ref = f'A1:{get_column_letter(len(colunas))}{ultima}'

        buffer = io.BytesIO()
        wb.save(buffer)
        self._auditar('EXCEL', len(funcionarios))
        return _arquivo_response(buffer.getvalue(), XLSX_MIME, 'relatorio_funcionarios.xlsx')


class ExportarFuncionariosPDFView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        funcionarios = list(self.get_scoped_queryset().filter(status='ATIVO'))
        for f in funcionarios:
            f.tempo_empresa = self.tempo_empresa(f.data_admissao)

        html = render_to_string('departamento_pessoal/relatorio_funcionarios_pdf.html', {
            'funcionarios': funcionarios,
            'total_funcionarios': len(funcionarios),
            'data_emissao': timezone.localtime().strftime('%d/%m/%Y às %H:%M'),
            'filial_ativa': self.get_filial_ativa(),
            'pode_ver_salario': _pode_ver_salario(request.user),
        }, request=request)
        pdf = HTML(
            string=html,
            base_url=request.build_absolute_uri('/'),
            url_fetcher=_url_fetcher_seguro(request),
        ).write_pdf()
        self._auditar('PDF', len(funcionarios))
        return _arquivo_response(pdf, 'application/pdf', 'relatorio_funcionarios.pdf')


class ExportarFuncionariosWordView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        funcionarios = list(self.get_scoped_queryset().filter(status='ATIVO'))
        filial = self.get_filial_ativa()

        doc = PyDocxDocument()
        doc.add_heading('Relatório de Colaboradores Ativos', level=1)
        doc.add_paragraph(f"Filial: {filial.nome if filial else 'Todas'}")
        doc.add_paragraph(f"Data de Emissão: {timezone.localtime().strftime('%d/%m/%Y às %H:%M')}")
        doc.add_paragraph(f'Total de Colaboradores Listados: {len(funcionarios)}')
        doc.add_paragraph()

        colunas = ['Matrícula', 'Nome Completo', 'Cargo', 'Departamento', 'Data de Admissão']
        tabela = doc.add_table(rows=1, cols=len(colunas))
        tabela.style = 'Table Grid'
        for i, nome in enumerate(colunas):
            cell = tabela.rows[0].cells[i]
            cell.text = nome
            cell.paragraphs[0].runs[0].font.bold = True
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER

        for f in funcionarios:
            row = tabela.add_row().cells
            row[0].text = f.matricula or '-'
            row[1].text = f.nome_completo
            row[2].text = f.cargo.nome if f.cargo else '-'
            row[3].text = f.departamento.nome if f.departamento else '-'
            row[4].text = f.data_admissao.strftime('%d/%m/%Y') if f.data_admissao else '-'

        buffer = io.BytesIO()
        doc.save(buffer)
        self._auditar('WORD', len(funcionarios))
        return _arquivo_response(buffer.getvalue(), DOCX_MIME, 'relatorio_colaboradores_ativos.docx')


# ═══════════════════════════════════════════════════════════════════════════════
# IMPORTAÇÃO EM MASSA (serviço novo)
# ═══════════════════════════════════════════════════════════════════════════════

def _pode_importar(user):
    return user.is_superuser or (
        user.has_perm(f'{APP_LABEL}.add_funcionario')
        and (user.has_perm(PERM_VIEW_ALL) or user.has_perm(PERM_VIEW_ALL_FUNC))
    )


@never_cache
@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', block=True)
def download_modelo_funcionarios_view(request):
    if not _pode_importar(request.user):
        raise PermissionDenied
    filial = resolver_filial_ativa(request.user, request)
    if filial is None:
        messages.error(request, 'Selecione uma filial ativa.')
        return redirect('departamento_pessoal:lista_funcionarios')
    buffer = gerar_planilha_modelo(filial)
    return _arquivo_response(buffer.getvalue(), XLSX_MIME, 'modelo_importacao_funcionarios.xlsx')


@never_cache
@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', method='POST', block=True)
def importacao_massa_funcionarios_view(request):
    if not _pode_importar(request.user):
        messages.error(request, 'Você não tem permissão para importar funcionários.')
        return redirect('departamento_pessoal:lista_funcionarios')

    filial = resolver_filial_ativa(request.user, request)
    if filial is None:
        messages.error(request, 'Nenhuma filial ativa. Selecione uma no menu superior.')
        return redirect('departamento_pessoal:lista_funcionarios')

    form = ImportacaoMassaFuncionarioForm(request.POST or None, request.FILES or None)
    if request.method == 'POST':
        if form.is_valid():
            try:
                resultado = processar_planilha(
                    form.cleaned_data['arquivo'], filial,
                    pode_salario=_pode_ver_salario(request.user),
                )
            except Exception:
                logger.exception('Erro ao processar planilha (user=%s)', request.user.pk)
                messages.error(request, 'Erro ao processar a planilha. Contate o suporte.')
            else:
                audit.info('IMPORT_MASSA user=%s filial=%s ok=%s erros=%s', request.user.pk,
                           filial.pk, resultado.get('sucessos'), resultado.get('erros'))
                if resultado.get('sucessos'):
                    messages.success(request, f"✅ {resultado['sucessos']} funcionário(s) importado(s).")
                if resultado.get('erros'):
                    messages.warning(request, f"⚠️ {resultado['erros']} linha(s) com erro.")
                return render(request, 'departamento_pessoal/importacao_massa_resultado.html', {
                    'resultado': resultado, 'form': ImportacaoMassaFuncionarioForm(),
                })
        else:
            messages.error(request, 'Erro no formulário. Verifique os campos abaixo.')

    return render(request, 'departamento_pessoal/importacao_massa.html', {'form': form})


# ═══════════════════════════════════════════════════════════════════════════════
# PROTEÇÃO DE ARQUIVOS
# ═══════════════════════════════════════════════════════════════════════════════

def _servir_arquivo_protegido(field_file, nome_download):
    """Entrega o arquivo após autorização. Usa X-Accel-Redirect (nginx) se configurado."""
    if not field_file or not field_file.name:
        raise Http404
    try:
        if not field_file.storage.exists(field_file.name):
            raise Http404
    except Http404:
        raise
    except Exception:
        logger.exception('Falha ao verificar arquivo protegido')
        raise Http404

    csp = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
    ext = os.path.splitext(field_file.name)[1].lower()
    content_type = mimetypes.guess_type(field_file.name)[0] or 'application/octet-stream'
    inline = content_type in _INLINE_SEGURO
    filename = f'{nome_download}{ext}'

    prefixo_accel = getattr(settings, 'PROTECTED_MEDIA_ACCEL_PREFIX', None)  # ex: '/protected/'
    if prefixo_accel:
        response = HttpResponse(content_type=content_type)
        response['X-Accel-Redirect'] = f'{prefixo_accel}{field_file.name}'
        disp = 'inline' if inline else 'attachment'
        response['Content-Disposition'] = f'{disp}; filename="{filename}"'
    else:
        response = FileResponse(field_file.open('rb'), as_attachment=not inline,
                                filename=filename, content_type=content_type)

    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Referrer-Policy'] = 'no-referrer'
    response['Content-Security-Policy'] = csp if content_type == 'application/pdf' else csp + '; sandbox'
    return response


@method_decorator(never_cache, name='dispatch')
@method_decorator(ratelimit(key='user', rate='120/h', block=True), name='dispatch')
class DocumentoAnexoView(DocumentoScopeMixin, DPBaseMixin, SingleObjectMixin, View):
    """Anexo: filial (via funcionário) + perfil + ASO (já filtrado no queryset)."""
    permission_required = f'{APP_LABEL}.view_documento'

    def get(self, request, *args, **kwargs):
        doc = self.get_object()  # 404 se fora do escopo (inclui ASO sem permissão)
        eh_dono = doc.funcionario.usuario_id == request.user.pk
        if doc.tipo_documento == 'ASO' and not eh_dono and not _pode_ver_aso(request.user):
            raise Http404  # defesa em profundidade
        audit.info('DOWNLOAD user=%s ip=%s Documento:%s', request.user.pk,
                   request.META.get('REMOTE_ADDR'), doc.pk)
        nome = slugify(f'{doc.tipo_documento}-{doc.funcionario.matricula or doc.funcionario_id}')
        return _servir_arquivo_protegido(doc.anexo, nome or f'documento-{doc.pk}')


def _redirect_next(request, fallback):
    """Redireciona para POST['next'] só se for do próprio host."""
    destino = request.POST.get('next', '')
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(destino)
    return redirect(fallback)

@method_decorator(cache_control(private=True, max_age=3600), name="dispatch")
@method_decorator(ratelimit(key="user_or_ip", rate="120/m", block=True), name="dispatch")
class FuncionarioFotoView(LoginRequiredMixin, View):
    """
    Avatar: o dono vê a própria foto (qualquer filial/status);
    terceiros só de funcionários ATIVOS no escopo da filial.
    Anônimo -> 302 para o login (padrão do projeto).
    """
    http_method_names = ["get", "head"]

    def _get_funcionario(self, request, pk):
        base = (
            Funcionario._base_manager
            .filter(pk=pk)
            .exclude(foto_3x4="")
            .exclude(foto_3x4__isnull=True)
            .only("pk", "foto_3x4", "filial", "status", "usuario")
        )
        proprio = base.filter(usuario_id=request.user.pk).first()
        if proprio is not None:
            return proprio
        return escopo_filial(base.filter(status="ATIVO"), request).first()

        #Se a foto de terceiros também tiver que exigir view_funcionario (só RH), troque a última linha de _get_funcionario por:
        #if not request.user.has_perm("departamento_pessoal.view_funcionario"):
            #return None
        #return escopo_filial(base.filter(status="ATIVO"), request).first()

    def get(self, request, pk, *args, **kwargs):
        funcionario = self._get_funcionario(request, pk)
        if funcionario is None:
            raise Http404  # sem foto, fora do escopo ou inexistente: indistinguível

        mime = mimetypes.guess_type(funcionario.foto_3x4.name)[0] or ""
        if mime not in _FOTO_MIMES:
            raise Http404

        response = _servir_arquivo_protegido(funcionario.foto_3x4, f"avatar-{pk}")
        patch_vary_headers(response, ["Cookie"])
        return response


@method_decorator(ratelimit(key='user', rate='30/h', block=True), name='dispatch')
class FuncionarioFotoRemoverView(FuncionarioRequiredMixin, View):
    """
    Remove a foto 3x4 (LGPD art. 18).
    Titular: sempre. Quem tem change_funcionario: dentro da filial ativa.
    """
    http_method_names = ['post']

    def post(self, request, pk, *args, **kwargs):
        user = request.user
        meu_func = getattr(request, 'funcionario', None)
        eh_titular = meu_func is not None and meu_func.pk == pk

        if eh_titular:
            funcionario = meu_func
        elif user.is_superuser or user.has_perm(f'{APP_LABEL}.change_funcionario'):
            funcionario = get_object_filial(request, Funcionario._base_manager.all(), pk=pk)
        else:
            raise PermissionDenied

        fallback = reverse('departamento_pessoal:funcionario_detail', args=[pk])

        if not funcionario.foto_3x4:
            messages.info(request, 'Este funcionário não possui foto.')
            return _redirect_next(request, fallback)

        storage, nome = funcionario.foto_3x4.storage, funcionario.foto_3x4.name
        with transaction.atomic():
            funcionario.foto_3x4 = None
            funcionario.save(update_fields=['foto_3x4'])
            transaction.on_commit(lambda: storage.delete(nome))

        logger.info('Foto removida: funcionario=%s por user=%s (titular=%s)',
                    funcionario.pk, user.pk, eh_titular)
        messages.success(request, 'Foto removida com sucesso.')
        return _redirect_next(request, fallback)


class DocumentoAnexoRemoverView(DocumentoScopeMixin, DPBaseMixin, View):
    permission_required = f'{APP_LABEL}.change_documento'
    http_method_names = ['post']

    def post(self, request, pk):
        doc = get_object_or_404(self.get_queryset(), pk=pk)
        if doc.anexo:
            nome, storage = doc.anexo.name, doc.anexo.storage
            with transaction.atomic():
                doc.anexo = None
                doc.save(update_fields=['anexo'])
                transaction.on_commit(lambda: storage.delete(nome))
            audit.info('REMOVE_ANEXO user=%s ip=%s Documento:%s', request.user.pk,
                       request.META.get('REMOTE_ADDR'), doc.pk)
            messages.success(request, 'Anexo removido.')
        return redirect('departamento_pessoal:lista_documentos')

