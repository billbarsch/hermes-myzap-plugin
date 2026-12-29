import json
import shutil
import subprocess
import sys
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace

import pytest

from hermes_myzap_plugin.autenticacao_navegador import DOMINIOS, PERFIS, preencher_login
from hermes_myzap_plugin import adapter


@pytest.mark.parametrize('servidor,dominio', DOMINIOS.items())
def test_preenche_so_o_projeto_e_nao_retorna_credencial(servidor, dominio):
    chamadas = []
    segredo = 'segredo-ficticio-para-isolamento'

    def navegar(url, task_id):
        chamadas.append(('navegar', url, task_id))
        return json.dumps({'success': True, 'url': url})

    def preencher(tarefa, expressao):
        chamadas.append(('preencher', tarefa))
        assert segredo in expressao
        assert 'input[name="chave_api"][type="password"]' in expressao
        assert dominio in expressao and 'formulario.method.toLowerCase()' in expressao
        return {'success': True, 'result': True}

    resultado = preencher_login(servidor, PERFIS[servidor], segredo, 'tarefa-pessoal', navegar, preencher)
    assert resultado['sucesso'] is True
    assert segredo not in json.dumps(resultado)
    assert chamadas == [('navegar', f'https://{dominio}/loginchave', 'tarefa-pessoal'),
                        ('preencher', 'tarefa-pessoal')]


def test_hellensis_e_hellensis2_sempre_abrem_o_hellensis_legado():
    assert DOMINIOS['hellensis'] == 'hellensis.geranet.net'
    assert DOMINIOS['hellensis2'] == 'hellensis.geranet.net'
    for servidor in ('hellensis', 'hellensis2'):
        assert PERFIS[servidor] == 'atendentehellensis'
        chamadas = []

        def navegar(url, task_id):
            chamadas.append(url)
            return json.dumps({'success': True, 'url': url})

        def preencher(tarefa, expressao):
            return {'success': True, 'result': True}

        resultado = preencher_login(servidor, PERFIS[servidor], 'segredo-ficticio-para-teste', 'tarefa', navegar, preencher)
        assert resultado['sucesso'] is True
        assert chamadas == ['https://hellensis.geranet.net/loginchave']


@pytest.mark.parametrize('url', [
    'http://transportadora.geranet.net/loginchave',
    'https://outro.example/loginchave',
    'https://transportadora.geranet.net/loginchave?chave=segredo',
    'https://transportadora.geranet.net/outra',
])
def test_nao_preenche_redirecionamento_incorreto(url):
    resultado = preencher_login('geranet_transportadora', 'atendente-transportadora', 'segredo-ficticio', 'sessao',
                               lambda *args, **kwargs: json.dumps({'success': True, 'url': url}),
                               lambda *args: pytest.fail('Nao deve preencher'))
    assert resultado['sucesso'] is False


def test_falha_fechada_sem_credencial_ou_projeto_e_nao_vaza_erros():
    def falhar(*args, **kwargs):
        raise RuntimeError('segredo-ficticio')

    for servidor, credencial, tarefa in [('desconhecido', 'segredo-ficticio', 'a'),
                                         ('geranet_transportadora', '', 'a'),
                                         ('geranet_transportadora', 'segredo-ficticio', ''),
                                         ('geranet_transportadora', 'segredo-ficticio', 'a')]:
        resultado = preencher_login(servidor, 'atendente-transportadora', credencial, tarefa, falhar, falhar)
        assert resultado['sucesso'] is False
        assert 'segredo-ficticio' not in json.dumps(resultado)


