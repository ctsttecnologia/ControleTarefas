"""
Corrige duplicações nos models.
Uso:
  python scripts/fix_item8.py            # simulação (não altera nada)
  python scripts/fix_item8.py --aplicar  # aplica e gera .bak
"""
import ast
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APLICAR = "--aplicar" in sys.argv

# (arquivo, classe, nome, qual ocorrência remover: 0 = primeira, -1 = última)
DUPLICADOS = [
    ("suprimentos/models.py", "Material", "tem_vinculo_estoque", 0),
    ("suprimentos/models.py", "SolicitacaoCompra", "verificar_verba", -1),
    ("ferramentas/models.py", "Movimentacao", "retirado_por", 0),
]
LINHAS_REMOVER = [
    ("suprimentos/models.py", "from venv import logger"),
]


def _nome(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    if isinstance(node, ast.Assign) and len(node.targets) == 1 \
            and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    return None


def _intervalo(node):
    ini = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return ini, node.end_lineno  # 1-based, inclusivo


def planejar(src, arquivo):
    tree = ast.parse(src)
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    cortes = []
    for arq, cls, nome, idx in DUPLICADOS:
        if arq != arquivo:
            continue
        c = classes.get(cls)
        if not c:
            print(f"  [!] classe {cls} não encontrada"); continue
        ocorr = [n for n in c.body if _nome(n) == nome]
        if len(ocorr) < 2:
            print(f"  [ok] {cls}.{nome}: já sem duplicata"); continue
        ini, fim = _intervalo(ocorr[idx])
        cortes.append((ini, fim, f"{cls}.{nome} (ocorrência {idx}, linhas {ini}-{fim})"))
    return cortes


def processar(arquivo):
    path = ROOT / arquivo
    src = path.read_text(encoding="utf-8")
    linhas = src.splitlines(keepends=True)
    print(f"\n== {arquivo}")

    cortes = planejar(src, arquivo)
    for arq, texto in LINHAS_REMOVER:
        if arq == arquivo:
            for i, l in enumerate(linhas, 1):
                if l.strip() == texto:
                    cortes.append((i, i, f"linha {i}: {texto}"))

    if not cortes:
        return
    for ini, fim, desc in sorted(cortes, reverse=True):  # de baixo p/ cima
        print(f"  - remover {desc}")
        del linhas[ini - 1:fim]

    novo = "".join(linhas)
    ast.parse(novo)  # garante que o arquivo continua válido
    if APLICAR:
        shutil.copy2(path, path.with_suffix(".py.bak"))
        path.write_text(novo, encoding="utf-8")
        print("  ✔ aplicado (backup .py.bak)")


if __name__ == "__main__":
    for arq in sorted({d[0] for d in DUPLICADOS} | {l[0] for l in LINHAS_REMOVER}):
        processar(arq)
    if not APLICAR:
        print("\nSimulação concluída. Rode com --aplicar para gravar.")
