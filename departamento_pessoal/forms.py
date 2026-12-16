# departamento_pessoal/forms.py 

from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone
from cliente.models import Cliente
from seguranca_trabalho.models import Funcao
from .models import Funcionario, Documento, Cargo, Departamento
from django.utils.translation import gettext_lazy as _

User = get_user_model()

# --- Formulários para Modelos de Apoio (Cargo e Departamento) ---

class DepartamentoForm(forms.ModelForm):
    class Meta:
        model = Departamento
        fields = ['registro', 'nome', 'centro_custo', 'ativo']

    def __init__(self, *args, **kwargs):
        # A lógica complexa de __init__ para filtrar o queryset não é mais necessária.
        super().__init__(*args, **kwargs)
        
        # Podemos manter a estilização dos widgets
        self.fields['registro'].widget.attrs.update({'placeholder': 'Ex: 000'})
        self.fields['nome'].widget.attrs.update({'placeholder': 'Ex: Contabilidade'})
        self.fields['centro_custo'].widget.attrs.update({'placeholder': 'Ex: 101.02'})

class CargoForm(forms.ModelForm):
    class Meta:
        model = Cargo
        fields = ['nome', 'cbo', 'descricao', 'ativo']
        widgets = {
            'nome': forms.TextInput(attrs={'class': 'form-control'}),
            'cbo': forms.TextInput(attrs={'class': 'form-control'}),
            'descricao': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'ativo': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }


# --- Formulário Principal de Funcionário ---

class ClienteChoiceField(forms.ModelChoiceField):
    """Select que mostra 'Nome Fantasia — Filial' nas opções."""
    def label_from_instance(self, obj):
        return obj.nome_com_filial

