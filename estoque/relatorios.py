
from dataclasses import dataclass, field
from typing import Callable
from django import forms
from django.db.models import F
from django.forms.widgets import CheckboxInput
from estoque.models import LocalEstoque, MovimentoEstoque, SaldoEstoque
from ferramentas.models import Ferramenta
from suprimentos.models import CategoriaMaterial, Material
from django.forms import CheckboxInput, Select


# ── Filtros ───────────────────────────────────────────────
class _Base(forms.Form):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for f in self.fields.values():
            f.required = False
            if isinstance(f.widget, CheckboxInput):
                css = "form-check-input"
            elif isinstance(f.widget, Select):
                css = "form-select form-select-sm"
            else:
                css = "form-control form-control-sm"
            f.widget.attrs.setdefault("class", css)
        if "local" in self.fields:
            self.fields["local"].queryset = LocalEstoque.objects.filter(ativo=True)

class FiltroSaldo(_Base):
    q = forms.CharField(label="Descrição/Código")
    classificacao = forms.ChoiceField(choices=[("", "Todas")] + CategoriaMaterial.choices)
    local = forms.ModelChoiceField(LocalEstoque.objects.none())
    abaixo_minimo = forms.BooleanField(label="Só abaixo do mínimo")

class FiltroPeriodo(_Base):
    inicio = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    fim = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    local = forms.ModelChoiceField(LocalEstoque.objects.none())

class FiltroKardex(FiltroPeriodo):
    material = forms.ModelChoiceField(Material.objects.filter(ativo=True))

class FiltroEPI(FiltroPeriodo):
    funcionario = forms.ModelChoiceField(
        Material._meta.get_field("movimentos").related_model
        ._meta.get_field("funcionario").related_model.objects.all())

class FiltroFerramenta(_Base):
    status = forms.ChoiceField(choices=[("", "Ativas")] + Ferramenta.Status.choices)
    q = forms.CharField(label="Nome/Patrimônio")


def _periodo(qs, d):
    if d.get("inicio"): qs = qs.filter(criado_em__date__gte=d["inicio"])
    if d.get("fim"):    qs = qs.filter(criado_em__date__lte=d["fim"])
    if d.get("local"):  qs = qs.filter(local=d["local"])
    return qs

def _locais():
    return LocalEstoque.objects.all()   # FilialManager → escopo da filial


# ── Querysets ─────────────────────────────────────────────
def qs_saldo(d):
    qs = (SaldoEstoque.objects.select_related("material", "local")
          .filter(local__in=_locais()).order_by("material__classificacao", "material__descricao"))
    if d.get("q"):
        qs = qs.filter(material__descricao__icontains=d["q"]) | qs.filter(material__codigo__iexact=d["q"])
    if d.get("classificacao"): qs = qs.filter(material__classificacao=d["classificacao"])
    if d.get("local"):         qs = qs.filter(local=d["local"])
    if d.get("abaixo_minimo"): qs = qs.filter(estoque_minimo__gt=0, quantidade__lt=F("estoque_minimo"))
    return qs

def qs_kardex(d):
    if not d.get("material"):
        return MovimentoEstoque.objects.none()          # Kardex exige material
    qs = MovimentoEstoque.objects.select_related("local", "usuario", "funcionario", "contrato") \
        .filter(material=d["material"], local__in=_locais()).order_by("criado_em", "id")
    return _periodo(qs, d)

def qs_epi(d):
    if not d.get("funcionario"):
        return MovimentoEstoque.objects.none()
    qs = MovimentoEstoque.objects.select_related("material__equipamento_epi", "local") \
        .filter(funcionario=d["funcionario"], material__classificacao=CategoriaMaterial.EPI,
                tipo__in=[MovimentoEstoque.Tipo.SAIDA, MovimentoEstoque.Tipo.DEVOLUCAO],
                local__in=_locais()).order_by("criado_em")
    return _periodo(qs, d)

