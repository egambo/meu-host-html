# meu-host-html
Sistema proprio para hospedar e visualizar arquivos HTML

## Como funciona
- Abra a página inicial, envie um arquivo `.html` ou `.htm` e receba um link público (`/view/<arquivo>`).
- Os arquivos ficam na pasta `uploads/` e o link pode ser compartilhado com qualquer pessoa.

## Estatísticas de visualização
Cada acesso a `/view/<arquivo>` é registrado num banco SQLite (`stats.db`, criado automaticamente ao lado do `app.py`). O que é guardado por visualização:
- data e hora (UTC);
- arquivo visualizado;
- hash do IP (só o hash — o IP em texto claro não é guardado; serve para contar visitantes únicos);
- navegador e aparelho (a partir do user-agent);
- site de origem (referrer);
- país e cidade (consulta best-effort ao ip-api.com, com cache por IP; se a consulta falhar, fica "desconhecido" e a visualização é registrada do mesmo jeito — a estatística nunca impede a abertura do arquivo).

O painel fica em `/stats` e mostra: por arquivo (total de views, visitantes únicos, primeira e última visualização), views por dia, navegadores, aparelhos, referrers, países, cidades e as 50 visualizações mais recentes.

### Proteger o painel (opcional)
Defina a variável de ambiente `STATS_TOKEN` com uma senha. Com ela definida, o painel só abre em `/stats?token=SUA_SENHA`.

### Outras variáveis de ambiente
- `STATS_DB`: caminho do banco SQLite (padrão: `stats.db` ao lado do `app.py`).
- `PORT`: porta do servidor (padrão: 5000).

## Importante: persistência dos dados
O banco `stats.db` fica no disco do servidor, junto com os arquivos enviados. Em hospedagens com disco efêmero (por exemplo, Railway sem volume persistente), o banco — e os uploads — podem ser apagados a cada redeploy ou reinício do serviço. Nesse caso o histórico de visualizações é perdido e não há como recuperá-lo. Para manter o histórico, use um volume persistente ou um banco externo (ex.: Postgres). Os acessos feitos antes da criação do painel nunca foram registrados e não podem ser recuperados.

## Rodando localmente
```bash
pip install -r requirements.txt
python app.py
```
Depois abra http://localhost:5000 (upload) e http://localhost:5000/stats (painel).
