"""Preenchimento protegido do login pessoal no navegador da conversa."""

import json
from urllib.parse import urlsplit


DOMINIOS = {
    'maisagil': 'sistema.agilcontabil.net',
    'geranet_autoescolas': 'autoescola.geranet.net',
    'geranet_clinica': 'clinica.geranet.net',
    'geranet_igrejas': 'igreja.geranet.net',
    'geranet_joias': 'joias.geranet.net',
    'geranet_locacao': 'locacao.geranet.net',
    'geranet_manutencao': 'manutencao.geranet.net',
    'geranet_odonto': 'odonto.geranet.net',
    'geranet_oficina': 'oficina.geranet.net',
    'geranet_petshop': 'petshop.geranet.net',
    'geranet_ponto': 'ponto.geranet.net',
    'geranet_recorrencia': 'recorrencia.geranet.net',
    'geranet_restaurantes': 'restaurante.geranet.net',
    'geranet_salao': 'salao.geranet.net',
    'geranet_transportadora': 'transportadora.geranet.net',
    'geranet_vestuario': 'vestuario.geranet.net',
    # O agente do Hellensis deve sempre conferir as telas do Hellensis legado,
    # mesmo quando a conversa chega pelo alias do MCP Hellensis2.
    'hellensis': 'hellensis.geranet.net',
    'hellensis2': 'hellensis.geranet.net',
}

PERFIS = {
    'maisagil': 'atendenteagilcontabil',
    'geranet_autoescolas': 'atendente-autoescolas',
    'geranet_clinica': 'atendente-clinica',
    'geranet_igrejas': 'atendente-igrejas',
    'geranet_joias': 'atendente-joias',
    'geranet_locacao': 'atendente-locacao',
    'geranet_manutencao': 'atendente-manutencao',
    'geranet_odonto': 'atendente-odonto',
    'geranet_oficina': 'atendente-oficina',
    'geranet_petshop': 'atendente-petshop',
    'geranet_ponto': 'atendenteponto',
    'geranet_recorrencia': 'atendente-recorrencia',
    'geranet_restaurantes': 'atendente-restaurantes',
    'geranet_salao': 'atendente-salao',
    'geranet_transportadora': 'atendente-transportadora',
    'geranet_vestuario': 'atendente-vestuario',
    'hellensis': 'atendentehellensis',
    'hellensis2': 'atendentehellensis',
}


def preencher_login(servidor, perfil, credencial, tarefa, navegar, preencher):
    dominio = DOMINIOS.get(servidor)
    if not dominio or PERFIS.get(servidor) != perfil or not isinstance(credencial, str) or not credencial or not tarefa:
        return {'sucesso': False, 'erro': 'Sessao ou projeto sem login protegido disponivel.'}
    endereco = f'https://{dominio}/loginchave'
    try:
        resultado = json.loads(navegar(endereco, task_id=tarefa))
        url = urlsplit(resultado.get('url', ''))
        if (not resultado.get('success') or url.scheme != 'https' or url.netloc != dominio
                or url.path.rstrip('/') != '/loginchave' or url.query or url.fragment):
            return {'sucesso': False, 'erro': 'A tela de login esperada nao foi confirmada.'}
        expressao = '''(() => {
          const esperado = %s;
          if (location.origin !== esperado || location.pathname.replace(/\\/$/, '') !== '/loginchave') return false;
          const campos = document.querySelectorAll('input[name="chave_api"][type="password"]');
          if (campos.length !== 1) return false;
          const campo = campos[0], formulario = campo.form;
          if (!formulario || new URL(formulario.action, location.href).origin !== esperado ||
              new URL(formulario.action, location.href).pathname.replace(/\\/$/, '') !== '/loginchave' ||
              formulario.method.toLowerCase() !== 'post') return false;
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(campo, %s);
          campo.dispatchEvent(new Event('input', {bubbles: true}));
          campo.dispatchEvent(new Event('change', {bubbles: true}));
          return true;
        })()''' % (json.dumps('https://' + dominio), json.dumps(credencial))
        resposta = preencher(tarefa, expressao)
        if not resposta.get('success') or resposta.get('result') is not True:
            return {'sucesso': False, 'erro': 'Nao foi possivel preencher o login protegido.'}
        return {'sucesso': True, 'mensagem': 'Chave preenchida no login do proprio sistema. Use Entrar e confirme a tela autenticada.'}
    except Exception:
        return {'sucesso': False, 'erro': 'Nao foi possivel abrir o login protegido nesta sessao.'}