def qs_ferramentas(d):
    qs = Ferramenta.objects.select_related("material", "mala").order_by("nome")
    qs = qs.filter(status=d["status"]) if d.get("status") else qs.ativas()
    if d.get("q"):
        qs = qs.filter(nome__icontains=d["q"]) | qs.filter(patrimonio__iexact=d["q"])
    return qs


def _sinal(m):
    return m.quantidade if m.tipo in MovimentoEstoque.POSITIVOS else -m.quantidade


# ── Registro ──────────────────────────────────────────────
@dataclass
class Relatorio:
    titulo: str
    form: type
    queryset: Callable
    colunas: list
    permissao: str
    totais: list = field(default_factory=list)
    assinatura: bool = False
    formatos: dict = field(default_factory=dict)   # {idx: "moeda"|"qtd"|"data"|"datahora"}
    icone: str = "bi-table"

    @property
    def fmts(self):
        return [self.formatos.get(i, "") for i in range(len(self.colunas))]

    @property
    def cabecalho(self):
        return list(zip([c for c, _ in self.colunas], self.fmts))

RELATORIOS = {
    "saldo": Relatorio(
        "Posição de Estoque", FiltroSaldo, qs_saldo, [
            ("Código", lambda s: s.material.codigo),
            ("Descrição", lambda s: s.material.descricao),
            ("Classif.", lambda s: s.material.get_classificacao_display()),
            ("Local", lambda s: s.local.nome),
            ("Un.", lambda s: s.material.unidade),
            ("Saldo", lambda s: s.quantidade),
            ("Mínimo", lambda s: s.estoque_minimo),
            ("Custo médio", lambda s: s.custo_medio),
            ("Valor (R$)", lambda s: s.valor_total),
        ], "estoque.view_saldoestoque", totais=[8], icone="bi-box-seam",
                    formatos={5: "qtd", 6: "qtd", 7: "moeda", 8: "moeda"}),

    "kardex": Relatorio(
        "Ficha de Movimentação", FiltroKardex, qs_kardex, [
            ("Data", lambda m: m.criado_em),
            ("Tipo", lambda m: m.get_tipo_display()),
            ("Local", lambda m: m.local.nome),
            ("Lote", lambda m: m.lote),
            ("Qtd", _sinal),
            ("Custo unit.", lambda m: m.custo_unitario),
            ("Saldo após", lambda m: m.saldo_apos),
            ("Contrato", lambda m: m.contrato.cm if m.contrato else ""),
            ("Usuário", lambda m: m.usuario.get_username()),
            ("Justificativa", lambda m: m.justificativa),
        ], "estoque.view_movimentoestoque", icone="bi-arrow-left-right",
                formatos={0: "datahora", 4: "qtd", 5: "moeda", 6: "qtd"}),

    "epi": Relatorio(
        "Ficha de Controle de EPI (NR-6)", FiltroEPI, qs_epi, [
            ("Data", lambda m: m.criado_em.date()),
            ("EPI", lambda m: m.material.descricao),
            ("CA", lambda m: getattr(m.material.equipamento_epi, "certificado_aprovacao", "") or ""),
            ("Movimento", lambda m: m.get_tipo_display()),
            ("Qtd", lambda m: m.quantidade),
            ("Lote", lambda m: m.lote),
        ], "estoque.view_movimentoestoque", assinatura=True, icone="bi-shield-check",
                formatos={0: "data", 4: "qtd"}),

    "ferramentas": Relatorio(
        "Inventário de Ferramentas", FiltroFerramenta, qs_ferramentas, [
            ("Patrimônio", lambda f: f.patrimonio or "—"),
            ("Código", lambda f: f.codigo_identificacao),
            ("Nome", lambda f: f.nome),
            ("Status", lambda f: f.get_status_efetivo_display),
            ("Mala", lambda f: f.mala.nome if f.mala else ""),
            ("Localização", lambda f: f.localizacao_padrao),
            ("Aquisição", lambda f: f.data_aquisicao),
            ("Valor (R$)", lambda f: f.valor_aquisicao),
        ], "ferramentas.view_ferramenta", totais=[7], icone="bi-tools",
                    formatos={6: "data", 7: "moeda"}),
}

