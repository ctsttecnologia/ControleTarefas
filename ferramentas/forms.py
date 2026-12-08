
# ferramentas/forms.py

from django import forms
from django.db import transaction
from .validators import validar_assinatura
from .models import (
    Ferramenta, Movimentacao, MalaFerramentas,
    TermoDeResponsabilidade, ItemTermo
)
from departamento_pessoal.models import Funcionario
from django.utils import timezone


class AssinaturaFormMixin(forms.Form):
    """Recebe a assinatura do canvas e valida no servidor."""
    assinatura_base64 = forms.CharField(required=False, widget=forms.HiddenInput)
    permite_remoto = False  # True só na retirada

    def clean(self):
        cleaned = super().clean()
        remoto = self.permite_remoto and self.data.get('modo_assinatura') == 'remoto'
        cleaned['assinatura_remota'] = remoto
        cleaned['assinatura_png'] = None
        if not remoto:
            try:
                cleaned['assinatura_png'] = validar_assinatura(cleaned.get('assinatura_base64', ''))
            except forms.ValidationError as e:
                self.add_error(None, e)  # aparece no alerta de non_field_errors
        return cleaned


# =============================================================================
# FORMULÁRIOS DE ITENS (sem alterações)
# =============================================================================

class FerramentaForm(forms.ModelForm):
    class Meta:
        model = Ferramenta
        fields = [
            'nome', 'codigo_identificacao', 'data_aquisicao',
            'localizacao_padrao', 'patrimonio', 'fabricante_marca',
            'modelo', 'serie', 'tamanho_polegadas',
            'numero_laudo_tecnico', 'fornecedor', 'mala',
            'observacoes', 'quantidade',
        ]
        widgets = {
            'nome': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: Furadeira de Impacto'}),
            'patrimonio': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nº de patrimônio'}),
            'codigo_identificacao': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: PAT-001-FURADEIRA'}),
            'fabricante_marca': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: Bosch'}),
            'modelo': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: PL56843'}),
            'serie': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: 56843'}),
            'tamanho_polegadas': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: 12'}),
            'numero_laudo_tecnico': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: 215231'}),
            'localizacao_padrao': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Armário 2, Prateleira A'}),
            'data_aquisicao': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'mala': forms.Select(attrs={'class': 'form-select'}),
            'fornecedor': forms.Select(attrs={'class': 'form-select'}),
            'observacoes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'quantidade': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
        }

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        if self.request:
            from suprimentos.models import Parceiro

            self.fields['mala'].queryset = (
                MalaFerramentas.objects.for_request(self.request).order_by('nome')
            )

            if hasattr(Parceiro.objects, 'for_request'):
                self.fields['fornecedor'].queryset = (
                    Parceiro.objects.for_request(self.request).order_by('razao_social')
                )

        if self.instance and self.instance.pk:
            self.fields['data_aquisicao'].disabled = True
            self.fields['mala'].disabled = True

    def clean_codigo_identificacao(self):
        return self.cleaned_data['codigo_identificacao'].upper().strip()

    def clean_patrimonio(self):
        valor = self.cleaned_data.get('patrimonio')
        return valor.strip() or None if valor else None



class MalaFerramentasForm(forms.ModelForm):
    itens = forms.ModelMultipleChoiceField(
        queryset=Ferramenta.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Ferramentas na Mala"
    )

    class Meta:
        model = MalaFerramentas
        fields = ['nome', 'codigo_identificacao', 'localizacao_padrao']
        widgets = {
            'nome': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: Kit de Manutenção Elétrica'}),
            'codigo_identificacao': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'MALA-ELETR-01'}),
            'localizacao_padrao': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Local de guarda'}),
        }

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        mala_pk = self.instance.pk if self.instance else None
        qs = Ferramenta.objects.ferramentas_disponiveis_para_mala(mala_instance_pk=mala_pk)

        if self.request:
            qs = qs.for_request(self.request)

        self.fields['itens'].queryset = qs.order_by('nome')

        if self.instance and self.instance.pk:
            self.fields['itens'].initial = self.instance.itens.all()

    def clean_codigo_identificacao(self):
        return self.cleaned_data['codigo_identificacao'].upper().strip()

    @transaction.atomic
    def save(self, commit=True):
        mala = super().save(commit=True)
        ferramentas_selecionadas = set(self.cleaned_data['itens'])
        ferramentas_atuais = set(mala.itens.all())

        for f in ferramentas_atuais - ferramentas_selecionadas:
            f.mala = None
            f.save(update_fields=['mala'])

        for f in ferramentas_selecionadas - ferramentas_atuais:
            f.mala = mala
            f.save(update_fields=['mala'])

        mala.quantidade = len(ferramentas_selecionadas)
        mala.save(update_fields=['quantidade'])

        return mala


# =============================================================================
# FORMULÁRIOS DE MOVIMENTAÇÃO
# =============================================================================