def test_isola_sessoes_e_nao_aceita_contexto_sem_myzap(monkeypatch):
    valores = {'HERMES_SESSION_PLATFORM': 'myzap', 'HERMES_SESSION_KEY': 'primeira',
               'HERMES_SESSION_PROFILE': 'atendente-transportadora'}
    turno = ContextVar('turno_teste_navegador', default=None)
    contexto = ModuleType('gateway.session_context')
    contexto.get_session_env = lambda nome: valores.get(nome, '')
    contexto._SESSION_TURN_EVENT = turno
    navegador = ModuleType('tools.browser_tool')
    navegador.browser_navigate = lambda url, task_id: json.dumps({'success': True, 'url': url})
    navegador_exec = ModuleType('tools.browser_use_cli')
    navegador_exec.browser_exec = lambda codigo, task_id=None: json.dumps({'success': True, 'url': ''})
    cofre = ModuleType('tools.browser_vault_tool')
    expressoes = []
    cofre._eval_js_secret = lambda tarefa, texto: (expressoes.append((tarefa, texto)) or {'success': True, 'result': True})
    redacao = ModuleType('agent.redact')
    protegidos = []
    redacao.register_vault_redaction_value = protegidos.append
    for nome, modulo in [('gateway.session_context', contexto), ('tools.browser_tool', navegador),
                         ('tools.browser_use_cli', navegador_exec),
                         ('tools.browser_vault_tool', cofre), ('agent.redact', redacao)]:
        monkeypatch.setitem(sys.modules, nome, modulo)
    for sessao in ('primeira', 'segunda'):
        valores['HERMES_SESSION_KEY'] = sessao
        mensagem = {'usuarioExternoId': 'segredo-' + sessao, 'contextoExterno': {
            'mcp_preferido': 'geranet_transportadora',
            'mcp_geranet_transportadora_parametro_credencial': 'chave_api',
        }}
        evento = SimpleNamespace(raw_message=mensagem, source=SimpleNamespace(platform=SimpleNamespace(value='myzap')))
        token = turno.set(evento)
        try:
            resposta = adapter.autenticar_navegador_sessao({}, task_id='tarefa-' + sessao)
        finally:
            turno.reset(token)
        assert json.loads(resposta)['sucesso'] is True
        assert 'segredo-' not in resposta
        assert 'segredo-' + sessao in expressoes[-1][1]
        assert protegidos[-1] == 'segredo-' + sessao
        assert expressoes[-1][0] == 'tarefa-' + sessao
    valores['HERMES_SESSION_PLATFORM'] = 'cli'
    assert json.loads(adapter.autenticar_navegador_sessao({}, task_id='tarefa'))['sucesso'] is False
    valores['HERMES_SESSION_PLATFORM'] = 'myzap'
    valores['HERMES_SESSION_KEY'] = 'nao-autenticada'
    assert json.loads(adapter.autenticar_navegador_sessao({}, task_id='tarefa'))['sucesso'] is False
    assert len(expressoes) == 2


def test_bloqueia_projeto_de_outro_perfil():
    resultado = preencher_login('geranet_transportadora', 'atendente-petshop', 'segredo-ficticio', 'sessao',
                               lambda *args, **kwargs: pytest.fail('Nao deve navegar'),
                               lambda *args: pytest.fail('Nao deve preencher'))
    assert resultado['sucesso'] is False


@pytest.mark.skipif(not shutil.which('node'), reason='Node indisponivel')
@pytest.mark.parametrize('origem,metodo,esperado', [
    ('https://transportadora.geranet.net', 'post', True),
    ('https://atacante.example', 'post', False),
    ('https://transportadora.geranet.net', 'get', False),
])
def test_expressao_confere_origem_e_formulario_no_momento_da_escrita(origem, metodo, esperado):
    def preencher(tarefa, expressao):
        programa = '''
const entrada = JSON.parse(require('fs').readFileSync(0, 'utf8'));
global.location = {origin: entrada.origem, pathname: '/loginchave', href: entrada.origem + '/loginchave'};
class Campo { set value(v) { this.valor = v; } dispatchEvent() {} }
global.HTMLInputElement = Campo;
global.Event = class {};
const campo = new Campo();
campo.form = {action: 'https://transportadora.geranet.net/loginchave', method: entrada.metodo};
global.document = {querySelectorAll: () => [campo]};
const resultado = eval(entrada.expressao);
process.stdout.write(JSON.stringify({resultado, valor: campo.valor || ''}));
'''
        saida = subprocess.run(['node', '-e', programa], input=json.dumps({
            'origem': origem, 'metodo': metodo, 'expressao': expressao}),
            text=True, capture_output=True, check=True)
        dados = json.loads(saida.stdout)
        assert dados['resultado'] is esperado
        assert dados['valor'] == ('segredo-ficticio' if esperado else '')
        return {'success': True, 'result': dados['resultado']}

    resposta = preencher_login('geranet_transportadora', 'atendente-transportadora',
                              'segredo-ficticio', 'tarefa',
                              lambda url, task_id: json.dumps({'success': True, 'url': url}), preencher)
    assert resposta['sucesso'] is esperado
