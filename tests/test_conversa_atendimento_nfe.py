import hashlib
import hmac

from hermes_myzap_plugin import adapter as adaptador


def test_confirmacao_interna_de_encaminhamento_nao_duplica_aviso_ao_cliente():
    assert adaptador.is_filtered_runtime_status('SUPORTE_HUMANO_ENCAMINHADO')
    assert not adaptador.is_filtered_runtime_status('O cliente perguntou sobre suporte_humano_encaminhado.')


def test_conversa_nfe_e_fixada_pela_api_e_nao_pelo_modelo(monkeypatch):
    monkeypatch.setenv('GERANET_NFE_ATENDIMENTO_CHAVE_API', 'segredo-ficticio')
    mensagem = {
        'conversaId': 2285,
        'usuarioExternoId': 'credencial-ficticia',
        'contextoExterno': {
            'mcp_preferido': 'geranet_nfe',
            'mcp_geranet_nfe_parametro_credencial': 'chave_api',
            'mcp_geranet_nfe_parametros_contexto': {'conversa_id': 999},
        },
    }
    try:
        adaptador.registrar_credencial_mcp_sessao('teste-conversa-nfe', mensagem)
        resultado = adaptador.injetar_credencial_mcp_widget(
            tool_name='mcp__geranet_nfe__atendimento_humano_solicitar',
            args={'conversa_id': 777, 'chave_api': 'forjada'},
            session_id='teste-conversa-nfe',
        )['args']
        assert resultado['conversa_id'] == 2285
        assert resultado['chave_api'] == 'credencial-ficticia'
        vinculo = '2285:' + hashlib.sha256(b'credencial-ficticia').hexdigest()
        assert resultado['assinatura_conversa'] == hmac.new(b'segredo-ficticio', vinculo.encode(), hashlib.sha256).hexdigest()
    finally:
        adaptador._credenciais_mcp_por_sessao.pop('teste-conversa-nfe', None)


def test_visitante_so_recebe_vinculo_da_conversa_sem_credencial_privada(monkeypatch):
    monkeypatch.setenv('GERANET_NFE_ATENDIMENTO_CHAVE_API', 'segredo-ficticio')
    mensagem = {'conversaId': 123, 'contextoExterno': {'mcp_preferido': 'geranet_nfe'}}
    try:
        adaptador.registrar_credencial_mcp_sessao('visitante-nfe', mensagem)
        argumentos = adaptador.injetar_credencial_mcp_widget(
            tool_name='mcp__geranet_nfe__atendimento_humano_solicitar',
            args={'conversa_id': 999, 'chave_api': 'forjada'}, session_id='visitante-nfe',
        )['args']
        assert argumentos['conversa_id'] == 123
        assert argumentos['chave_api'] == ''
        assert argumentos['assinatura_conversa']
    finally:
        adaptador._credenciais_mcp_por_sessao.pop('visitante-nfe', None)
