# departamento_pessoal/views.py
"""
Views do módulo Departamento Pessoal.

Convenções:
- APP_LABEL: constante única do app (usada em decorators e mixins)
- DPBaseMixin: base para todas as CBVs do módulo
- @app_permission_required(APP_LABEL): para FBVs
"""

import io
import logging
from datetime import date, timedelta
from io import BytesIO

import pandas as pd
from docx import Document as PyDocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from openpyxl.styles import Alignment, Font, NamedStyle, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from weasyprint import HTML
from core.utils import usuario_ve_todas_filiais
from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Max, Min, Q
from django.db.models.functions import ExtractMonth, ExtractYear
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views import View
from django.views.generic import (
    CreateView, DeleteView, DetailView, FormView, ListView, TemplateView, UpdateView,
)
from core.utils import (
    get_filial_ativa as resolver_filial_ativa,
    usuario_ve_todas_filiais,
)
from core.decorators import app_permission_required
from core.mixins import (
    AppPermissionMixin, FilialCreateMixin, FuncionarioRequiredMixin,
    ViewFilialScopedMixin,
)
from seguranca_trabalho.models import Funcao

from .forms import (
    AdmissaoForm, CargoForm, DepartamentoForm, DocumentoForm, FuncionarioForm,
    ImportacaoMassaFuncionarioForm, TransferenciaContratoForm, UploadFuncionariosForm,
)
from .models import Cargo, Cliente, Departamento, Documento, Filial, Funcionario, AlocacaoContrato, TransferenciaContrato
from .services.importacao_massa import gerar_planilha_modelo, processar_planilha
from django_ratelimit.decorators import ratelimit
from django.http import Http404
from django.db.models import Prefetch
from .services.contratos import trocar_contrato



logger = logging.getLogger(__name__)
_SEM_CACHE = object()

# ═══════════════════════════════════════════════════════════════════════════════
# CONSTANTES DO MÓDULO
# ═══════════════════════════════════════════════════════════════════════════════

APP_LABEL = 'departamento_pessoal'
MODULO_NOME = 'Departamento Pessoal'

LIMITE_REGISTROS = 500

COLUNAS_ESPERADAS = [
    'matricula', 'nome_completo', 'data_admissao', 'data_nascimento',
    'email_pessoal', 'telefone', 'salario', 'status', 'sexo',
    'nome_cargo', 'cbo', 'nome_funcao', 'nome_departamento', 'nome_filial', 'nome_cliente',
]


# ═══════════════════════════════════════════════════════════════════════════════
# EXCEÇÕES CUSTOMIZADAS
# ═══════════════════════════════════════════════════════════════════════════════

class ImportacaoError(Exception):
    """Exceção para erros durante a importação da planilha."""

    def __init__(self, message, column_name=None):
        self.message = message
        self.column_name = column_name
        super().__init__(self.message)

    def __str__(self):
        if self.column_name:
            return f"Coluna '{self.column_name}': {self.message}"
        return self.message


# ═══════════════════════════════════════════════════════════════════════════════
# MIXINS — FILIAL E VISIBILIDADE
# ═══════════════════════════════════════════════════════════════════════════════

class FilialAtivaMixin:
    """
    Resolve a filial ativa usando core.utils.get_filial_ativa() (fonte única:
    sessão validada contra usuarios_permitidos → user.filial_ativa).

    Fallback do módulo DP: filial do vínculo de Funcionario.

    No DPBaseMixin este mixin vem ANTES do ViewFilialScopedMixin no MRO, então
    este get_filial_ativa() é o que o ViewFilialScopedMixin.get_queryset() usa.
    """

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
                if funcionario is not None:
                    filial = funcionario.filial

        self._filial_ativa_cache = filial
        return filial

    def get_filial_ativa_id(self):
        filial = self.get_filial_ativa()
        return filial.id if filial else None

    def filter_queryset_by_filial(self, queryset, filial_field='filial'):
        """Mesma regra do ViewFilialScopedMixin, para models com outro campo FK."""
        if usuario_ve_todas_filiais(self.request.user):
            return queryset
        filial = self.get_filial_ativa()
        if filial is None:
            return queryset.none()
        return queryset.filter(**{filial_field: filial})



class DPVisibilityMixin(FilialAtivaMixin):
    """
    Controla visibilidade de registros de DP por perfil de usuário.

    Camadas:
        1. ViewFilialScopedMixin (core)  → escopo de filial
        2. DPVisibilityMixin (este)      → escopo por perfil
        3. Filtros GET nas views         → busca/filtro do usuário

    Regras:
        - Superuser                                   → tudo
        - Alguma permissão de `view_all_permissions`  → tudo da filial
        - Usuário comum com Funcionario vinculado     → só dados próprios
        - Usuário sem Funcionario                     → nada

    Cada view pode ampliar `view_all_permissions` (ex.: view_all_funcionario).
    pode_ver_tudo() e apply_visibility() usam SEMPRE a mesma lista.
    """

    view_all_permissions = (f'{APP_LABEL}.view_all_departamento_pessoal',)

    def pode_ver_tudo(self):
        user = self.request.user
        if not user.is_authenticated:
            return False
        return user.is_superuser or any(
            user.has_perm(perm) for perm in self.view_all_permissions
        )

    def apply_visibility(self, queryset, funcionario_field=None):
        if self.pode_ver_tudo():
            return queryset

        funcionario = getattr(self.request.user, 'funcionario', None)
        if not funcionario:
            return queryset.none()

        if funcionario_field:
            return queryset.filter(**{funcionario_field: funcionario})

        if queryset.model == Funcionario:
            return queryset.filter(pk=funcionario.pk)

        # Models auxiliares (Departamento, Cargo) → vê todos da filial
        return queryset


# ═══════════════════════════════════════════════════════════════════════════════
# MIXIN BASE — TODAS AS CBVs DO MÓDULO
# ═══════════════════════════════════════════════════════════════════════════════

