# 🌤 WeatherBet — Deploy no Render (bot_v3)

> ⚠️ **AVISO DE RISCO — LEIA ANTES DE SUBIR**
> O modo live do `bot_v3.py` envia ordens reais à Polymarket (Polygon/USDC.e) e pode
> gastar fundos; com `PK` + `WALLET`, use apenas se aceitar esse risco. O modo paper
> (`--paper` ou `PAPER=1`) simula as compras localmente, sem transações ou ordens reais.
> Confira o modo exibido no log antes de deixar o worker rodando.
>
> 🚫 **Modo live desativado no momento.** A Polymarket migrou para o CLOB V2 em
> 28/04/2026 (novos contratos de exchange, colateral pUSD no lugar de USDC.e, SDK
> `py-clob-client-v2`). O caminho live deste bot ainda é V1, então `run` e `scan`
> sem `--paper` encerram com erro em vez de gastar gas em approvals inúteis e ter
> todas as ordens rejeitadas. As instruções de live abaixo só voltam a valer depois
> dessa migração. O modo paper não é afetado.

---

## 📍 Cidades e mercados (agora globais)
O `LOCATIONS` foi expandido para **51 cidades** em 6 regiões (Américas, Europa,
MEA, África, APAC, Sul da Ásia). Cidades dos EUA usam **°F**; as internacionais
usam **°C** — o bot converte a previsão e detecta a unidade do mercado sozinho.

⚠️ **Importante:** o trade só acontece se a Polymarket tiver um mercado cujo slug
bate com `highest-temperature-in-<cidade>-on-<mês>-<dia>-<ano>`. Cidades com nome
composto usam hífen no slug (`los-angeles`, `sao-paulo`, `hong-kong`...), definido
no campo `slug` do `LOCATIONS`. Em 14/12/2026, 49 das 51 cidades tinham mercado;
**Jinan e Zhengzhou não tinham**. O bot não opera mercados com `volume < min_volume`
nem `spread > max_slippage` — ajuste esses limites no `config.json` se precisar.

Cada cidade usa a estação e as coordenadas da fonte de resolução do mercado (ex.:
Londres = London City/EGLC, Denver = KDEN, Houston = KHOU). Hong Kong resolve pelo
Observatório de Hong Kong, sem METAR.

**Tamanho da aposta:** fração de Kelly (`kelly_fraction`) aplicada ao saldo
disponível, limitada a `max_bet`; apostas abaixo de $1 são descartadas.

---

## O que este pacote contém
- `bot_v3.py` — bot de trading live e paper (loop infinito: scan 1x/h + monitor 10min)
- `config.json` — parâmetros da estratégia (edite `max_bet`, `min_ev`, etc.)
- `requirements.txt` — dependências (requests, py_clob_client, web3, eth-account, python-dotenv, tzdata)
- `render.yaml` — definição do Background Worker pro Render
- `.env.example` — template seguro com paper ativo por padrão
- `.gitignore` — protege `.env` e dados de runtime

## Pré-requisitos
- Para **paper trading**: Python e as dependências de `requirements.txt`; não precisa de carteira ou credenciais.
- Para **live**: carteira Polygon com POL para gas e USDC.e para as posições.
- (Opcional) Um bot no **@BotFather** + seu `chat_id` para alertas do Telegram
  (vão em `telegram_bot_token` / `telegram_chat_id` no `config.json`).

## Passo a passo no Render
1. Crie um repositório no GitHub e envie estes arquivos (`git init` + commit + push).
2. No Render: **New → Blueprint** → conecte o repo → ele vai ler o `render.yaml`.
3. O `render.yaml` sobe em paper por padrão e não pede credenciais. Para live, remova `PAPER=1` e `--paper`, altere o comando para `python bot_v3.py run` e adicione `PK`/`WALLET` como secrets do serviço.
4. Aguarde o build (`pip install -r requirements.txt`). O worker ficará em simulação enquanto o `startCommand` mantiver `--paper`.

## Como validar sem arriscar fundos
Comece com paper trading e **não configure PK/WALLET** para esse teste. Exemplos:
- `python bot_v3.py --paper status` — saldo e posições simuladas
- `python bot_v3.py --paper scan` — uma varredura de mercados reais, sem enviar ordens
- `python bot_v3.py run --paper` — loop contínuo em simulação

Os comandos sem `--paper` são live quando as credenciais estão configuradas.

### 📄 Modo Paper Trading (simulação)
Use `--paper` antes ou depois do comando, ou defina `PAPER=1`/`PAPER=true`.
O bot consulta previsões e mercados reais, mas as compras são apenas simuladas:
**não chama o CLOB para enviar/cancelar ordens, não consulta saldo da carteira e não envia transações à blockchain**. `PK` e `WALLET` não são necessários.

  - `python bot_v3.py --paper scan` — uma varredura simulada
  - `python bot_v3.py run --paper` — loop contínuo simulado
  - `python bot_v3.py --paper status` — saldo e posições virtuais; não consulta carteira
  - `python bot_v3.py --paper cancel` — operação desativada; não cancela ordens reais
  - Saldo inicial: `PAPER_BALANCE` (padrão `1000`), usado somente na primeira execução
  - Estado, posições e histórico de aprendizado ficam isolados em `data/paper/`, separados dos dados live

O fill assume o preço calculado pela estratégia e não modela taxas, slippage adicional,
ordens parciais nem latência. Posições são liquidadas quando a API Gamma reporta um
resultado final: vitória paga `$1` por share; derrota paga `$0`. Isso é uma simulação,
não uma garantia de resultado real.

No Render, defina o `startCommand` como `python bot_v3.py run --paper` para testar.
Só remova `--paper`/`PAPER=1` quando quiser habilitar o modo live, após conferir as credenciais.

## Variáveis de ambiente
| Var | Onde | Obrigatório | Descrição |
|-----|------|-------------|-----------|
| `PAPER` | Render env / `.env` | Não | `1`/`true` ativa paper trading; também há a flag `--paper` |
| `PAPER_BALANCE` | Render env / `.env` | Não (`1000`) | Saldo virtual inicial, lido apenas ao criar o estado paper |
| `PK` | Render env / `.env` | Apenas live | Private key da carteira |
| `WALLET` | Render env / `.env` | Apenas live | Endereço da carteira |
| `SIG_TYPE` | Render env | Não (0) | Tipo de assinatura |
| `telegram_bot_token` | `config.json` | Não | Token do bot Telegram |
| `telegram_chat_id` | `config.json` | Não | Seu chat_id |

> 💡 Sem `PK`/`WALLET`, o modo live encerra com erro; o paper continua disponível sem credenciais.
> Se as credenciais estiverem configuradas e `--paper`/`PAPER=1` não estiverem ativos, o comando selecionado é live.
