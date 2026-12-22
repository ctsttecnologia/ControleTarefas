
# relatorio_fotografico/admin.py
from django.contrib import admin
from core.mixins import AdminFilialScopedMixin, ChangeFilialAdminMixin
from .models import RelatorioFotografico, FotoRelatorio


class FotoRelatorioInline(admin.TabularInline):
    model = FotoRelatorio
    extra = 0
    fields = ['imagem', 'legenda', 'ordem']


@admin.register(RelatorioFotografico)
class RelatorioFotograficoAdmin(
    ChangeFilialAdminMixin, AdminFilialScopedMixin, admin.ModelAdmin
):
    list_display = ['titulo', 'obra_contrato', 'data', 'responsavel',
                    'filial', 'status', 'empresa', 'updated_at']
    list_filter = ['status', 'filial', 'data', 'responsavel']
    search_fields = ['titulo', 'obra_contrato', 'assunto', 'observacoes', 'empresa']
    list_select_related = ['responsavel', 'filial']
    readonly_fields = ['created_at', 'updated_at']
    date_hierarchy = 'data'
    inlines = [FotoRelatorioInline]
    autocomplete_fields = ['responsavel', 'filial']


    def __init__(self, *args, filial=None, **kwargs):
        super().__init__(*args, **kwargs)
        if filial:
            self.fields['responsavel'].queryset = (
                self.fields['responsavel'].queryset.filter(filial=filial)  # ajuste o lookup
            )

