from django.urls import reverse
from usuario import cards

def _urls(obj):
    if isinstance(obj, dict):
        if "url" in obj:
            yield obj["url"]
        for v in obj.values():
            yield from _urls(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _urls(v)

def test_todas_urls_dos_cards_resolvem_sem_argumentos():
    for nome, valor in vars(cards).items():
        if nome.isupper():
            for url in _urls(valor):
                reverse(url)  # quebra se alguma rota exigir argumento