class DPBaseMixin(
    FuncionarioRequiredMixin,   # 1. autenticação + vínculo com Funcionario
    AppPermissionMixin,         # 2. permissão do app + permission_required
    DPVisibilityMixin,          # 3. visibilidade + filial ativa
    ViewFilialScopedMixin,      # 4. filtra o queryset pela filial
):
    """
    Mixin base para CBVs do Departamento Pessoal.

    MRO (ordem de execução):
        1. FuncionarioRequiredMixin → autenticação + vínculo Funcionario
        2. AppPermissionMixin       → permissão do app
        3. DPVisibilityMixin        → apply_visibility() + FilialAtivaMixin
        4. ViewFilialScopedMixin    → filtra queryset por filial
    """
    app_label_required = APP_LABEL
    modulo_nome = MODULO_NOME


# ═══════════════════════════════════════════════════════════════════════════════
# UPLOAD / IMPORTAÇÃO LEGADA DE FUNCIONÁRIOS
# ═══════════════════════════════════════════════════════════════════════════════

class UploadFuncionariosView(DPBaseMixin, View):
    """Upload e processamento de planilha de funcionários (.xlsx ou .csv)."""

    permission_required = f'{APP_LABEL}.add_funcionario'
    form_class = UploadFuncionariosForm
    template_name = 'departamento_pessoal/upload_funcionarios.html'

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {
            'form': self.form_class(),
            'filial_ativa': self.get_filial_ativa(),
        })

    @ratelimit(key='user', rate='5/h', method='POST', block=True)
    def post(self, request, *args, **kwargs):
        form = self.form_class(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, self.template_name, {'form': form})

        arquivo = request.FILES['arquivo']
        modo_duplicidade = request.POST.get('duplicidade', 'atualizar')

        try:
            df = self._ler_e_validar_planilha(arquivo)
        except ValueError as e:
            messages.error(request, str(e))
            return render(request, self.template_name, {'form': form})

        sucessos, linhas_erro = self._processar_dataframe(df, modo_duplicidade)

        if linhas_erro:
            request.session['upload_erros'] = linhas_erro
            messages.error(
                request,
                f"A importação falhou. {len(linhas_erro)} erro(s) encontrado(s). "
                "Nenhum funcionário foi salvo. Baixe o relatório de erros."
            )
        else:
            messages.success(
                request,
                f"Importação concluída! {sucessos} funcionário(s) criado(s)/atualizado(s)."
            )

        return redirect(reverse('departamento_pessoal:upload_funcionarios'))

    def _ler_e_validar_planilha(self, arquivo):
        nome = arquivo.name.lower()

        try:
            if nome.endswith('.csv'):
                conteudo = arquivo.read()
                arquivo.seek(0)

                for encoding in ('utf-8', 'latin-1', 'cp1252'):
                    try:
                        df = pd.read_csv(
                            io.BytesIO(conteudo),
                            dtype=str,
                            encoding=encoding,
                            sep=None,
                            engine='python',
                        ).fillna('')
                        break
                    except (UnicodeDecodeError, pd.errors.ParserError):
                        continue
                else:
                    raise ValueError(
                        'Não foi possível ler o arquivo CSV. '
                        'Verifique a codificação (recomendado: UTF-8).'
                    )

            elif nome.endswith('.xlsx'):
                df = pd.read_excel(arquivo, dtype=str).fillna('')

            else:
                raise ValueError('Formato não suportado. Use .xlsx ou .csv')

        except ValueError:
            raise
        except Exception as e:
            logger.exception("Erro ao ler planilha de upload")
            raise ValueError(f'Erro ao ler o arquivo: {e}')

        df.columns = df.columns.str.strip().str.lower().str.replace(' ', '_')

        faltantes = set(COLUNAS_ESPERADAS) - set(df.columns)
        if faltantes:
            raise ValueError(
                f"Colunas obrigatórias ausentes: {', '.join(sorted(faltantes))}"
            )

        df = df.loc[~(df == '').all(axis=1)]

        if len(df) == 0:
            raise ValueError('A planilha está vazia.')

        if len(df) > LIMITE_REGISTROS:
            raise ValueError(
                f'Planilha com {len(df)} registros excede o limite de {LIMITE_REGISTROS}.'
            )

        return df

    def _processar_dataframe(self, df, modo_duplicidade='atualizar'):
        linhas_erro = []
        sucessos = 0

        try:
            with transaction.atomic():
                for index, row in df.iterrows():
                    linha_num = index + 2
                    try:
                        self._processar_linha(row, modo_duplicidade)
                        sucessos += 1
                    except ImportacaoError as e:
                        linha_erro = row.to_dict()
                        linha_erro['Erro'] = f"Linha {linha_num}, {e}"
                        linhas_erro.append(linha_erro)
                    except Exception as e:
                        logger.exception(
                            "Erro inesperado na linha %s do upload (funcionario: %s)",
                            linha_num,
                            row.get('matricula', '???'),  # só a matrícula, nunca a linha inteira
                        )
                        linha_erro = row.to_dict()
                        linha_erro['Erro'] = f"Linha {linha_num}: Erro inesperado — {type(e).__name__}"
                        linhas_erro.append(linha_erro)

                if linhas_erro:
                    raise IntegrityError("Erros encontrados durante a importação.")

        except IntegrityError:
            return 0, linhas_erro

        return sucessos, linhas_erro

    def _processar_linha(self, row, modo_duplicidade='atualizar'):
        # --- Validação de campos obrigatórios ---
        matricula = row.get('matricula', '').strip()
        if not matricula:
            raise ImportacaoError("Este campo é obrigatório.", column_name='matricula')

        nome_completo = row.get('nome_completo', '').strip()
        if not nome_completo:
            raise ImportacaoError("Este campo é obrigatório.", column_name='nome_completo')

        if modo_duplicidade == 'pular' and Funcionario.objects.filter(matricula=matricula).exists():
            raise ImportacaoError(
                f"Matrícula '{matricula}' já existe. Linha pulada conforme configuração.",
                column_name='matricula',
            )

        # --- Datas ---
        data_admissao = self._parse_data(row, 'data_admissao', obrigatorio=True)
        data_nascimento = self._parse_data(row, 'data_nascimento', obrigatorio=False)

        # --- Filial (obrigatória) ---
        nome_filial = row.get('nome_filial', '').strip()
        if not nome_filial:
            raise ImportacaoError("Este campo é obrigatório.", column_name='nome_filial')
        try:
            filial = Filial.objects.get(nome__iexact=nome_filial)
        except Filial.DoesNotExist:
            raise ImportacaoError(
                f"Filial '{nome_filial}' não encontrada. Cadastre-a primeiro.",
                column_name='nome_filial',
            )

        # --- Cargo ---
        nome_cargo = row.get('nome_cargo', '').strip()
        if not nome_cargo:
            raise ImportacaoError("Este campo é obrigatório.", column_name='nome_cargo')
        cbo = row.get('cbo', '').strip()
        cargo, _ = Cargo.objects.get_or_create(
            nome__iexact=nome_cargo,
            filial=filial,
            defaults={'nome': nome_cargo.title(), 'filial': filial, 'cbo': cbo},
        )

        # --- Função (opcional) ---
        funcao = None
        nome_funcao = row.get('nome_funcao', '').strip()
        if nome_funcao:
            funcao, _ = Funcao.objects.get_or_create(
                nome__iexact=nome_funcao,
                filial=filial,
                defaults={'nome': nome_funcao.title(), 'filial': filial},
            )

        # --- Departamento ---
        nome_dpto = row.get('nome_departamento', '').strip()
        if not nome_dpto:
            raise ImportacaoError("Este campo é obrigatório.", column_name='nome_departamento')
        departamento, _ = Departamento.objects.get_or_create(
            nome__iexact=nome_dpto,
            filial=filial,
            defaults={'nome': nome_dpto.title(), 'filial': filial},
        )

        # --- Cliente (opcional) ---
        cliente = None
        nome_cliente = row.get('nome_cliente', '').strip()
        if nome_cliente:
            try:
                cliente = Cliente.objects.get(nome__iexact=nome_cliente)
            except Cliente.DoesNotExist:
                raise ImportacaoError(
                    f"Cliente '{nome_cliente}' não encontrado. Cadastre-o primeiro.",
                    column_name='nome_cliente',
                )

        # --- Status ---
        status = row.get('status', '').upper().strip()
        if not status:
            raise ImportacaoError("Este campo é obrigatório.", column_name='status')
        if status not in dict(Funcionario.STATUS_CHOICES):
            opcoes = ', '.join(dict(Funcionario.STATUS_CHOICES).keys())
            raise ImportacaoError(
                f"Valor '{row.get('status')}' inválido. Opções: {opcoes}",
                column_name='status',
            )

        # --- Sexo (opcional) ---
        sexo = row.get('sexo', '').upper().strip() or None
        if sexo and sexo not in dict(Funcionario.SEXO_CHOICES):
            opcoes = ', '.join(dict(Funcionario.SEXO_CHOICES).keys())
            raise ImportacaoError(
                f"Valor '{row.get('sexo')}' inválido. Opções: {opcoes}",
                column_name='sexo',
            )

        # --- Salário ---
        salario_str = row.get('salario', '').strip()
        salario = 0.00
        if salario_str:
            try:
                salario = float(salario_str.replace(',', '.'))
            except ValueError:
                raise ImportacaoError(
                    f"Valor '{salario_str}' não é número válido.",
                    column_name='salario',
                )

        # --- Email (validação de duplicidade) ---
        email = row.get('email_pessoal', '').strip() or None
        if email and Funcionario.objects.filter(
            email_pessoal__iexact=email
        ).exclude(matricula=matricula).exists():
            raise ImportacaoError(
                f"E-mail '{email}' já cadastrado para outro funcionário.",
                column_name='email_pessoal',
            )

        # --- Persistência ---
        Funcionario.objects.update_or_create(
            matricula=matricula,
            defaults={
                'nome_completo': nome_completo.upper(),
                'data_admissao': data_admissao.date(),
                'data_nascimento': data_nascimento.date() if data_nascimento is not None else None,
                'cargo': cargo,
                'funcao': funcao,
                'departamento': departamento,
                'filial': filial,
                'cliente': cliente,
                'status': status,
                'salario': salario,
                'email_pessoal': email,
                'telefone': row.get('telefone', '').strip(),
                'sexo': sexo,
            },
        )

    @staticmethod
    def _parse_data(row, campo, obrigatorio=False):
        """Converte string de data para datetime; retorna None se opcional e vazia."""
        valor = row.get(campo, '').strip()
        if not valor:
            if obrigatorio:
                raise ImportacaoError("Este campo é obrigatório.", column_name=campo)
            return None
        data = pd.to_datetime(valor, dayfirst=True, errors='coerce')
        if pd.isna(data):
            raise ImportacaoError(
                f"Valor '{valor}' em formato inválido. Use DD-MM-AAAA.",
                column_name=campo,
            )
        return data


