# relatorio_fotografico/serializers.py
from rest_framework import serializers

from .models import FotoRelatorio, RelatorioFotografico, RelatorioVisao


def _is_admin(user):
    return bool(user and user.is_authenticated and (
        user.is_superuser or getattr(user, 'is_administrador', False)
    ))


class FotoRelatorioSerializer(serializers.ModelSerializer):
    imagem = serializers.SerializerMethodField()
    imagem_url = serializers.SerializerMethodField()

    class Meta:
        model = FotoRelatorio
        fields = ['id', 'relatorio', 'imagem', 'imagem_url', 'legenda', 'ordem', 'created_at']
        read_only_fields = ['id', 'relatorio', 'created_at']

    def _url(self, obj):
        if not obj.imagem:
            return None
        # Fotos antigas podem ser públicas (type='upload') e não exigem assinatura.
        if getattr(obj.imagem, 'type', None) == 'authenticated':
            return obj.url_segura or None
        return obj.imagem.url

    def get_imagem(self, obj):
        return self._url(obj)

    def get_imagem_url(self, obj):
        return self._url(obj)



class FotoUploadSerializer(serializers.ModelSerializer):
    class Meta:
        model = FotoRelatorio
        fields = ['id', 'imagem', 'legenda', 'ordem']
        read_only_fields = ['id']


class _RelatorioInfoMixin(serializers.Serializer):
    """Campos calculados comuns à listagem e ao detalhe."""
    responsavel_nome = serializers.SerializerMethodField()
    filial_nome = serializers.SerializerMethodField()
    total_fotos = serializers.SerializerMethodField()

    def get_responsavel_nome(self, obj):
        user = obj.responsavel
        return (user.get_full_name() or user.username) if user else None

    def get_filial_nome(self, obj):
        return obj.filial.nome if obj.filial else None

    def get_total_fotos(self, obj):
        # Usa a anotação da view quando existir (evita N+1).
        if hasattr(obj, 'total_fotos_qtd'):
            return obj.total_fotos_qtd
        return obj.fotos.count()


class RelatorioFotograficoSerializer(_RelatorioInfoMixin, serializers.ModelSerializer):
    fotos = FotoRelatorioSerializer(many=True, read_only=True)
    total_folhas = serializers.ReadOnlyField()

    obra = serializers.CharField(source='obra_contrato', required=False, allow_blank=True)
    titulo = serializers.CharField(required=False, allow_blank=True)
    assunto = serializers.CharField(required=False, allow_blank=True)
    observacoes = serializers.CharField(required=False, allow_blank=True)
    data = serializers.DateField(required=False)
    empresa = serializers.CharField(required=False, allow_blank=True)
    telefone = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)

    class Meta:
        model = RelatorioFotografico
        fields = [
            'id', 'titulo', 'obra', 'obra_contrato', 'data', 'assunto',
            'responsavel', 'responsavel_nome', 'filial', 'filial_nome', 'status',
            'total_folhas', 'total_fotos', 'fotos', 'observacoes',
            'empresa', 'telefone', 'email', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'obra_contrato', 'responsavel', 'filial',
            'created_at', 'updated_at',
        ]

    def validate(self, attrs):
        request = self.context.get('request')
        user = getattr(request, 'user', None)

        if (self.instance
                and self.instance.status == RelatorioFotografico.STATUS_FINALIZADO
                and not _is_admin(user)):
            raise serializers.ValidationError('Relatório finalizado não pode ser alterado.')

        if self.instance is None and not attrs.get('titulo'):
            partes = [
                attrs.get('obra_contrato') or '',
                attrs.get('assunto') or '',
                str(attrs['data']) if attrs.get('data') else '',
            ]
            attrs['titulo'] = ' - '.join(p for p in partes if p) or 'Relatório Fotográfico'
        return attrs


class RelatorioFotograficoListSerializer(_RelatorioInfoMixin, serializers.ModelSerializer):
    """Versão leve para listagem (sem carregar as fotos)."""

    class Meta:
        model = RelatorioFotografico
        fields = [
            'id', 'titulo', 'obra_contrato', 'data', 'assunto', 'status',
            'responsavel_nome', 'filial_nome', 'total_fotos',
            'empresa', 'telefone', 'email', 'created_at',
        ]
        read_only_fields = fields


class RelatorioVisaoSerializer(serializers.ModelSerializer):
    class Meta:
        model = RelatorioVisao
        fields = [
            'id', 'relatorio', 'status', 'texto', 'resultado', 'erro',
            'execucao_id', 'created_at', 'concluido_em',
        ]
        read_only_fields = [
            'id', 'relatorio', 'status', 'resultado', 'erro',
            'execucao_id', 'created_at', 'concluido_em',
        ]
