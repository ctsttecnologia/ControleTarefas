
# core/exceptions.py
class ForaDaFilialError(Exception):
    def __init__(self, obj):
        self.obj = obj
        super().__init__(f"{obj} fora da filial ativa")

