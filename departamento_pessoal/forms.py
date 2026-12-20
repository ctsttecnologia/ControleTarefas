
# departamento_pessoal/forms.py
from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from cliente.models import Cliente
from seguranca_trabalho.models import Funcao
from .models import Cargo, Departamento, Documento, Funcionario

User = get_user_model()

PERM_VIEW_SALARIO = 'departamento_pessoal.view_salario'
FOTO_MAX_MB = 5
ANEXO_MAX_MB = 10
FOTO_TIPOS = {'image/jpeg', 'image/png'}
ANEXO_EXTS = {'pdf', 'jpg', 'jpeg', 'png'}
DATE_WIDGET = dict(format='%Y-%m-%d', attrs={'type': 'date'})


# =============================================================================
# Helpers de escopo / segurança
# =============================================================================
def _tem_campo(model, nome):
    return any(f.name == nome for f in model._meta.get_fields())


def _filial_ativa(request):
    """Resolve a filial ativa (middleware → usuário). None = sem escopo."""
    if request is None:
        return None
    for fonte in (request, getattr(request, 'user', None)):
        filial = getattr(fonte, 'filial_ativa', None)
        if filial:
            return filial
    return None


def _escopar(qs, filial, campo='filial'):
    """Restringe à filial. Sem filial → vazio. Model sem campo filial → global."""
    if filial is None:
        return qs.none()
    if _tem_campo(qs.model, campo):
        return qs.filter(**{campo: filial})
    return qs


def _pode_ver_salario(user):
    return bool(user and user.is_authenticated and
                (user.is_superuser or user.has_perm(PERM_VIEW_SALARIO)))


def _ext(nome):
    return nome.rsplit('.', 1)[-1].lower() if '.' in nome else ''


def _validar_tamanho(arquivo, max_mb):
    if arquivo and arquivo.size > max_mb * 1024 * 1024:
        raise forms.ValidationError(f'Arquivo maior que {max_mb} MB.')


class BootstrapMixin:
    """Aplica classes Bootstrap sem sobrescrever as já definidas."""
    def _aplicar_bootstrap(self):
        for field in self.fields.values():
            w = field.widget
            if isinstance(w, forms.HiddenInput):
                continue
            if isinstance(w, forms.CheckboxInput):
                w.attrs.setdefault('class', 'form-check-input')
            elif isinstance(w, forms.Select):
                w.attrs.setdefault('class', 'form-select')
            else:
                w.attrs.setdefault('class', 'form-control')


