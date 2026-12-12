
# suprimentos/management/commands/diagnostico_fluxo.py
from decimal import Decimal
from django.db.models import Q
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from suprimentos.models import (
    CategoriaMaterial, ItemSolicitacao, Pedido, PedidoCompra,
    SolicitacaoCompra, VerbaContrato,
)

OK, WARN, ERR, INFO = "✅", "⚠️ ", "❌", "  •"

PERMS = {
    "Aprovar pedido":    "suprimentos.pode_aprovar_pedido",
    "Cotar":             "suprimentos.pode_cotar",
    "Aprovar cotação":   "suprimentos.pode_aprovar_cotacao",
    "Montar PC":         "suprimentos.pode_montar_pc",
    "Enviar PC":         "suprimentos.pode_emitir_pedido_compra",
    "Receber PC":        "suprimentos.pode_receber_pedido_compra",
    "Visualizar PC":     "suprimentos.pode_visualizar_pedido_compra",
}

CAMPOS_VERBA = {
    CategoriaMaterial.EPI:        ("verba_epi", "saldo_epi"),
    CategoriaMaterial.CONSUMO:    ("verba_consumo", "saldo_consumo"),
    CategoriaMaterial.FERRAMENTA: ("verba_ferramenta", "saldo_ferramenta"),
}