# ═══════════════════════════════════════════════════════════════════════════════
# FBVs — DOWNLOAD DE TEMPLATE E RELATÓRIO DE ERROS
# ═══════════════════════════════════════════════════════════════════════════════

@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', block=True)
def baixar_modelo_funcionarios(request):
    """Gera planilha modelo .xlsx com formatação profissional."""
    df_modelo = pd.DataFrame(columns=COLUNAS_ESPERADAS)
    output = BytesIO()

    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_modelo.to_excel(writer, index=False, sheet_name='Funcionarios')

        workbook = writer.book
        worksheet = writer.sheets['Funcionarios']

        text_style = NamedStyle(name='text_style', number_format='@')
        workbook.add_named_style(text_style)

        header_font = Font(bold=True, color='FFFFFF', name='Calibri')
        header_fill = PatternFill(start_color='4F81BD', end_color='4F81BD', fill_type='solid')
        header_alignment = Alignment(horizontal='center', vertical='center')

        for col_num, column_title in enumerate(df_modelo.columns, 1):
            cell = worksheet.cell(row=1, column=col_num)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment

            if 'data_' in column_title:
                for r in range(2, 5000):
                    worksheet.cell(row=r, column=col_num).style = text_style

            worksheet.column_dimensions[cell.column_letter].width = len(column_title) + 5

        # Validações de lista
        status_options = f'"{",".join(c[0] for c in Funcionario.STATUS_CHOICES)}"'
        dv_status = DataValidation(type='list', formula1=status_options, allow_blank=True)
        dv_status.add('H2:H1048576')
        worksheet.add_data_validation(dv_status)

        sexo_options = f'"{",".join(c[0] for c in Funcionario.SEXO_CHOICES)}"'
        dv_sexo = DataValidation(type='list', formula1=sexo_options, allow_blank=True)
        dv_sexo.add('I2:I1048576')
        worksheet.add_data_validation(dv_sexo)

        worksheet.freeze_panes = 'A2'

    output.seek(0)
    response = HttpResponse(
        output,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_importacao_funcionarios.xlsx"'
    return response


@app_permission_required(APP_LABEL)
@ratelimit(key='user', rate='10/h', block=True)
def baixar_relatorio_erros(request):
    """Gera Excel com as linhas que continham erros durante o último upload."""
    linhas_erro = request.session.pop('upload_erros', [])

    if not linhas_erro:
        messages.warning(request, "Não há relatório de erros para baixar.")
        return redirect(reverse('departamento_pessoal:upload_funcionarios'))

    df = pd.DataFrame(linhas_erro)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Erros')
    output.seek(0)

    response = HttpResponse(
        output,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="relatorio_erros_importacao.xlsx"'
    return response


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD — FUNCIONÁRIOS
# ═══════════════════════════════════════════════════════════════════════════════

class FuncionarioListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_funcionario'
    view_all_permissions = (
        f'{APP_LABEL}.view_all_departamento_pessoal',
        f'{APP_LABEL}.view_all_funcionario',
    )
    model = Funcionario
    template_name = 'departamento_pessoal/lista_funcionarios.html'
    context_object_name = 'funcionarios'
    paginate_by = 15

    def has_permission(self):
        """Basta UMA permissão de visualização (a tupla antiga exigia todas)."""
        user = self.request.user
        if not user.is_authenticated:
            return False
        return (
            user.is_superuser
            or user.has_perm(f'{APP_LABEL}.view_funcionario')
            or self.pode_ver_tudo()
        )

    def dispatch(self, request, *args, **kwargs):
        """Bloqueia quem não tem vínculo de funcionário e não vê tudo."""
        if request.user.is_authenticated and not self.pode_ver_tudo():
            try:
                _ = request.user.funcionario
            except ObjectDoesNotExist:
                return render(request, 'errors/acesso_negado.html', {
                    'titulo': 'Acesso Restrito',
                    'mensagem': (
                        'Sua conta não está vinculada a um registro de funcionário, '
                        'por isso não é possível acessar o módulo de Departamento Pessoal.'
                    ),
                }, status=403)
        return super().dispatch(request, *args, **kwargs)

    def _base_queryset(self):
        """Camada 1 (filial) + Camada 2 (visibilidade). Fonte única da view."""
        queryset = super().get_queryset()       # filial (ViewFilialScopedMixin)
        return self.apply_visibility(queryset)  # perfil

    def get_queryset(self):
        queryset = self._base_queryset().select_related(
            'cargo', 'departamento', 'cliente'
        ).order_by('nome_completo')
        return self._aplicar_filtros(queryset)

    def _aplicar_filtros(self, queryset):
        """Busca geral + filtros específicos (nome, contrato, cargo)."""
        params = self.request.GET

        query = params.get('q', '').strip()
        if query:
            queryset = queryset.filter(
                Q(nome_completo__icontains=query) |
                Q(matricula__icontains=query) |
                Q(cargo__nome__icontains=query) |
                Q(cliente__contrato__icontains=query)
            )

        nome = params.get('nome', '').strip()
        if nome:
            queryset = queryset.filter(nome_completo__icontains=nome)

        contrato = params.get('contrato', '').strip()
        if contrato:
            queryset = queryset.filter(cliente__contrato=contrato)

        cargo_id = params.get('cargo', '').strip()
        if cargo_id.isdigit():
            queryset = queryset.filter(cargo_id=int(cargo_id))

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        context['can_view_all'] = self.pode_ver_tudo()
        context['current_q'] = self.request.GET.get('q', '')

        context['filtro_nome'] = self.request.GET.get('nome', '')
        context['filtro_contrato'] = self.request.GET.get('contrato', '')
        context['filtro_cargo'] = self.request.GET.get('cargo', '')

        # Opções dos selects: mesma filial + mesma visibilidade da listagem
        base_qs = self._base_queryset()

        context['cargos_disponiveis'] = Cargo.objects.filter(
            id__in=base_qs.values_list('cargo_id', flat=True)
        ).order_by('nome')

        context['contratos_disponiveis'] = (
            base_qs.exclude(cliente__contrato__isnull=True)
            .exclude(cliente__contrato='')
            .values_list('cliente__contrato', flat=True)
            .distinct()
            .order_by('cliente__contrato')
        )

        qs_params = self.request.GET.copy()
        qs_params.pop('page', None)
        context['query_string'] = qs_params.urlencode()

        return context

class FuncionarioCreateView(DPBaseMixin, FilialCreateMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_funcionario'
    model = Funcionario
    form_class = FuncionarioForm
    template_name = 'departamento_pessoal/funcionario_form.html'
    extra_context = {'titulo_pagina': 'Cadastrar Novo Funcionário'}

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_success_url(self):
        return reverse_lazy(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.pk},
        )

    def form_valid(self, form):
        form.instance._usuario_alocacao = self.request.user
        form.instance._data_alocacao = form.cleaned_data.get("data_alteracao_contrato")
        form.instance._obs_alocacao = form.cleaned_data.get("observacao_contrato") or ""

        response = super().form_valid(form)

        return response

class FuncionarioDetailView(DPBaseMixin, DetailView):
    permission_required = f'{APP_LABEL}.view_detalhe_funcionario'
    view_all_permissions = (
        f'{APP_LABEL}.view_all_departamento_pessoal',
        f'{APP_LABEL}.view_all_funcionario',
        f'{APP_LABEL}.view_detalhe_funcionario',
    )
    model = Funcionario
    template_name = 'departamento_pessoal/detalhe_funcionario.html'
    context_object_name = 'funcionario'

    def has_permission(self):
        """Basta UMA das permissões (detalhe, ver todos da filial ou global)."""
        user = self.request.user
        return user.is_authenticated and (user.is_superuser or self.pode_ver_tudo())

    def get(self, request, *args, **kwargs):
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            messages.warning(
                request,
                'Funcionário não encontrado na filial ativa ou fora do seu escopo de acesso.'
            )
            return redirect('departamento_pessoal:lista_funcionarios')

    def get_queryset(self):
        qs = (
            super().get_queryset()
            .select_related('usuario', 'cargo', 'departamento', 'funcao', 'cliente', 'filial')
            .prefetch_related(
                Prefetch(
                    'alocacoes',
                    queryset=AlocacaoContrato.objects
                        .select_related('cliente', 'registrado_por')
                        .order_by('-data_inicio', '-criado_em'),
                ),
                'documentos_dp',
            )
        )
        return self.apply_visibility(qs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        context['alocacoes'] = self.object.alocacoes.select_related('registrado_por')
        context['transferencias'] = self.object.transferencias.select_related(
            'contrato_origem', 'contrato_destino', 'registrado_por')
        return context


class FuncionarioUpdateView(DPBaseMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    model = Funcionario
    form_class = FuncionarioForm
    template_name = 'departamento_pessoal/funcionario_form.html'
    success_message = '🔄 Dados do funcionário atualizados com sucesso!'

    def get_queryset(self):
        qs = super().get_queryset().select_related('usuario', 'cargo', 'departamento', 'funcao', 'cliente')
        return self.apply_visibility(qs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_success_url(self):
        return reverse_lazy(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.pk},
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = f"Editar: {self.object.nome_completo}"
        context['filial_ativa'] = self.get_filial_ativa()
        return context

    def form_valid(self, form):
        form.instance._usuario_alocacao = self.request.user
        form.instance._data_alocacao = form.cleaned_data.get("data_alteracao_contrato")
        form.instance._obs_alocacao = form.cleaned_data.get("observacao_contrato") or ""
        cliente_antigo_id = form.initial.get('cliente')
        novo_cliente = form.cleaned_data.get('cliente')
        response = super().form_valid(form)

        if (novo_cliente.pk if novo_cliente else None) != cliente_antigo_id:
            trocar_contrato(self.object, novo_cliente, usuario=self.request.user,
                data_inicio=form.cleaned_data.get('data_alteracao_contrato'),
                observacao=form.cleaned_data.get('observacao_contrato') or
                            'Alterado via edição do cadastro')
        return response

class FuncionarioDeleteView(DPBaseMixin, DeleteView):
    """
    Exclusão/inativação de funcionário.
    Suporta ações via POST: 'inativar' ou 'excluir'.
    """
    permission_required = f'{APP_LABEL}.delete_funcionario'
    model = Funcionario
    template_name = 'departamento_pessoal/confirm_delete.html'
    context_object_name = 'funcionario'
    success_url = reverse_lazy('departamento_pessoal:lista_funcionarios')

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def form_valid(self, form):
        funcionario = self.get_object()
        action = self.request.POST.get('action')

        if action == 'inativar':
            funcionario.status = 'INATIVO'
            funcionario.save(update_fields=['status'])
            messages.warning(
                self.request,
                f"⚠️ O funcionário '{funcionario.nome_completo}' foi INATIVADO."
            )
            return redirect(self.success_url)

        nome_completo = funcionario.nome_completo
        response = super().form_valid(form)
        messages.error(
            self.request,
            f"🗑️ O funcionário '{nome_completo}' foi EXCLUÍDO PERMANENTEMENTE."
        )
        return response

# views.py
class TransferirContratoView(DPBaseMixin, FormView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    form_class = TransferenciaContratoForm
    template_name = 'departamento_pessoal/transferir_contrato.html'

    def dispatch(self, request, *args, **kwargs):
        self.funcionario = get_object_or_404(
            self.apply_visibility(Funcionario.objects.all()), pk=kwargs['pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        return super().get_context_data(funcionario=self.funcionario, **kwargs)

    def get_success_url(self):
        return reverse('departamento_pessoal:detalhe_funcionario',
                       args=[self.funcionario.pk]) + '#contratos-pane'

    def form_valid(self, form):
        destino = form.cleaned_data['cliente']
        if self.funcionario.cliente == destino:
            form.add_error('cliente', 'O funcionário já está neste contrato.')
            return self.form_invalid(form)

        trocar_contrato(
            self.funcionario, destino,
            data_inicio=form.cleaned_data['data_inicio'],
            usuario=self.request.user,
            observacao=form.cleaned_data.get('observacao', ''),
        )
        messages.success(self.request, f'{self.funcionario.nome_completo} transferido para {destino}.')
        return redirect(self.get_success_url())


# ═══════════════════════════════════════════════════════════════════════════════
# ADMISSÃO
# ═══════════════════════════════════════════════════════════════════════════════

class FuncionarioAdmissaoView(DPBaseMixin, SuccessMessageMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_funcionario'
    model = Funcionario
    form_class = AdmissaoForm
    template_name = 'departamento_pessoal/admissao_form.html'

    def get_queryset(self):
        return self.apply_visibility(super().get_queryset())

    def get_success_message(self, cleaned_data):
        return f"✅ Dados de admissão de '{self.object.nome_completo}' salvos com sucesso!"

    def get_success_url(self):
        return reverse(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.pk},
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        prefixo = 'Editar Admissão de' if self.object.data_admissao else 'Registrar Admissão para'
        context['titulo_pagina'] = f"{prefixo} {self.object.nome_completo}"
        context['filial_ativa'] = self.get_filial_ativa()
        return context


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD — DEPARTAMENTOS
# ═══════════════════════════════════════════════════════════════════════════════

class DepartamentoListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_departamento'
    model = Departamento
    template_name = 'departamento_pessoal/lista_departamento.html'
    context_object_name = 'departamentos'

    def get_queryset(self):
        qs = super().get_queryset().filter(ativo=True)
        return self.apply_visibility(qs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        return context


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
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = f"Editar Departamento: {self.object.nome}"
        return context


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD — CARGOS
# ═══════════════════════════════════════════════════════════════════════════════

class CargoListView(DPBaseMixin, ListView):
    permission_required = f'{APP_LABEL}.view_cargo'
    model = Cargo
    template_name = 'departamento_pessoal/lista_cargo.html'
    context_object_name = 'cargos'
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().filter(ativo=True)
        return self.apply_visibility(qs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filial_ativa'] = self.get_filial_ativa()
        return context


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
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = f"Editar Cargo: {self.object.nome}"
        return context


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD — DOCUMENTOS
# ═══════════════════════════════════════════════════════════════════════════════

class _DocumentoFilialScopedMixin(FilialAtivaMixin):
    """Garante que documentos só sejam acessados dentro da filial ativa."""

    def get_queryset(self):
        qs = super().get_queryset()
        filial = self.get_filial_ativa()

        if not filial and not self.request.user.is_superuser:
            raise PermissionDenied("Nenhuma filial selecionada.")

        if filial:
            qs = qs.filter(funcionario__filial=filial)
        return qs


class DocumentoListView(DPBaseMixin, _DocumentoFilialScopedMixin, ListView):
    permission_required = f'{APP_LABEL}.view_documento'
    model = Documento
    template_name = 'departamento_pessoal/lista_documentos.html'
    context_object_name = 'documentos'
    paginate_by = 20

    def get_queryset(self):
        filial = self.get_filial_ativa()
        if not filial:
            messages.error(self.request, "Selecione uma filial para ver os documentos.")
            return self.model.objects.none()

        queryset = Documento.objects.filter(
            funcionario__filial=filial
        ).select_related('funcionario', 'funcionario__cargo')

        tipo = self.request.GET.get('tipo', '')
        if tipo:
            queryset = queryset.filter(tipo_documento=tipo)

        query = self.request.GET.get('q', '')
        if query:
            queryset = queryset.filter(
                Q(funcionario__nome_completo__icontains=query) |
                Q(numero__icontains=query)
            )

        return queryset.order_by('funcionario__nome_completo', 'tipo_documento')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['tipos_documento'] = Documento.TIPO_CHOICES
        context['filial_ativa'] = self.get_filial_ativa()
        context['current_q'] = self.request.GET.get('q', '')
        context['current_tipo'] = self.request.GET.get('tipo', '')
        return context


class DocumentoCreateView(DPBaseMixin, FilialCreateMixin, CreateView):
    permission_required = f'{APP_LABEL}.add_documento'
    model = Documento
    form_class = DocumentoForm
    template_name = 'departamento_pessoal/documento_form.html'

    def get_initial(self):
        initial = super().get_initial()
        funcionario_pk = self.kwargs.get('funcionario_pk')
        if funcionario_pk:
            qs = Funcionario.objects.filter(pk=funcionario_pk)
            filial = self.get_filial_ativa()
            if filial:
                qs = qs.filter(filial=filial)
            funcionario = qs.first()
            if funcionario:
                initial['funcionario'] = funcionario
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        funcionario_pk = self.kwargs.get('funcionario_pk')
        if funcionario_pk:
            context['funcionario'] = Funcionario.objects.filter(pk=funcionario_pk).first()
        context['filial_ativa'] = self.get_filial_ativa()
        return context

    def form_valid(self, form):
        try:
            messages.success(self.request, '✅ Documento adicionado com sucesso.')
            return super().form_valid(form)
        except IntegrityError:
            form.add_error(
                None,
                'Este funcionário já possui um documento deste tipo com o mesmo número.',
            )
            return self.form_invalid(form)

    def get_success_url(self):
        return reverse(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.funcionario.pk},
        )


class DocumentoUpdateView(DPBaseMixin, _DocumentoFilialScopedMixin, UpdateView):
    permission_required = f'{APP_LABEL}.change_documento'
    model = Documento
    form_class = DocumentoForm
    template_name = 'departamento_pessoal/documento_form.html'

    def get_success_url(self):
        messages.success(self.request, '🔄 Documento atualizado com sucesso.')
        return reverse(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.funcionario.pk},
        )

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except IntegrityError:
            form.add_error(
                'tipo_documento',
                'Já existe outro registro deste tipo de documento para este funcionário.',
            )
            return self.form_invalid(form)


class DocumentoDeleteView(DPBaseMixin, _DocumentoFilialScopedMixin, DeleteView):
    permission_required = f'{APP_LABEL}.delete_documento'
    model = Documento
    template_name = 'departamento_pessoal/confirm_delete.html'
    context_object_name = 'documento'

    def get_success_url(self):
        messages.success(self.request, '🗑️ Documento excluído com sucesso.')
        return reverse_lazy(
            'departamento_pessoal:detalhe_funcionario',
            kwargs={'pk': self.object.funcionario.pk},
        )


# ═══════════════════════════════════════════════════════════════════════════════
# PAINEL DP — DASHBOARD
# ═══════════════════════════════════════════════════════════════════════════════

class PainelDPView(DPBaseMixin, TemplateView):
    permission_required = f'{APP_LABEL}.view_funcionario'
    template_name = 'departamento_pessoal/painel_dp.html'

    STATUS_CORES = {
        'ATIVO': '#10b981', 'FERIAS': '#f59e0b',
        'AFASTADO': '#64748b', 'INATIVO': '#ef4444',
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo_pagina'] = 'Painel de RH'

        filial = self.get_filial_ativa()
        context['filial_ativa'] = filial

        if not filial and not usuario_ve_todas_filiais(self.request.user):
            context['sem_filial'] = True
            messages.error(self.request, "Selecione uma filial para visualizar o painel.")
            return context

        funcionarios_qs = self.filter_queryset_by_filial(Funcionario.objects.all())
        departamentos_qs = self.filter_queryset_by_filial(Departamento.objects.filter(ativo=True))
        cargos_qs = self.filter_queryset_by_filial(Cargo.objects.filter(ativo=True))

        hoje = timezone.localdate()
        ativos = funcionarios_qs.filter(status='ATIVO')

        # --- KPIs ---
        context['total_funcionarios_ativos'] = ativos.count()
        context['total_departamentos'] = departamentos_qs.count()
        context['total_cargos'] = cargos_qs.count()
        context['admissoes_30_dias'] = funcionarios_qs.filter(
            data_admissao__range=(hoje - timedelta(days=30), hoje)
        ).count()
        context['salario_medio'] = (
            ativos.filter(salario__gt=0).aggregate(m=Avg('salario'))['m'] or 0
        )

        # --- Últimos cadastros (CORREÇÃO) ---
        context['ultimos_funcionarios'] = (
            funcionarios_qs.select_related('cargo', 'departamento')
            .order_by('-criado_em', '-data_admissao', '-pk')[:5]
        )

        # --- Por departamento (só os que têm ativos) ---
        por_depto = (
            departamentos_qs.annotate(
                total=Count('funcionarios', filter=Q(funcionarios__status='ATIVO'))
            ).filter(total__gt=0).values('nome', 'total').order_by('-total')
        )
        context['depto_labels'] = [d['nome'] for d in por_depto]
        context['depto_data'] = [d['total'] for d in por_depto]

        # --- Status (cor vinculada ao código, não à posição) ---
        status_map = dict(Funcionario.STATUS_CHOICES)
        por_status = funcionarios_qs.values('status').annotate(total=Count('id')).order_by('status')
        context['status_labels'] = [str(status_map.get(s['status'], s['status'])) for s in por_status]
        context['status_data'] = [s['total'] for s in por_status]
        context['status_cores'] = [self.STATUS_CORES.get(s['status'], '#94a3b8') for s in por_status]

        # --- Admissões nos últimos 12 meses ---
        inicio = (hoje.replace(day=1) - timedelta(days=335)).replace(day=1)
        por_mes = {
            (a['ano'], a['mes']): a['total']
            for a in funcionarios_qs.filter(data_admissao__range=(inicio, hoje))
            .annotate(ano=ExtractYear('data_admissao'), mes=ExtractMonth('data_admissao'))
            .values('ano', 'mes').annotate(total=Count('id'))
        }
        labels, data = [], []
        ano, mes = inicio.year, inicio.month
        for _ in range(12):  # preenche meses sem admissão com 0
            labels.append(f"{mes:02d}/{ano}")
            data.append(por_mes.get((ano, mes), 0))
            mes, ano = (1, ano + 1) if mes == 12 else (mes + 1, ano)
        context['admissoes_labels'] = labels
        context['admissoes_data'] = data

        context['pode_ver_tudo'] = self.pode_ver_tudo()
        return context



# ═══════════════════════════════════════════════════════════════════════════════
# EXPORTAÇÕES
# ═══════════════════════════════════════════════════════════════════════════════

class _BaseExportView(DPBaseMixin, View):
    permission_required = f'{APP_LABEL}.view_funcionario'

    def get_scoped_queryset(self):
        filial = self.get_filial_ativa()
        if not filial and not self.request.user.is_superuser:
            raise PermissionDenied("Nenhuma filial selecionada para exportar dados.")

        qs = Funcionario.objects.select_related('cargo', 'departamento', 'filial')
        if filial:
            qs = qs.filter(filial=filial)
        return qs


class ExportarFuncionariosExcelView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        funcionarios = (
            self.get_scoped_queryset()
            .select_related("cargo", "departamento", "funcao", "cliente", "filial")
            .all()
        )

        colunas = [
            ("Matrícula", 15),
            ("Nome Completo", 32),
            ("Sexo", 12),
            ("Data de Nascimento", 16),
            ("Idade", 8),
            ("Email Pessoal", 28),
            ("Telefone", 16),
            ("Cargo", 26),
            ("Função (SST)", 22),
            ("Departamento", 22),
            ("Cliente/Contrato", 24),
            ("Filial", 20),
            ("Data de Admissão", 16),
            ("Data de Demissão", 16),
            ("Tempo de Empresa (anos)", 12),
            ("Salário", 14),
            ("Status", 14),
        ]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Funcionários"

        # ── Estilos ──────────────────────────────────────────────────────────
        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True, size=11, name="Calibri")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin = Side(style="thin", color="B7B7B7")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)

        status_fill = {
            "Ativo": PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid"),
            "Inativo": PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid"),
            "Férias": PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid"),
            "Afastado": PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid"),
        }
        status_font = {
            "Ativo": Font(color="006100", bold=True),
            "Inativo": Font(color="9C0006", bold=True),
            "Férias": Font(color="9C6500", bold=True),
            "Afastado": Font(color="595959", bold=True),
        }

        # ── Cabeçalho ────────────────────────────────────────────────────────
        for col_idx, (titulo, largura) in enumerate(colunas, start=1):
            cell = ws.cell(row=1, column=col_idx, value=titulo)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
            cell.border = border
            ws.column_dimensions[get_column_letter(col_idx)].width = largura

        ws.row_dimensions[1].height = 28
        ws.freeze_panes = "A2"

        hoje = date.today()

        def calc_tempo_empresa(admissao, demissao):
            if not admissao:
                return None
            fim = demissao or hoje
            dias = (fim - admissao).days
            return round(dias / 365.25, 1)

        # ── Linhas de dados ──────────────────────────────────────────────────
        linha = 2
        for f in funcionarios:
            status_display = f.get_status_display()

            valores = [
                f.matricula,
                f.nome_completo,
                f.get_sexo_display() if f.sexo else "-",
                f.data_nascimento.strftime("%d/%m/%Y") if f.data_nascimento else "-",
                f.idade if f.idade is not None else "-",
                f.email_pessoal or "-",
                f.telefone or "-",
                f.cargo.nome if f.cargo else "-",
                f.funcao.nome if getattr(f, "funcao", None) else "-",
                f.departamento.nome if f.departamento else "-",
                f.cliente.nome if getattr(f, "cliente", None) else "-",
                f.filial.nome if getattr(f, "filial", None) else "-",
                f.data_admissao.strftime("%d/%m/%Y") if f.data_admissao else "-",
                f.data_demissao.strftime("%d/%m/%Y") if f.data_demissao else "-",
                calc_tempo_empresa(f.data_admissao, f.data_demissao) or "-",
                float(f.salario) if f.salario is not None else 0,
                status_display,
            ]

            for col_idx, valor in enumerate(valores, start=1):
                cell = ws.cell(row=linha, column=col_idx, value=valor)
                cell.border = border
                cell.alignment = Alignment(vertical="center")

                # Coluna Salário → formato moeda
                if col_idx == 16:
                    cell.number_format = 'R$ #,##0.00'
                    cell.alignment = Alignment(horizontal="right", vertical="center")

                # Coluna Idade / Tempo de Empresa → centralizado
                if col_idx in (5, 15):
                    cell.alignment = Alignment(horizontal="center", vertical="center")

                # Coluna Status → cor condicional
                if col_idx == 17 and status_display in status_fill:
                    cell.fill = status_fill[status_display]
                    cell.font = status_font[status_display]
                    cell.alignment = Alignment(horizontal="center", vertical="center")

            # Zebra striping (linhas pares levemente cinza)
            if linha % 2 == 0:
                for col_idx in range(1, len(colunas) + 1):
                    c = ws.cell(row=linha, column=col_idx)
                    if not c.fill or c.fill.start_color.rgb in (None, "00000000"):
                        c.fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")

            linha += 1

        # ── Rodapé com totais ────────────────────────────────────────────────
        total_linha = linha + 1
        ws.cell(row=total_linha, column=1, value="Total de Funcionários:").font = Font(bold=True)
        ws.cell(row=total_linha, column=2, value=funcionarios.count()).font = Font(bold=True)

        ws.auto_filter.ref = f"A1:{get_column_letter(len(colunas))}{linha - 1}"

        # ── Resposta HTTP ────────────────────────────────────────────────────
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = 'attachment; filename="relatorio_funcionarios.xlsx"'
        wb.save(response)
        return response

class ExportarFuncionariosPDFView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        funcionarios = (
            self.get_scoped_queryset()
            .filter(status='ATIVO')
            .select_related("cargo", "departamento", "funcao", "cliente", "filial")
        )

        hoje = date.today()

        def calc_tempo_empresa(admissao):
            if not admissao:
                return None
            dias = (hoje - admissao).days
            return round(dias / 365.25, 1)

        # Pré-calcula campos derivados para uso no template
        for f in funcionarios:
            f.tempo_empresa = calc_tempo_empresa(f.data_admissao)

        context = {
            'funcionarios': funcionarios,
            'total_funcionarios': funcionarios.count(),
            'data_emissao': timezone.now().strftime('%d/%m/%Y às %H:%M'),
            'filial_ativa': self.get_filial_ativa(),
        }
        html_string = render_to_string(
            'departamento_pessoal/relatorio_funcionarios_pdf.html', context
        )
        pdf_file = HTML(
            string=html_string, base_url=request.build_absolute_uri()
        ).write_pdf()

        response = HttpResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = 'attachment; filename="relatorio_funcionarios.pdf"'
        return response

class ExportarFuncionariosWordView(_BaseExportView):
    def get(self, request, *args, **kwargs):
        funcionarios = self.get_scoped_queryset().filter(status='ATIVO')

        document = PyDocxDocument()
        document.add_heading('Relatório de Colaboradores Ativos', level=1)

        nome_filial = funcionarios.first().filial.nome if funcionarios.exists() else 'N/A'
        document.add_paragraph(f"Filial: {nome_filial}")
        document.add_paragraph(f"Data de Emissão: {timezone.now().strftime('%d/%m/%Y às %H:%M')}")
        document.add_paragraph(f"Total de Colaboradores Listados: {len(funcionarios)}")
        document.add_paragraph()

        colunas = ['Matrícula', 'Nome Completo', 'Cargo', 'Departamento', 'Data de Admissão']
        tabela = document.add_table(rows=1, cols=len(colunas))
        tabela.style = 'Table Grid'

        for i, nome_coluna in enumerate(colunas):
            cell = tabela.rows[0].cells[i]
            cell.text = nome_coluna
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
        document.save(buffer)
        buffer.seek(0)

        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
        response['Content-Disposition'] = 'attachment; filename="relatorio_colaboradores_ativos.docx"'
        return response


# ═══════════════════════════════════════════════════════════════════════════════
# IMPORTAÇÃO EM MASSA (serviço novo)
# ═══════════════════════════════════════════════════════════════════════════════

@app_permission_required(APP_LABEL)
def download_modelo_funcionarios_view(request):
    """Gera e retorna planilha modelo para download."""
    filial = getattr(request.user, 'filial_ativa', None)
    buffer = gerar_planilha_modelo(filial)

    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_importacao_funcionarios.xlsx"'
    return response


@app_permission_required(APP_LABEL)
def importacao_massa_funcionarios_view(request):
    """Upload e processamento da planilha de funcionários."""
    
    # Verificação de permissão
    if not request.user.has_perm(f'{APP_LABEL}.add_funcionario'):
        messages.error(request, "Você não tem permissão para importar funcionários.")
        return redirect('departamento_pessoal:lista_funcionarios')

    # Verificação de filial ANTES do POST (evita confusão)
    filial = getattr(request.user, 'filial_ativa', None)
    if not filial and not request.user.is_superuser:
        messages.error(
            request,
            "Nenhuma filial ativa. Selecione uma filial no menu superior antes de importar."
        )
        return redirect('departamento_pessoal:lista_funcionarios')

    if request.method == 'POST':
        form = ImportacaoMassaFuncionarioForm(request.POST, request.FILES)
        
        if form.is_valid():
            try:
                arquivo = form.cleaned_data['arquivo']
                resultado = processar_planilha(arquivo, filial)

                # Mensagem de sucesso/erro baseada no resultado
                if resultado.get('sucessos', 0) > 0:
                    messages.success(
                        request,
                        f"✅ {resultado['sucessos']} funcionário(s) importado(s) com sucesso."
                    )
                if resultado.get('erros', 0) > 0:
                    messages.warning(
                        request,
                        f"⚠️ {resultado['erros']} linha(s) com erro. Verifique o relatório abaixo."
                    )

                return render(
                    request,
                    'departamento_pessoal/importacao_massa_resultado.html',
                    {
                        'resultado': resultado,
                        'form': ImportacaoMassaFuncionarioForm()
                    },
                )
            except Exception as e:
                import logging
                logger = logging.getLogger(__name__)
                logger.exception("Erro ao processar planilha de funcionários")
                messages.error(
                    request,
                    f"Erro ao processar planilha: {str(e)}"
                )
                # Cai pro render com o form (preserva os dados)
        else:
            # Form inválido — mostra erros no template
            messages.error(
                request,
                "Erro no formulário. Verifique os campos abaixo."
            )
    else:
        form = ImportacaoMassaFuncionarioForm()

    return render(
        request,
        'departamento_pessoal/importacao_massa.html',
        {'form': form},
    )

class FuncionarioHistoricoView(DPBaseMixin, DetailView):
    permission_required = f'{APP_LABEL}.view_all_departamento_pessoal'
    model = Funcionario
    template_name = 'departamento_pessoal/historico_funcionario.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['historico'] = self.object.history.all().select_related('history_user')
        return context