# =============================================================================
# Modelos de apoio
# =============================================================================
class DepartamentoForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Departamento
        fields = ['registro', 'nome', 'centro_custo', 'ativo']
        widgets = {
            'registro': forms.TextInput(attrs={'placeholder': 'Ex: 000'}),
            'nome': forms.TextInput(attrs={'placeholder': 'Ex: Contabilidade'}),
            'centro_custo': forms.TextInput(attrs={'placeholder': 'Ex: 101.02'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._aplicar_bootstrap()


class CargoForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Cargo
        fields = ['nome', 'cbo', 'descricao', 'ativo']
        widgets = {'descricao': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._aplicar_bootstrap()


# =============================================================================
# Funcionário
# =============================================================================
class ClienteChoiceField(forms.ModelChoiceField):
    """Mostra 'Nome Fantasia — Filial' nas opções."""
    def label_from_instance(self, obj):
        return obj.nome_com_filial


class FuncionarioForm(BootstrapMixin, forms.ModelForm):
    funcao = forms.ModelChoiceField(
        queryset=Funcao.objects.none(), required=False, label='Função (SST)',
        help_text='Função desempenhada para fins de SST e Matriz de EPI.',
    )
    cliente = ClienteChoiceField(
        queryset=Cliente.objects.none(), label='Cliente / Contrato',
        empty_label='Selecione um cliente...',
    )
    data_alteracao_contrato = forms.DateField(
        label='Data da alteração de contrato', required=False,
        widget=forms.DateInput(**DATE_WIDGET),
        help_text='Preencha apenas se trocar o Cliente/Contrato. Padrão: hoje.',
    )
    observacao_contrato = forms.CharField(
        label='Motivo da alteração', required=False, max_length=255,
    )

    class Meta:
        model = Funcionario
        fields = [
            'foto_3x4', 'nome_completo', 'data_nascimento', 'email_pessoal',
            'telefone', 'sexo', 'usuario', 'matricula', 'departamento',
            'cargo', 'funcao', 'cliente', 'data_admissao', 'salario',
            'status', 'data_demissao',
        ]
        widgets = {
            'data_nascimento': forms.DateInput(**DATE_WIDGET),
            'data_admissao': forms.DateInput(**DATE_WIDGET),
            'data_demissao': forms.DateInput(**DATE_WIDGET),
            'foto_3x4': forms.FileInput(attrs={'accept': 'image/jpeg,image/png'}),
        }

    def __init__(self, *args, request=None, **kwargs):
        super().__init__(*args, **kwargs)
        if request is None or not request.user.is_authenticated:
            raise ValueError('FuncionarioForm exige request autenticado.')
        self.request = request
        self.filial = _filial_ativa(request)

        # Salário: sem permissão o campo não existe (não exibe, não aceita POST)
        if not _pode_ver_salario(request.user):
            self.fields.pop('salario', None)

        # Selects restritos à filial ativa
        self.fields['departamento'].queryset = _escopar(
            Departamento.objects.filter(ativo=True).order_by('nome'), self.filial)
        self.fields['cargo'].queryset = _escopar(
            Cargo.objects.filter(ativo=True).order_by('nome'), self.filial)
        self.fields['funcao'].queryset = _escopar(
            Funcao.objects.filter(ativo=True).order_by('nome'), self.filial)
        self.fields['cliente'].queryset = _escopar(
            Cliente.objects.select_related('filial').order_by('nome'), self.filial)

        self._configurar_usuario()
        self._aplicar_bootstrap()

    # ── usuário do sistema ────────────────────────────────────
    def _usuarios_da_filial(self):
        qs = User.objects.filter(is_active=True)
        if self.request.user.is_superuser:
            return qs
        if self.filial is None:
            return qs.none()
        if _tem_campo(User, 'filiais_permitidas'):
            return qs.filter(filiais_permitidas=self.filial).distinct()
        if _tem_campo(User, 'filial_ativa'):
            return qs.filter(filial_ativa=self.filial)
        return qs.none()

    def _configurar_usuario(self):
        campo = self.fields['usuario']
        if self.instance.pk and self.instance.usuario_id:
            campo.disabled = True
            campo.queryset = User.objects.filter(pk=self.instance.usuario_id)
            campo.help_text = 'Não é possível alterar o usuário de um funcionário já vinculado.'
            return

        # _base_manager: considera vínculos de TODAS as filiais
        vinculados = (Funcionario._base_manager.exclude(usuario__isnull=True)
                      .exclude(pk=self.instance.pk).values('usuario_id'))
        campo.queryset = (self._usuarios_da_filial()
                          .exclude(pk__in=vinculados).order_by('username'))
        campo.empty_label = 'Selecione um usuário do sistema para vincular'
        if self.instance.pk:
            campo.help_text = 'Este funcionário ainda não possui usuário vinculado.'

    # ── validações de campo (mensagens neutras: sem dados de terceiros) ──
    def _outros(self):
        return Funcionario._base_manager.exclude(pk=self.instance.pk)

    def clean_foto_3x4(self):
        foto = self.cleaned_data.get('foto_3x4')
        if foto and hasattr(foto, 'content_type'):  # só arquivo novo
            _validar_tamanho(foto, FOTO_MAX_MB)
            if foto.content_type not in FOTO_TIPOS or _ext(foto.name) not in {'jpg', 'jpeg', 'png'}:
                raise forms.ValidationError('Formato inválido. Use JPG ou PNG.')
        return foto

    def clean_usuario(self):
        usuario = self.cleaned_data.get('usuario')
        if usuario and self._outros().filter(usuario=usuario).exists():
            raise forms.ValidationError('Usuário indisponível para vínculo.')
        return usuario

    def clean_matricula(self):
        m = (self.cleaned_data.get('matricula') or '').strip()
        if m and self._outros().filter(matricula=m).exists():
            raise forms.ValidationError('Matrícula indisponível.')
        return m

    def clean_email_pessoal(self):
        e = (self.cleaned_data.get('email_pessoal') or '').strip().lower() or None
        if e and self._outros().filter(email_pessoal__iexact=e).exists():
            raise forms.ValidationError('E-mail indisponível.')
        return e

    # ── validações gerais ─────────────────────────────────────
    def clean(self):
        cleaned = super().clean()
        if self.filial is None:
            raise forms.ValidationError('Selecione uma filial ativa antes de salvar.')

        hoje = timezone.localdate()
        nasc = cleaned.get('data_nascimento')
        admissao = cleaned.get('data_admissao')
        demissao = cleaned.get('data_demissao')

        if nasc and nasc >= hoje:
            self.add_error('data_nascimento', 'Data de nascimento inválida.')
        if admissao and demissao and demissao < admissao:
            self.add_error('data_demissao', 'A demissão não pode ser anterior à admissão.')
        if cleaned.get('status') == 'ATIVO' and demissao:
            cleaned['data_demissao'] = None

        data = cleaned.get('data_alteracao_contrato')
        if data and 'cliente' in self.changed_data:
            if data > hoje:
                self.add_error('data_alteracao_contrato', 'A data não pode ser futura.')
            if admissao and data < admissao:
                self.add_error('data_alteracao_contrato', 'A data não pode ser anterior à admissão.')
            if self.instance.pk:
                atual = self.instance.alocacoes.filter(data_fim__isnull=True).first()
                if atual and data < atual.data_inicio:
                    self.add_error('data_alteracao_contrato',
                                   f'A data deve ser igual ou posterior a {atual.data_inicio:%d/%m/%Y}.')
        return cleaned


class TransferenciaContratoForm(BootstrapMixin, forms.Form):
    cliente = ClienteChoiceField(queryset=Cliente.objects.none(), label='Novo contrato')
    data_inicio = forms.DateField(label='Início no novo contrato',
                                  widget=forms.DateInput(**DATE_WIDGET))
    observacao = forms.CharField(required=False, max_length=255)

    def __init__(self, *args, request=None, funcionario=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.funcionario = funcionario
        qs = _escopar(Cliente.objects.select_related('filial'), _filial_ativa(request))
        if _tem_campo(Cliente, 'estatus'):
            qs = qs.filter(estatus=True)
        self.fields['cliente'].queryset = qs.order_by('nome')
        self._aplicar_bootstrap()

    def clean_data_inicio(self):
        data = self.cleaned_data['data_inicio']
        if data > timezone.localdate():
            raise forms.ValidationError('A data não pode ser futura.')
        f = self.funcionario
        if f and f.data_admissao and data < f.data_admissao:
            raise forms.ValidationError('A data não pode ser anterior à admissão.')
        return data

    def clean_cliente(self):
        cliente = self.cleaned_data['cliente']
        f = self.funcionario
        if f and f.cliente_id == cliente.pk:
            raise forms.ValidationError('O funcionário já está neste contrato.')
        return cliente


# =============================================================================
# Documentos
# =============================================================================
class DocumentoForm(BootstrapMixin, forms.ModelForm):
    """Campos exibidos conforme o tipo (JS no template); validação no servidor."""

    CAMPOS_POR_TIPO = {
        'CPF': ['numero'],
        'RG': ['numero', 'data_emissao', 'orgao_expedidor', 'uf_expedidor',
               'rg_nome_pai', 'rg_nome_mae', 'rg_naturalidade'],
        'CNH': ['numero', 'cnh_categoria', 'cnh_numero_registro', 'data_emissao',
                'data_validade', 'cnh_primeira_habilitacao', 'orgao_expedidor',
                'uf_expedidor', 'cnh_observacoes_detran'],
        'CTPS': ['numero', 'ctps_serie', 'ctps_uf', 'ctps_digital', 'data_emissao'],
        'PIS': ['numero'],
        'TITULO': ['numero', 'titulo_zona', 'titulo_secao', 'titulo_municipio', 'uf_expedidor'],
        'RESERVISTA': ['numero', 'reservista_categoria', 'reservista_regiao_militar',
                       'orgao_expedidor', 'uf_expedidor'],
        'CERTIDAO_NASC': ['numero', 'data_emissao', 'orgao_expedidor', 'uf_expedidor'],
        'CERTIDAO_CAS': ['numero', 'data_emissao', 'orgao_expedidor', 'uf_expedidor'],
        'PASSAPORTE': ['numero', 'data_emissao', 'data_validade', 'passaporte_pais_emissao'],
        'RNE': ['numero', 'data_emissao', 'data_validade', 'orgao_expedidor'],
        'REGISTRO_CLASSE': ['numero', 'registro_orgao', 'registro_especialidade',
                            'data_emissao', 'data_validade', 'uf_expedidor'],
        'CERTIFICADO': ['certificado_nivel', 'certificado_curso',
                        'certificado_instituicao', 'data_emissao'],
        'ASO': ['aso_tipo_exame', 'aso_apto', 'aso_medico_nome',
                'aso_medico_crm', 'data_emissao', 'aso_proximo_exame'],
        'NR': ['nr_numero', 'nr_carga_horaria', 'nr_instituicao',
               'data_emissao', 'data_validade'],
        'COMPROVANTE_END': ['data_emissao'],
        'COMP_ESCOLAR': ['certificado_nivel', 'certificado_instituicao', 'data_emissao'],
        'OUTRO': ['numero', 'outro_descricao', 'data_emissao', 'data_validade'],
    }
    SEMPRE = {'funcionario', 'tipo_documento', 'observacoes', 'anexo'}

    class Meta:
        model = Documento
        fields = [
            'funcionario', 'tipo_documento', 'numero', 'data_emissao', 'data_validade',
            'orgao_expedidor', 'uf_expedidor', 'observacoes', 'anexo',
            'rg_nome_pai', 'rg_nome_mae', 'rg_naturalidade',
            'cnh_categoria', 'cnh_numero_registro', 'cnh_primeira_habilitacao',
            'cnh_observacoes_detran',
            'ctps_serie', 'ctps_uf', 'ctps_digital',
            'titulo_zona', 'titulo_secao', 'titulo_municipio',
            'reservista_categoria', 'reservista_regiao_militar',
            'registro_orgao', 'registro_especialidade',
            'aso_tipo_exame', 'aso_apto', 'aso_medico_nome', 'aso_medico_crm',
            'aso_proximo_exame',
            'nr_numero', 'nr_carga_horaria', 'nr_instituicao',
            'certificado_nivel', 'certificado_curso', 'certificado_instituicao',
            'passaporte_pais_emissao',
            'outro_descricao',
        ]
        widgets = {
            'data_emissao': forms.DateInput(**DATE_WIDGET),
            'data_validade': forms.DateInput(**DATE_WIDGET),
            'cnh_primeira_habilitacao': forms.DateInput(**DATE_WIDGET),
            'aso_proximo_exame': forms.DateInput(**DATE_WIDGET),
            'observacoes': forms.Textarea(attrs={'rows': 3}),
            'anexo': forms.FileInput(attrs={'accept': '.pdf,.jpg,.jpeg,.png'}),
        }

    def __init__(self, *args, funcionarios_qs=None, **kwargs):
        initial = kwargs.get('initial') or {}
        super().__init__(*args, **kwargs)

        # Sem queryset escopado explícito → nenhum funcionário (nunca o manager cru)
        qs = funcionarios_qs if funcionarios_qs is not None else Funcionario.objects.none()
        self.fields['funcionario'].queryset = qs.order_by('nome_completo')
        self.fields['funcionario'].empty_label = 'Selecione um funcionário'
        if initial.get('funcionario'):
            self.fields['funcionario'].widget = forms.HiddenInput()

        especificos = {c for lista in self.CAMPOS_POR_TIPO.values() for c in lista}
        for campo in especificos & set(self.fields):
            self.fields[campo].required = False

        self._aplicar_bootstrap()

    def clean_anexo(self):
        anexo = self.cleaned_data.get('anexo')
        if anexo and hasattr(anexo, 'content_type'):
            _validar_tamanho(anexo, ANEXO_MAX_MB)
            if _ext(anexo.name) not in ANEXO_EXTS:
                raise forms.ValidationError('Formato inválido. Use PDF, JPG ou PNG.')
            cabecalho = anexo.read(8)
            anexo.seek(0)
            if not (cabecalho.startswith(b'%PDF') or cabecalho.startswith(b'\xff\xd8\xff')
                    or cabecalho.startswith(b'\x89PNG')):
                raise forms.ValidationError('Conteúdo do arquivo não corresponde ao formato.')
        return anexo

    def clean(self):
        cleaned = super().clean()
        tipo = cleaned.get('tipo_documento')
        permitidos = set(self.CAMPOS_POR_TIPO.get(tipo, [])) | self.SEMPRE

        # Descarta campos que não pertencem ao tipo (evita lixo/dado sensível oculto)
        for campo in set(self.fields) - permitidos:
            if campo in cleaned and not isinstance(self.fields[campo], forms.BooleanField):
                cleaned[campo] = None

        if 'numero' in permitidos and not cleaned.get('numero'):
            self.add_error('numero', 'Informe o número do documento.')

        emissao, validade = cleaned.get('data_emissao'), cleaned.get('data_validade')
        if emissao and emissao > timezone.localdate():
            self.add_error('data_emissao', 'A data de emissão não pode ser futura.')
        if emissao and validade and validade < emissao:
            self.add_error('data_validade', 'A validade não pode ser anterior à emissão.')
        return cleaned


# =============================================================================
# Admissão (dados contratuais)
# =============================================================================
class AdmissaoForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Funcionario
        fields = ['matricula', 'cargo', 'departamento', 'data_admissao',
                  'salario', 'status', 'data_demissao']
        widgets = {
            'data_admissao': forms.DateInput(**DATE_WIDGET),
            'data_demissao': forms.DateInput(**DATE_WIDGET),
        }

    def __init__(self, *args, request=None, **kwargs):
        super().__init__(*args, **kwargs)
        if request is None or not request.user.is_authenticated:
            raise ValueError('AdmissaoForm exige request autenticado.')
        self.filial = _filial_ativa(request)

        if not _pode_ver_salario(request.user):
            self.fields.pop('salario', None)

        self.fields['cargo'].queryset = _escopar(
            Cargo.objects.filter(ativo=True).order_by('nome'), self.filial)
        self.fields['departamento'].queryset = _escopar(
            Departamento.objects.filter(ativo=True).order_by('nome'), self.filial)

        self.fields['data_demissao'].help_text = "Preencha apenas se o status for 'Inativo'."
        self.fields['matricula'].help_text = 'Deixe em branco para geração automática.'
        self._aplicar_bootstrap()

    def clean_matricula(self):
        m = (self.cleaned_data.get('matricula') or '').strip()
        if m and Funcionario._base_manager.filter(matricula=m).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('Matrícula indisponível.')
        return m

    def clean(self):
        cleaned = super().clean()
        if self.filial is None:
            raise forms.ValidationError('Selecione uma filial ativa antes de salvar.')
        admissao, demissao = cleaned.get('data_admissao'), cleaned.get('data_demissao')
        if admissao and demissao and demissao < admissao:
            self.add_error('data_demissao', 'A demissão não pode ser anterior à admissão.')
        if cleaned.get('status') == 'ATIVO':
            cleaned['data_demissao'] = None
        return cleaned


# =============================================================================
# Importação de planilhas
# =============================================================================
def _validar_planilha(arquivo, exts, max_mb):
    ext = _ext(arquivo.name)
    if ext not in exts:
        raise forms.ValidationError(f"Formato inválido. Envie: {', '.join('.' + e for e in exts)}.")
    _validar_tamanho(arquivo, max_mb)
    cabecalho = arquivo.read(4)
    arquivo.seek(0)
    if ext == 'xlsx' and cabecalho != b'PK\x03\x04':  # xlsx é um ZIP
        raise forms.ValidationError('Arquivo .xlsx inválido ou corrompido.')
    if ext == 'csv' and b'\x00' in cabecalho:          # binário disfarçado
        raise forms.ValidationError('Arquivo .csv inválido.')
    return arquivo


class UploadFuncionariosForm(forms.Form):
    arquivo = forms.FileField(
        label='Selecione a planilha (.xlsx ou .csv)',
        widget=forms.FileInput(attrs={'accept': '.xlsx,.csv', 'class': 'form-control'}),
    )

    def clean_arquivo(self):
        return _validar_planilha(self.cleaned_data['arquivo'], ('xlsx', 'csv'), 10)


class ImportacaoMassaFuncionarioForm(forms.Form):
    arquivo = forms.FileField(
        label=_('Planilha Excel (.xlsx)'),
        help_text=_('Envie o arquivo .xlsx preenchido com base no modelo.'),
        widget=forms.FileInput(attrs={'accept': '.xlsx', 'class': 'form-control'}),
    )

    def clean_arquivo(self):
        return _validar_planilha(self.cleaned_data['arquivo'], ('xlsx',), 5)