class Command(BaseCommand):
    help = "Diagnostica o fluxo de compras passo a passo e aponta o que falta."

    def add_arguments(self, p):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--pedido", type=int)
        g.add_argument("--solicitacao", type=int)
        g.add_argument("--pc", type=int)
        g.add_argument("--travados", action="store_true",
                       help="Lista solicitações paradas há mais de N dias")
        p.add_argument("--dias", type=int, default=3)
        p.add_argument("--usuario", help="username para checar permissões")

    # ───────────────────────── helpers ─────────────────────────
    def out(self, s=""):
        self.stdout.write(s)

    def titulo(self, n, txt):
        self.out(self.style.MIGRATE_HEADING(f"\n[{n}] {txt}"))

    def proxima(self, txt):
        self.out(self.style.WARNING(f"  ➜ PRÓXIMA AÇÃO: {txt}"))

    # ───────────────────────── entrada ─────────────────────────
    def handle(self, *a, **o):
        self.pendencias = []
        if o["usuario"]:
            self.checar_usuario(o["usuario"])

        if o["travados"]:
            return self.listar_travados(o["dias"])

        pedido = sol = None
        if o["pc"]:
            pc = PedidoCompra.objects.filter(pk=o["pc"]).first() or self._nf("PC", o["pc"])
            sol = pc.solicitacao
            pedido = getattr(sol, "pedido", None)
        elif o["solicitacao"]:
            sol = SolicitacaoCompra.objects.filter(pk=o["solicitacao"]).first() \
                  or self._nf("Solicitação", o["solicitacao"])
            pedido = getattr(sol, "pedido", None)
        elif o["pedido"]:
            pedido = Pedido.objects.filter(pk=o["pedido"]).first() or self._nf("Pedido", o["pedido"])
            sol = SolicitacaoCompra.objects.filter(pedido=pedido).order_by("-pk").first()
        else:
            raise CommandError("Informe --pedido, --solicitacao, --pc ou --travados.")

        self.etapa_pedido(pedido)
        if sol:
            self.etapa_solicitacao(sol)
            self.etapa_cotacao(sol)
            self.etapa_aprovacao(sol)
            self.etapa_pcs(sol)
        elif pedido:
            self.titulo(3, "SOLICITAÇÃO DE COMPRA")
            self.out(f"{ERR} Nenhuma solicitação gerada para este pedido.")
            if pedido.status == Pedido.StatusChoices.APROVADO:
                self.pendencias.append("Pedido APROVADO sem solicitação — "
                                       "gerar_solicitacao_compra() falhou (ver verba/itens).")

        self.resumo()

    def _nf(self, tipo, pk):
        raise CommandError(f"{tipo} #{pk} não encontrado.")

    # ───────────────────────── 0. usuário ──────────────────────
    def checar_usuario(self, username):
        self.titulo(0, f"PERMISSÕES DO USUÁRIO '{username}'")
        u = get_user_model().objects.filter(
            Q(username=username) | Q(email__iexact=username)
        ).first()
        if not u:
            self.out(f"{ERR} Usuário não encontrado."); return
        self.out(f"{INFO} ativo={u.is_active} superuser={u.is_superuser} "
                 f"acesso_app={u.has_module_perms('suprimentos')}")
        for etapa, perm in PERMS.items():
            tem = u.has_perm(perm)
            self.out(f"  {OK if tem else ERR} {etapa:<18} {perm}")
            if not tem:
                self.pendencias.append(f"Usuário sem permissão: {perm}")

    # ───────────────────────── 1. pedido ───────────────────────
    def etapa_pedido(self, p):
        self.titulo(1, "PEDIDO")
        if not p:
            self.out(f"{WARN} Solicitação sem pedido vinculado."); return
        S = Pedido.StatusChoices
        itens = list(p.itens.select_related("material"))
        self.out(f"{INFO} #{p.pk} {p.numero} | status={p.status} | "
                 f"filial={p.filial_id} | contrato={p.contrato_id}")
        self.out(f"{OK if itens else ERR} {len(itens)} item(ns)")
        for i in itens:
            self.out(f"      - {i.material.descricao} | qtd={i.quantidade} | "
                     f"classif={i.material.classificacao} | filial_mat={i.material.filial_id}")

        # verba
        ref = p.data_pedido
        verba = VerbaContrato.objects.filter(contrato=p.contrato, ano=ref.year, mes=ref.month).first()
        self.out(f"{OK if verba else ERR} Verba {ref.month:02d}/{ref.year} "
                 f"{'cadastrada' if verba else 'NÃO cadastrada'}")
        if not verba:
            self.pendencias.append(f"Cadastrar verba {ref.month:02d}/{ref.year} do contrato {p.contrato}.")
        try:
            ok, erros = p.verificar_verba()
            self.out(f"{OK if ok else ERR} verificar_verba(): {'ok' if ok else '; '.join(erros)}")
        except Exception as e:
            self.out(f"{ERR} verificar_verba() falhou: {e}")

        if p.status in (S.RASCUNHO, S.REVISAO):
            self.proxima("Solicitante clicar em 'Submeter' (pedido_submeter).")
            if p.status == S.REVISAO:
                self.out(f"{INFO} motivo_revisao: {getattr(p, 'motivo_revisao', '')}")
        elif p.status == S.PENDENTE:
            self.proxima("Gerente aprovar o pedido (pedido_aprovar).")
        elif p.status == S.REPROVADO:
            self.out(f"{ERR} Reprovado: {getattr(p, 'motivo_reprovacao', '')}")

    # ───────────────────────── 2. solicitação ──────────────────
    def etapa_solicitacao(self, sol):
        self.titulo(2, "SOLICITAÇÃO DE COMPRA")
        itens = sol.itens.all()
        self.out(f"{INFO} #{sol.pk} {sol.numero} | status={sol.status} | "
                 f"filial={sol.filial_id} | contrato={sol.contrato_id}")
        self.out(f"{OK if itens.exists() else ERR} {itens.count()} item(ns)")
        for st, qtd in itens.values_list("status").annotate_count() if False else []:
            pass
        por_status = {}
        for i in itens:
            por_status[i.status] = por_status.get(i.status, 0) + 1
        self.out(f"{INFO} itens por status: {por_status}")

        if hasattr(sol, "pedido") and sol.pedido and sol.pedido.filial_id != sol.filial_id:
            self.out(f"{ERR} Filial do pedido ({sol.pedido.filial_id}) ≠ da solicitação ({sol.filial_id})")
            self.pendencias.append("Filial divergente entre pedido e solicitação.")
        if not sol.data_necessaria:
            self.out(f"{WARN} data_necessaria vazia → verba usa o mês atual.")

    # ───────────────────────── 3. cotação ──────────────────────
    def etapa_cotacao(self, sol):
        self.titulo(3, "COTAÇÕES")
        S = SolicitacaoCompra.StatusChoices
        itens = (sol.itens.exclude(status=ItemSolicitacao.StatusItem.CANCELADO)
                 .select_related("material").prefetch_related("cotacoes__fornecedor"))
        sem_cot = []
        fornecedores = set()
        for i in itens:
            cots = list(i.cotacoes.all())
            fornecedores |= {c.fornecedor_id for c in cots}
            marca = OK if cots else ERR
            self.out(f"{marca} {i.material.descricao} | {len(cots)} cotação(ões) | status={i.status}")
            for c in sorted(cots, key=lambda c: c.valor_unitario):
                venc = " ⭐" if i.cotacao_escolhida_id == c.pk else ""
                validade = ""
                if c.validade_cotacao and c.validade_cotacao < timezone.now().date():
                    validade = " ⚠️ VENCIDA"
                self.out(f"      - {c.fornecedor.nome_fantasia}: R$ {c.valor_unitario} "
                         f"(total R$ {c.valor_total}) prazo={c.prazo_entrega_dias}{validade}{venc}")
            if not cots:
                sem_cot.append(i.material.descricao)

        self.out(f"{INFO} {len(fornecedores)} fornecedor(es) distintos")
        self.out(f"{INFO} todos_itens_cotados = {sol.todos_itens_cotados}")
        if sem_cot:
            self.pendencias.append(f"Itens sem cotação: {', '.join(sem_cot)}")

        if sol.status == S.FAZER_COTACAO:
            self.proxima("Comprador lançar cotações (cotacao_adicionar).")
        elif sol.status == S.COTACAO_ENVIADA:
            self.proxima("Enviar para aprovação (solicitacao_enviar_aprovacao)"
                         + (" — FALTAM cotações." if sem_cot else "."))

    # ───────────────────────── 4. aprovação ────────────────────
    def etapa_aprovacao(self, sol):
        self.titulo(4, "APROVAÇÃO DA COTAÇÃO + VERBA")
        S = SolicitacaoCompra.StatusChoices
        ref = sol.data_necessaria or timezone.now().date()
        try:
            verba = sol.contrato.verba_do_mes(ref.year, ref.month)
        except Exception as e:
            verba = None
            self.out(f"{ERR} verba_do_mes() falhou: {e}")

        # menor preço por classificação (simulação)
        estimado = {}
        escolhido = {}
        for i in sol.itens.select_related("material", "cotacao_escolhida").prefetch_related("cotacoes"):
            c = i.material.classificacao
            cots = list(i.cotacoes.all())
            if cots:
                estimado[c] = estimado.get(c, Decimal(0)) + min(x.valor_total for x in cots)
            if i.cotacao_escolhida:
                escolhido[c] = escolhido.get(c, Decimal(0)) + i.cotacao_escolhida.valor_total

        if not verba:
            self.out(f"{ERR} Sem verba para {ref.month:02d}/{ref.year} → aprovação será bloqueada.")
            self.pendencias.append(f"Verba {ref.month:02d}/{ref.year} inexistente para o contrato.")
        else:
            self.out(f"{'Classif.':<12}{'Verba':>12}{'Saldo':>12}{'Menor cot.':>12}{'Escolhido':>12}")
            for classif, (cv, cs) in CAMPOS_VERBA.items():
                v, s = getattr(verba, cv) or 0, getattr(verba, cs) or 0
                e, ch = estimado.get(classif, 0), escolhido.get(classif, 0)
                flag = ERR if e > s else OK
                self.out(f"{flag}{classif:<10}{v:>12}{s:>12}{e:>12}{ch:>12}")
                if e > s:
                    self.pendencias.append(f"{classif}: menor cotação R$ {e} > saldo R$ {s} "
                                           "→ aprovação devolverá para REVISÃO.")

        if sol.status == S.EM_APROVACAO:
            self.proxima("Gerente escolher vencedores (cotacao_aprovar).")
        elif sol.status in (S.APROVADO, S.ENVIAR_PEDIDO):
            aprov = sol.itens.filter(status=ItemSolicitacao.StatusItem.APROVADO,
                                     cotacao_escolhida__isnull=False).count()
            self.out(f"{OK if aprov else ERR} {aprov} item(ns) aprovados com cotação escolhida")
            self.proxima("Montar Pedidos de Compra (montar_pedido_compra).")
        elif sol.status == getattr(S, "CANCELADO", None):
            self.out(f"{ERR} Solicitação CANCELADA (provável estouro de verba).")

    # ───────────────────────── 5. PCs ──────────────────────────
    def etapa_pcs(self, sol):
        self.titulo(5, "PEDIDOS DE COMPRA / ENTREGA")
        PC = PedidoCompra.StatusPC
        pcs = PedidoCompra.objects.filter(solicitacao=sol).select_related("fornecedor") \
                                  .prefetch_related("itens__material")
        if not pcs:
            self.out(f"{WARN} Nenhum PC gerado.")
            return
        hoje = timezone.now().date()
        for pc in pcs:
            itens = list(pc.itens.all())
            soma = sum((i.valor_total or 0 for i in itens), Decimal(0))
            self.out(f"{INFO} {pc.numero} | {pc.fornecedor.nome_fantasia} | status={pc.status} "
                     f"| total={pc.valor_total} | prev={pc.data_entrega_prevista}")
            if soma != (pc.valor_total or 0):
                self.out(f"{ERR} valor_total ({pc.valor_total}) ≠ soma itens ({soma}) → recalcular_total()")
                self.pendencias.append(f"{pc.numero}: total divergente.")
            if pc.data_entrega_prevista is None and pc.status != PC.CANCELADO:
                self.out(f"{WARN} sem data_entrega_prevista → nunca aparece como atrasado.")
            elif (pc.data_entrega_prevista and pc.data_entrega_prevista < hoje
                  and pc.status not in (PC.ENTREGUE, PC.RECEBIDO, PC.CANCELADO)):
                self.out(f"{ERR} ATRASADO desde {pc.data_entrega_prevista}")
            for i in itens:
                rec = i.quantidade_recebida or 0
                m = OK if rec >= i.quantidade else (WARN if rec else "  ○")
                self.out(f"   {m} {i.material.descricao}: {rec}/{i.quantidade}")
            if not pc.anexos_entrega.exists() and pc.status in (PC.ENTREGUE, PC.RECEBIDO):
                self.out(f"{WARN} recebido sem anexo/NF.")

            prox = {
                PC.EMITIDO: "Enviar ao fornecedor (pc_enviar_fornecedor).",
                PC.ENVIADO_FORNECEDOR: "Registrar entrega (pc_acompanhar_entrega).",
                PC.ENTREGA_PARCIAL: "Registrar o restante ou finalizar (pc_finalizar).",
            }.get(pc.status)
            if prox:
                self.proxima(f"{pc.numero}: {prox}")

        # consistência solicitação × PCs
        S = SolicitacaoCompra.StatusChoices
        todos_ok = all(p.status in (PC.ENTREGUE, PC.RECEBIDO, PC.CANCELADO) for p in pcs)
        if todos_ok and sol.status != S.FINALIZADO:
            self.out(f"{ERR} Todos os PCs concluídos mas solicitação está {sol.status}")
            self.pendencias.append("Rodar sol.sincronizar_status_entrega().")

    # ───────────────────────── travados ────────────────────────
    def listar_travados(self, dias):
        self.titulo("!", f"SOLICITAÇÕES PARADAS HÁ MAIS DE {dias} DIA(S)")
        S = SolicitacaoCompra.StatusChoices
        limite = timezone.now() - timezone.timedelta(days=dias)
        qs = (SolicitacaoCompra.objects.exclude(status__in=[S.FINALIZADO, getattr(S, "CANCELADO", "")])
              .filter(atualizado_em__lt=limite).order_by("atualizado_em"))
        for s in qs:
            parado = (timezone.now() - s.atualizado_em).days
            self.out(f"{WARN} {s.numero} | {s.status:<16} | {parado} dia(s) | filial={s.filial_id}")
        self.out(f"{WARN} pk={s.pk} | {s.numero} | {s.status:<16} | {parado} dia(s) | filial={s.filial_id}")


    # ───────────────────────── resumo ──────────────────────────
    def resumo(self):
        self.titulo("Σ", "O QUE ESTÁ FALTANDO")
        if not self.pendencias:
            self.out(self.style.SUCCESS(f"{OK} Nenhuma pendência estrutural encontrada."))
        for i, p in enumerate(dict.fromkeys(self.pendencias), 1):
            self.out(self.style.ERROR(f"  {i}. {p}"))



