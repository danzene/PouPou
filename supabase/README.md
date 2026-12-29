# Banco (Supabase)

Cada arquivo pode ser rodado de novo sem estragar nada. Para criar o banco do zero, nesta ordem:

| Arquivo | O que cria |
|---|---|
| `usuarios.sql` | Perfil, lista de compras e favoritos, com a trava de cada pessoa só ver o que é dela |
| `precos.sql` | Produtos, mercados e preços (só o servidor lê) |
| `pagamentos.sql` | Assinaturas e pagamentos |
| `indicacao.sql` | Indique e ganhe |
| `parceiros.sql` e `recrutadores.sql` | Programa de Parceiros e campanha dos motoqueiros |
| `historico_compacto.sql` | Histórico antigo compactado e a visão `precos_hist` |
| `rls_fix.sql` | Fecha as tabelas da coleta para quem não é o servidor |
| `agendador.sql` | Horários dos robôs na nuvem |
| `vigia_site.sql` | Confere o site a cada 3 minutos e avisa se ele cair |

`definir_token_github.ps1` guarda no cofre do banco o token que o agendador usa para chamar os robôs.
`migrar_dados.py` foi usado uma vez, para trazer os preços do banco antigo (SQLite).