class FuncionarioForm(forms.ModelForm):
    def __init__(self, *args, request=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.request = request
        if request and not (
            request.user.is_superuser
            or request.user.has_perm('departamento_pessoal.view_salario')
        ):
            self.fields.pop('salario', None)

        if "usuario" in self.fields:
            vinculados = (
                Funcionario._base_manager
                .exclude(usuario__isnull=True)
                .exclude(pk=self.instance.pk)
                .values_list("usuario_id", flat=True)
            )
            self.fields["usuario"].queryset = (
                User.objects.filter(is_active=True).exclude(pk__in=vinculados)
            )

    funcao = forms.ModelChoiceField(
        queryset=Funcao.objects.filter(ativo=True),
        required=False, # Torna o campo não obrigatório
        label="Função (SST)",
        help_text="Função desempenhada para fins de SST e Matriz de EPI."
    )
    cliente = ClienteChoiceField(
        queryset=Cliente.objects.select_related('filial').order_by('nome'),
        label='Cliente / Filial',
        widget=forms.Select(attrs={'class': 'form-select'}),
        empty_label='Selecione um cliente...',
    )
    data_alteracao_contrato = forms.DateField(
        label="Data da alteração de contrato",
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}, format="%Y-%m-%d"),
        help_text="Preencha apenas se trocar o Cliente/Contrato. Padrão: hoje.",
    )
    observacao_contrato = forms.CharField(
        label="Motivo da alteração",
        required=False,
        max_length=255,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = Funcionario
        # Lista todos os campos que o usuário pode preencher no formulário
        fields = [
            'foto_3x4', 'nome_completo', 'data_nascimento', 'email_pessoal', 
            'telefone', 'sexo', 'usuario', 'matricula', 'departamento', 
            'cargo', 'funcao', 'cliente', 'data_admissao', 'salario', 
            'status', 'data_demissao',
        ]
        # Aplica widgets para usar as classes do Bootstrap e tipos de input corretos
        widgets = {
            'data_nascimento': forms.DateInput(
                format='%Y-%m-%d',
                attrs={'type': 'date'}
            ),
            'data_admissao': forms.DateInput(
                format='%Y-%m-%d',
                attrs={'type': 'date'}
            ),
            'data_demissao': forms.DateInput(
                format='%Y-%m-%d',
                attrs={'type': 'date'}
            ),
        }

    def __init__(self, *args, **kwargs):
        request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        # ✅ Usa o usuário do request (Django)
        user = request.user if request and hasattr(request, 'user') else None

        # Se usuário tem permissão global, mostra todos
        if user and user.is_authenticated and user.has_perm('cliente.view_all_cliente'):
            # Tenta bypass; se não existir, cai no manager padrão
            bypass = getattr(Cliente.objects, 'all_filiais', None)
            qs = bypass().select_related('filial') if bypass else Cliente.objects.select_related('filial')
        else:
            qs = Cliente.objects.select_related('filial')
        
        self.fields['cliente'].queryset = qs.order_by('filial__nome', 'nome')

        if request and hasattr(request, 'user') and hasattr(request.user, 'filial_ativa'):
            filial_ativa = request.user.filial_ativa
            if filial_ativa:
                self.fields['funcao'].queryset = Funcao.objects.filter(
                    filial=filial_ativa, ativo=True
                )

        # Aplica a classe .form-control ou .form-select a todos os campos para consistência
        for field_name, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.update({'class': 'form-check-input'})
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs.update({'class': 'form-select'})
            elif not isinstance(field.widget, forms.DateInput): # DateInput já foi customizado
                field.widget.attrs.update({'class': 'form-control'})

        # Lógica inteligente para o campo 'usuario'
        editando = self.instance and self.instance.pk
        ja_tem_usuario = editando and self.instance.usuario_id

        if ja_tem_usuario:
            # Editando e já tem usuário → bloqueia alteração
            self.fields['usuario'].disabled = True
            self.fields['usuario'].help_text = (
                'Não é possível alterar o usuário de um funcionário que já possui vínculo.'
            )
        else:
            # Criando OU editando sem usuário vinculado → permite escolher
            usuarios_livres = User.objects.exclude(
                pk__in=Funcionario.objects.filter(
                    usuario__isnull=False
                ).values_list('usuario_id', flat=True)
            ).order_by('username')

            self.fields['usuario'].queryset = usuarios_livres
            self.fields['usuario'].empty_label = "Selecione um Usuário do sistema para vincular"

            if editando:
                self.fields['usuario'].help_text = (
                    'Este funcionário ainda não possui usuário do sistema vinculado. '
                    'Você pode vinculá-lo agora.'
                )

    def clean_usuario(self):
        usuario = self.cleaned_data.get("usuario")
        if usuario:
            existente = (
                Funcionario._base_manager
                .filter(usuario=usuario)
                .exclude(pk=self.instance.pk)
                .first()
            )
            if existente:
                raise forms.ValidationError(
                    f"Este usuário já está vinculado a {existente.nome_completo} "
                    f"(matrícula {existente.matricula})."
                )
        return usuario
        
    def clean(self):
        cleaned = super().clean()
        data = cleaned.get("data_alteracao_contrato")
        if not data or "cliente" not in self.changed_data:
            return cleaned

        if data > timezone.localdate():
            self.add_error("data_alteracao_contrato", "A data não pode ser futura.")

        admissao = cleaned.get("data_admissao")
        if admissao and data < admissao:
            self.add_error("data_alteracao_contrato", "A data não pode ser anterior à admissão.")

        if self.instance.pk:
            atual = self.instance.alocacoes.filter(data_fim__isnull=True).first()
            if atual and data < atual.data_inicio:
                self.add_error(
                    "data_alteracao_contrato",
                    f"A data deve ser igual ou posterior a {atual.data_inicio:%d/%m/%Y} (início da alocação atual).",
                )
        return cleaned

class TransferenciaContratoForm(forms.Form):
    cliente = forms.ModelChoiceField(queryset=Cliente.objects.filter(estatus=True), label='Novo contrato')
    data_inicio = forms.DateField(label='Início no novo contrato', widget=forms.DateInput(attrs={'type': 'date'}))
    observacao = forms.CharField(required=False, max_length=255)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs.setdefault('class', 'form-select' if isinstance(f.widget, forms.Select) else 'form-control')


# --- Formulário de Documentos ---
class DocumentoForm(forms.ModelForm):
    """
    Formulário inteligente que mostra/esconde campos conforme o tipo de documento.
    A lógica de exibição condicional fica no JavaScript do template.
    """

    class Meta:
        model = Documento
        fields = [
            # Comuns
            'funcionario', 'tipo_documento', 'numero',
            'data_emissao', 'data_validade',
            'orgao_expedidor', 'uf_expedidor',
            'observacoes', 'anexo',
            # RG
            'rg_nome_pai', 'rg_nome_mae', 'rg_naturalidade',
            # CNH
            'cnh_categoria', 'cnh_numero_registro',
            'cnh_primeira_habilitacao', 'cnh_observacoes_detran',
            # CTPS
            'ctps_serie', 'ctps_uf', 'ctps_digital',
            # Título
            'titulo_zona', 'titulo_secao', 'titulo_municipio',
            # Reservista
            'reservista_categoria', 'reservista_regiao_militar',
            # Registro de Classe
            'registro_orgao', 'registro_especialidade',
            # ASO
            'aso_tipo_exame', 'aso_apto', 'aso_medico_nome',
            'aso_medico_crm', 'aso_proximo_exame',
            # NR
            'nr_numero', 'nr_carga_horaria', 'nr_instituicao',
            # Certificado
            'certificado_nivel', 'certificado_curso', 'certificado_instituicao',
            # Passaporte
            'passaporte_pais_emissao',
            # Outro
            'outro_descricao',
        ]
        widgets = {
            'data_emissao': forms.DateInput(attrs={'type': 'date'}),
            'data_validade': forms.DateInput(attrs={'type': 'date'}),
            'cnh_primeira_habilitacao': forms.DateInput(attrs={'type': 'date'}),
            'aso_proximo_exame': forms.DateInput(attrs={'type': 'date'}),
            'observacoes': forms.Textarea(attrs={'rows': 3}),
        }

    # ── Mapeamento: tipo_documento → campos específicos ──
    CAMPOS_POR_TIPO = {
        'CPF': ['numero'],
        'RG': ['numero', 'data_emissao', 'orgao_expedidor', 'uf_expedidor',
                'rg_nome_pai', 'rg_nome_mae', 'rg_naturalidade'],
        'CNH': ['numero', 'cnh_categoria', 'cnh_numero_registro',
                 'data_emissao', 'data_validade', 'cnh_primeira_habilitacao',
                 'orgao_expedidor', 'uf_expedidor', 'cnh_observacoes_detran'],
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Funcionário
        self.fields['funcionario'].queryset = Funcionario.objects.order_by('nome_completo')
        self.fields['funcionario'].empty_label = 'Selecione um funcionário'

        # Bootstrap classes
        for name, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault('class', 'form-select')
            elif isinstance(field.widget, forms.Textarea):
                field.widget.attrs.setdefault('class', 'form-control')
            elif isinstance(field.widget, forms.FileInput):
                field.widget.attrs.setdefault('class', 'form-control')
            else:
                field.widget.attrs.setdefault('class', 'form-control')

        # Se funcionário pré-selecionado, esconde o campo
        if 'initial' in kwargs and kwargs['initial'].get('funcionario'):
            self.fields['funcionario'].widget = forms.HiddenInput()

        # Todos os campos específicos não-obrigatórios no form
        # (a obrigatoriedade é gerenciada no clean() do model)
        campos_especificos = set()
        for campos in self.CAMPOS_POR_TIPO.values():
            campos_especificos.update(campos)
        for campo in campos_especificos:
            if campo in self.fields:
                self.fields[campo].required = False


# NOVO FORMULÁRIO PARA O PROCESSO DE ADMISSÃO
class AdmissaoForm(forms.ModelForm):
    """
    Formulário focado em adicionar/editar os dados contratuais de um Funcionário.
    """
    class Meta:
        model = Funcionario
        # Campos específicos do processo de admissão/contrato
        fields = [
            'matricula', 'cargo', 'departamento', 'data_admissao', 
            'salario', 'status', 'data_demissao'
        ]
        widgets = {
            'data_admissao': forms.DateInput(attrs={'type': 'date'}),
            'data_demissao': forms.DateInput(attrs={'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Aplica classes do Bootstrap para consistência
        for field_name, field in self.fields.items():
            if isinstance(field.widget, forms.Select):
                field.widget.attrs.update({'class': 'form-select'})
            elif not isinstance(field.widget, forms.DateInput):
                field.widget.attrs.update({'class': 'form-control'})

        # Adiciona help_text para campos importantes
        self.fields['data_demissao'].help_text = "Preencha apenas se o status do funcionário for 'Inativo'."
        self.fields['matricula'].help_text = "Pode ser deixado em branco para geração automática (requer lógica na view ou model)."


class UploadFuncionariosForm(forms.Form):
    arquivo = forms.FileField(
        label='Selecione a planilha (.xlsx ou .csv)',
        widget=forms.ClearableFileInput(attrs={'accept': '.xlsx,.csv'})
    )

    def clean_arquivo(self):
        arquivo = self.cleaned_data['arquivo']
        ext = arquivo.name.split('.')[-1].lower()
        if ext not in ('xlsx', 'csv'):
            raise forms.ValidationError('Formato inválido. Envie um arquivo .xlsx ou .csv')
        # Limite de 10MB
        if arquivo.size > 10 * 1024 * 1024:
            raise forms.ValidationError('O arquivo excede o limite de 10MB.')
        return arquivo


class ImportacaoMassaFuncionarioForm(forms.Form):
    """Form para upload de planilha de importação em massa de funcionários."""

    arquivo = forms.FileField(
        label=_("Planilha Excel (.xlsx)"),
        help_text=_("Envie o arquivo .xlsx preenchido com base no modelo."),
        widget=forms.ClearableFileInput(
            attrs={
                "accept": ".xlsx",
                "class": "form-control",
            }
        ),
    )

    def clean_arquivo(self):
        arquivo = self.cleaned_data.get("arquivo")
        if arquivo:
            if not arquivo.name.endswith(".xlsx"):
                raise forms.ValidationError(
                    _("Apenas arquivos .xlsx são aceitos.")
                )
            if arquivo.size > 5 * 1024 * 1024:
                raise forms.ValidationError(
                    _("Arquivo muito grande. Tamanho máximo: 5MB.")
                )
        return arquivo