class MovimentacaoForm(AssinaturaFormMixin, forms.ModelForm):
    """Retirada. A assinatura é validada pelo AssinaturaFormMixin."""
    permite_remoto = True

    funcionario = forms.ModelChoiceField(
        queryset=Funcionario.objects.none(),
        label='Retirado por',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    class Meta:
        model = Movimentacao
        fields = ['data_devolucao_prevista', 'condicoes_retirada']
        widgets = {
            'data_devolucao_prevista': forms.DateTimeInput(
                attrs={'type': 'datetime-local', 'class': 'form-control'},
                format='%Y-%m-%dT%H:%M',
            ),
            'condicoes_retirada': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 3,
                'placeholder': 'Descreva o estado do item (arranhões, funcionamento, etc.)',
            }),
        }

    def __init__(self, *args, **kwargs):
        self.ferramenta = kwargs.pop('ferramenta', None)
        self.mala = kwargs.pop('mala', None)
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        filial = getattr(self.request.user, 'filial_ativa', None) if self.request else None
        if filial:
            self.fields['funcionario'].queryset = (
                Funcionario.objects.filter(filial=filial, status='ATIVO')
                .order_by('nome_completo')
            )

    def clean_data_devolucao_prevista(self):
        data = self.cleaned_data.get('data_devolucao_prevista')
        if data and data <= timezone.now():
            raise forms.ValidationError("A devolução prevista deve ser no futuro.")
        return data

    def clean(self):
        cleaned = super().clean()  # passa pelo AssinaturaFormMixin
        if bool(self.ferramenta) == bool(self.mala):
            raise forms.ValidationError("A movimentação deve ter exatamente um item (ferramenta ou mala).")
        campo = 'ferramenta' if self.ferramenta else 'mala'
        if Movimentacao.objects.filter(**{campo: self.ferramenta or self.mala},
                                       data_devolucao__isnull=True).exists():
            raise forms.ValidationError("Este item já possui uma retirada ativa. Atualize a página.")
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.ferramenta, instance.mala = self.ferramenta, self.mala
        instance.funcionario = self.cleaned_data['funcionario']
        if commit:
            instance.save()
        return instance


class DevolucaoForm(AssinaturaFormMixin, forms.ModelForm):
    class Meta:
        model = Movimentacao
        fields = ['condicoes_devolucao']
        widgets = {
            'condicoes_devolucao': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 3,
                'placeholder': 'Descreva como o item foi devolvido. Aponte qualquer dano ou problema.',
            }),
        }

# =============================================================================
# FORMULÁRIOS UTILITÁRIOS (reforçado — ver seção de segurança anterior)
# =============================================================================

class UploadFileForm(forms.Form):
    file = forms.FileField(
        label="Selecione a planilha (.xlsx)",
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.xlsx'})
    )

    ALLOWED_CONTENT_TYPES = {
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    }
    MAX_SIZE = 5 * 1024 * 1024
    MAX_ROWS = 5000

    def clean_file(self):
        f = self.cleaned_data['file']

        if not f.name.lower().endswith('.xlsx'):
            raise forms.ValidationError("Apenas arquivos .xlsx são aceitos.")
        if f.content_type not in self.ALLOWED_CONTENT_TYPES:
            raise forms.ValidationError("Tipo de arquivo inválido.")
        if f.size > self.MAX_SIZE:
            raise forms.ValidationError("Arquivo muito grande. Máximo: 5MB.")

        try:
            import openpyxl
            wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
            ws = wb.active
            if ws.max_row > self.MAX_ROWS:
                raise forms.ValidationError(f"Planilha excede o limite de {self.MAX_ROWS} linhas.")
        except forms.ValidationError:
            raise
        except Exception:
            raise forms.ValidationError("Arquivo corrompido ou em formato inválido.")
        finally:
            f.seek(0)

        return f


# =============================================================================
# FORMULÁRIO DO TERMO DE RESPONSABILIDADE
# =============================================================================

class TermoResponsabilidadeForm(AssinaturaFormMixin, forms.ModelForm):
    """
    ❌ REMOVIDO: `assinatura_base64`.
    A assinatura local (modo_assinatura == 'local') é lida diretamente
    de `request.POST` na view e processada via
    `termo.salvar_assinatura()` (core.AssinavelMixin).

    O modo remoto usa `TokenAssinaturaRemota.gerar()` — também fora do form.
    """
    ferramentas_selecionadas = forms.ModelMultipleChoiceField(
        queryset=Ferramenta.objects.none(), required=False,
        widget=forms.CheckboxSelectMultiple, label="Ferramentas",
    )
    malas_selecionadas = forms.ModelMultipleChoiceField(
        queryset=MalaFerramentas.objects.none(), required=False,
        widget=forms.CheckboxSelectMultiple, label="Malas",
    )

    permite_remoto = True
    class Meta:
        model = TermoDeResponsabilidade
        fields = ['contrato', 'responsavel', 'separado_por', 'data_emissao', 'tipo_uso']
        widgets = {
            'contrato': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ex: Contrato CETEST-2026/001'}),
            'responsavel': forms.Select(attrs={'class': 'form-select'}),
            'separado_por': forms.Select(attrs={'class': 'form-select'}),
            'data_emissao': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'tipo_uso': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, **kwargs):
        request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)

        if request:


            funcionarios_filial = Funcionario.objects.for_request(request).filter(
                status='ATIVO'
            ).order_by('nome_completo')

            self.fields['responsavel'].queryset = funcionarios_filial
            self.fields['separado_por'].queryset = funcionarios_filial

            self.fields['ferramentas_selecionadas'].queryset = (
                Ferramenta.objects.for_request(request).disponiveis()
            )
            self.fields['malas_selecionadas'].queryset = (
                MalaFerramentas.objects.for_request(request)
                .filter(status=MalaFerramentas.Status.DISPONIVEL)
            )
