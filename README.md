# PouPou

Compara todo dia os preços de 11 supermercados de Campinas e região: [poupouapp.com.br](https://poupouapp.com.br).

O preço é o da loja online de cada mercado. Produto embalado é reconhecido pelo código de barras; carnes, frutas e
verduras, pelo nome.

## Partes

| Pasta ou arquivo | O que é |
|---|---|
| `api/` | Servidor (FastAPI): busca, comparação, lista de compras, contas, pagamentos, parceiros, painel e páginas de preço |
| `front/` | Telas do app (`index.html`), do painel (`admin.html`), dos parceiros e as páginas de texto |
| `coletores/` | Um robô por plataforma de loja (VTEX, VIP Commerce, Tenda, Pão de Açúcar) |
| `config/` | Mercados, categorias e termos de busca |
| `analise/` | Tamanho da embalagem pelo nome, preço por kg/L e ranking |
| `db/` | Acesso ao banco (Postgres) |
| `supabase/` | SQL do banco: tabelas, permissões e agendador |
| `.github/workflows/` | Robôs na nuvem: coleta, conferência de saúde e avisos |

## Programas

```bash
python coletar.py savegnago covabra    # tudo o que os mercados escolhidos vendem em Campinas
python coletar.py --leve               # o mesmo, de 3 em 3 horas (menos o Pague Menos)
python refrescar.py                    # Pague Menos: só atualiza o preço do que já se conhece
python fiscal.py savegnago             # sorteia produtos do app e pergunta o preço à loja
python agrupar_equivalentes.py         # junta códigos de barras diferentes do mesmo produto
python limpar_indisponiveis.py         # tira do app o que a loja não confirma há mais de 36 horas
python manutencao.py                   # compacta o histórico (nenhum preço se perde)
python arquivar_historico.py           # cópia do histórico no computador
python checar_saude.py                 # falha se algum mercado ficar sem preço novo
```

As coletas rodam na nuvem, disparadas pelo agendador do banco (`supabase/agendador.sql`). Os arquivos `.bat` são o
plano B, para coletar pelo computador se a nuvem parar. O Pague Menos só pode ser acessado pela nuvem.

## Rodar no computador (Windows)

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.venv\Scripts\python -m uvicorn api.main:app --port 8080
```

O `.env` guarda as senhas e nunca vai para o Git.

## Regras do projeto

- **Histórico não se perde:** ele guarda cada mudança de preço de cada produto em cada mercado.
- **Coleta educada:** respeita o `robots.txt`, espera entre um pedido e outro e para se a loja pedir.
- **Na dúvida, não mostra:** tamanho ou preço por quilo que não está claro fica de fora, e preço sem sentido para na
  trava (`analise/trava.py`) até o dono olhar na gestão.
- **Preço de 1 unidade, na loja de Campinas:** "a partir de 6" e "leve 4, pague 3" não contam.
- **Quem não assina não recebe o nome do mercado mais barato:** o servidor nem envia.
