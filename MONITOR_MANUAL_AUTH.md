# Envio Manual — autorização individual

- Aplique primeiro `migrations/20261230_monitor_manual_auth.sql` no projeto Setta.
  A migração autoriza inicialmente **somente Júnior**, por sua conta existente
  `junior.andrade` (admin ativo no cadastro OperaHub/Setta) e aborta se a
  identidade não for única. Não cria senha nem altera permissões de outros apps.
- O login usa o **usuário individual ou e-mail e senha já cadastrados** no
  sistema Setta. O verificador oficial `operahub_auth_user` é reutilizado pelo
  RPC do Monitor. Não há configuração de alias, novo cadastro ou senha em código.
- A aba exige `render_manual_authorization(st, store.CENTRAL_SUPABASE_URL,
  store.CENTRAL_SUPABASE_ANON_KEY)`. Só renderize um uploader se retornar ator.
  Use `actor.mutate('save'|'touch'|'backfill', source_key, store.<função>, ...)`
  antes de cada operação manual; nunca chame diretamente as funções de escrita.
  O início da auditoria deve estar confirmado antes do callback. O término
  registra resultado, versão retornada (quando disponível), versão observada e
  instante. Caso o término falhe, mostre o aviso sem repetir a publicação.
- O proprietário pode conceder ou revogar somente a permissão Monitor de uma
  conta individual já existente, digitando o login/e-mail exato, sem cadastro
  automático ou enumeração de outros usuários. Os demais não têm gestão de
  acessos nem histórico. O histórico é exclusivo do proprietário.
- A sessão exclusiva do Monitor expira em até 8h. O token aleatório de 256 bits
  fica somente na sessão atual do Streamlit; no banco fica apenas seu SHA-256.
  Nenhum segredo de conta ou token é incluído em logs ou mensagens do app.
  O RPC valida token, validade, usuário ativo e autorização atual em cada
  início de mutação. As tentativas de login são limitadas por conta autorizada.
  Logout invalida o token atual e limpa os uploads pendentes; revogar acesso
  invalida todos os tokens daquela conta apenas neste Monitor, inclusive
  sessões abertas. A função de autenticação compartilhada permanece intacta.
- A proteção aplica-se à **rota manual neste Monitor**, executada no servidor
  Streamlit. Ela **não** altera a API central legada `setta-data-api`, nem
  seus consumidores e integrações. Essa API tem seu próprio modelo de
  chaves/permissões; uma futura revisão deve separar chaves de máquina e
  autenticação dos serviços para fechar também chamadas diretas fora do Monitor.
  A auditoria é o recibo da rota manual, não um gatilho que valida independentemente
  cada publicação da API legada. Uma operação já iniciada pode terminar se a
  permissão for revogada durante o envio; novos envios são bloqueados. Se o token
  expirar ou for revogado antes da confirmação final, o registro START permanece
  pendente e o app avisa para conferir a versão sem repetir a carga.

## Verificação

`python -m unittest discover -s tests -p 'test_monitor_manual_auth.py' -v`

Após integração: verificar entrada pública nas outras abas, acesso manual sem
login (bloqueado), conta autorizada (apenas Júnior inicialmente), logout,
revogação aplicada mesmo com sessão que estava aberta e ausência de chamadas de
escrita quando o início da auditoria não foi confirmado. Não faça envio real
de produção somente para teste.
