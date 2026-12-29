"""Registro em memória compartilhado entre recargas do módulo do plugin MyZap.

O Hermes pode recarregar o pacote do plugin no processo do gateway. Este módulo é
carregado uma única vez sob um nome estável fora da árvore do plugin para que o
adapter que recebe mensagens e o middleware de ferramentas continuem usando o
mesmo registro. Nada é gravado em disco.
"""

from collections import OrderedDict
import threading
from typing import Any, Tuple

credenciais_mcp: "OrderedDict[str, Tuple[Any, ...]]" = OrderedDict()
trava_credenciais_mcp = threading.Lock()
