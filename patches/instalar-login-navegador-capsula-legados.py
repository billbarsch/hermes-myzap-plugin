"""Instala a ferramenta de login protegido na capsula dos atendentes legados.

Executar no host da VPS, onde o volume do Hermes esta em /srv/hermes/dados.
O script copia o modulo autenticacao_navegador.py do conector principal para a
capsula de compatibilidade e registra a ferramenta no adapter da capsula.
Preserva o patch de compatibilidade do adapter e e idempotente.
"""

from pathlib import Path
import os
import shutil

RAIZ = Path('/srv/hermes/dados/plugins')
PRINCIPAL = RAIZ / 'myzap'
CAPSULA = RAIZ / 'compatibilidade-widget-legados' / 'myzap'
MODULO = PRINCIPAL / 'autenticacao_navegador.py'


def main() -> None:
    if not MODULO.exists():
        raise SystemExit('Modulo autenticacao_navegador.py ausente no conector principal.')
    if not (CAPSULA / 'adapter.py').exists():
        raise SystemExit('Capsula dos atendentes legados nao encontrada.')

    texto_modulo = MODULO.read_text(encoding='utf-8')
    destino_modulo = CAPSULA / 'autenticacao_navegador.py'
    destino_modulo.write_text(texto_modulo, encoding='utf-8')
    os.chmod(destino_modulo, 0o644)

    adapter_principal = (PRINCIPAL / 'adapter.py').read_text(encoding='utf-8')
    caminho_adapter = CAPSULA / 'adapter.py'
    adapter = caminho_adapter.read_text(encoding='utf-8')

    if 'def autenticar_navegador_sessao' not in adapter:
        inicio = adapter_principal.index('def autenticar_navegador_sessao')
        fim = adapter_principal.index('def register(ctx)', inicio)
        handler = adapter_principal[inicio:fim].rstrip() + '\n\n\n'
        indice = adapter.index('def register(ctx)')
        adapter = adapter[:indice] + handler + adapter[indice:]

    if "name='autenticar_navegador_sessao'" not in adapter:
        marcador = 'ctx.register_middleware("tool_request", interceptador)'
        if adapter.count(marcador) != 1:
            raise SystemExit('Marcador de middleware inesperado no adapter da capsula.')
        bloco = marcador + """
    ctx.register_tool(
        name='autenticar_navegador_sessao', toolset='autenticacao_navegador',
        handler=autenticar_navegador_sessao,
        schema={'name': 'autenticar_navegador_sessao',
                'description': 'Abre o login do proprio projeto e preenche, sem mostrar, a chave protegida da sessao MyZap. Depois selecione Entrar e confirme o acesso.',
                'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
    )"""
        adapter = adapter.replace(marcador, bloco, 1)

    caminho_adapter.write_text(adapter, encoding='utf-8')
    os.chmod(caminho_adapter, 0o644)

    caminho_yaml = CAPSULA / 'plugin.yaml'
    yaml = caminho_yaml.read_text(encoding='utf-8')
    if 'provides_tools' not in yaml:
        yaml = yaml.rstrip() + '\nprovides_tools:\n- autenticar_navegador_sessao\n'
        caminho_yaml.write_text(yaml, encoding='utf-8')
    os.chmod(caminho_yaml, 0o644)

    cache = CAPSULA / '__pycache__'
    if cache.exists():
        shutil.rmtree(cache)

    dono = os.stat(CAPSULA)
    for caminho in (destino_modulo, caminho_adapter, caminho_yaml):
        os.chown(caminho, dono.st_uid, dono.st_gid)

    print('Capsula atualizada com autenticar_navegador_sessao.')


if __name__ == '__main__':
    main()
