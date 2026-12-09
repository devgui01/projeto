<div align="center">

<img src="core/static/img/casanovaimg.png" alt="Casanova Esquadrias" width="260"/>

# Casanova System

### Plataforma de gestão, rastreabilidade e comunicação da produção

**Do PPCP à expedição — cada peça rastreada, cada setor falando com o outro em tempo real.**

<br/>

[![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Django](https://img.shields.io/badge/Django-5.2-092E20?logo=django&logoColor=white)](https://www.djangoproject.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Bootstrap](https://img.shields.io/badge/Bootstrap-5.3-7952B3?logo=bootstrap&logoColor=white)](https://getbootstrap.com/)
[![Nginx](https://img.shields.io/badge/Nginx-1.28-009639?logo=nginx&logoColor=white)](https://nginx.org/)
[![Gunicorn](https://img.shields.io/badge/Gunicorn-26-499848?logo=gunicorn&logoColor=white)](https://gunicorn.org/)
[![DRF](https://img.shields.io/badge/DRF-3.18-A30000?logo=django&logoColor=white)](https://www.django-rest-framework.org/)

[![Status](https://img.shields.io/badge/status-em%20produ%C3%A7%C3%A3o-success)]()
[![Versão](https://img.shields.io/badge/vers%C3%A3o-2.x-blue)]()
[![Commits](https://img.shields.io/badge/commits-221-blue)]()
[![Licença](https://img.shields.io/badge/licen%C3%A7a-propriet%C3%A1ria-red)]()

<sub>🇧🇷 <b>Português</b> · <a href="#-english">🇺🇸 English</a></sub>

</div>

---

## Sobre o projeto

O **Casanova System** é o sistema que opera a fábrica da **Casanova Esquadrias** — indústria de esquadrias de alumínio e vidro. Ele resolve três problemas concretos do dia a dia:

1. **Saber onde está cada OP** — em que setor, desde que hora, parada há quanto tempo e por quê.
2. **Saber se a peça está saindo completa** — a Separação registra no segundo bip se a ordem está indo com perfil faltante.
3. **Fazer a fábrica se comunicar** — chat global com menções (@setor) que abre o painel de quem foi chamado, como um WhatsApp interno.

Cada Ordem de Produção recebe uma etiqueta com **QR Code + código de barras** e cada setor registra a passagem com uma leitura. O resultado é rastreabilidade completa, indicadores de gargalo, previsão de fechamento do mês e custo real por obra.

> Este repositório é **privado** e o código-fonte é proprietário. O README documenta a arquitetura, as decisões de engenharia e o domínio de negócio.

---

## Novidades da versão 2.x

| Recurso | O que mudou |
|---|---|
| **Início profissional** | Dashboard com KPIs ao vivo (OPs em produção, peso em produção, concluídas no mês, setor mais carregado), gráfico de OPs por setor e atalhos agrupados de todas as rotinas — funcionando nos temas claro e escuro |
| **Chat da fábrica** | Chat global em painel flutuante arrastável, com foto, nome e setor de cada autor, menções `@usuario`, abas por pessoa, selo “!” e som de mensagem |
| **Separação com observação** | No 2º bip, a Separação informa se a OP está saindo com perfil faltante (fica gravado no histórico da OP) |
| **Rastreio com previsão** | Gráficos modernizados e previsão de fechamento do mês em kg, calculada pela média de peso que sai da Mesa |
| **Apontamento de Produção** | Relatório de OPs por cliente (antes “Cronograma”), com impressão e PDF no padrão visual Casanova |
| **Versão automática** | A versão exibida na sidebar vem da maior tag publicada no GitHub (base 2.0.0) |
| **Segurança** | Credenciais de fechamento de mês e de backup SMB saíram do código e passaram para o `.env` |

---

## Chat da fábrica

O chat nasceu de uma necessidade de chão de fábrica: o Estoque precisa avisar que faltou material, a Mesa precisa avisar de um vidro trincado — sem telefone, sem gritar no corredor.

**Como funciona**

- **Painel flutuante e arrastável** (canto inferior direito, em qualquer tela do sistema). Pode ser movido pela barra de título; a posição fica salva no navegador.
- **Quadrado**, com botão de minimizar e de expandir para a tela cheia — que também tem botões para minimizar de volta ou fechar.
- **Cada mensagem mostra foto, nome e setor** de quem escreveu; as suas ficam à direita, em verde.
- **Menções `@usuario`** (ex.: `@mesa a OP 374 chegou`): o nome fica destacado, cria/abre uma **aba daquela pessoa** no topo do painel e, para quem foi chamado, **o painel abre sozinho**, toca o som e acende o selo.
- **Aviso de mensagem nova**: selo “!” vermelho no botão flutuante + som de dois toques (Web Audio, sem arquivo externo).
- **Atualização a cada 6 segundos** (pausa quando a aba está em segundo plano e retoma ao voltar), com marcação de lido por navegador.
- **Enter envia, Shift+Enter quebra linha**, limite de 2.000 caracteres e proteção contra envio duplicado.

**Técnico**

- Modelo `ChatMensagem` (autor, setor no momento do envio, texto, data) + migração dedicada.
- Endpoints `GET/POST /chat/mensagens/` com polling incremental por `desde=<id>`.
- Menções são resolvidas no servidor contra os usuários reais e devolvidas por mensagem (`mencoes`, `me_mencionou`) — nada de expressão regular solta no cliente.
- Tela cheia em `/chat/` para leitura de histórico longo.

---

## Fluxo produtivo

```
┌──────────┐   ┌───────────┐   ┌───────┐   ┌──────────┐   ┌──────┐   ┌────────────────┐   ┌────────────┐
│  PPCP    │ → │ Separação │ → │ Corte │ → │ Usinagem │ → │ Mesa │ → │ Encaixilhamento│ → │ Expedição  │
└──────────┘   └───────────┘   └───────┘   └──────────┘   └──────┘   └────────────────┘   └────────────┘
                                                                ↑ decisão de vidro        ↑ opcional
```

- **Encaixilhamento** só entra no fluxo quando a peça tem vidro — decisão tomada na **Mesa**, onde o sistema já conhece a configuração final.
- **Separação**: no 1º bip inicia; no 2º bip libera e **pergunta se falta perfil**. A resposta vai para a observação de saída da movimentação e aparece no detalhe do rastreio.

### Duplo bip com validação de sequência

Um setor não pode “segurar” a peça enquanto o próximo está lotado, e ninguém pode pular etapa:

```
1º bip  →  entrada no setor     →  aguardando_saida = False
2º bip  →  saída / liberação    →  aguardando_saida = True
```

Cada movimentação guarda **usuário e horário de entrada e de saída separadamente** — porque quem começa o trabalho frequentemente não é quem termina, e a responsabilidade precisa sobreviver a isso.

### Leitura por QR Code ou código de barras

| Código | Conteúdo | Quem usa |
|---|---|---|
| **QR Code** | JSON estruturado da OP (id, obra, esquadria, descrição, medidas, quantidade) | Câmera de celular/tablet |
| **Code 128** | ID numérico da OP | Leitor laser industrial |

Um único parser extrai o ID dos dois formatos, então o registro é idêntico em qualquer dispositivo.

### Tela de Produção (chão de fábrica)

Feita para o operador não usar mouse: o leitor digita como teclado e dá Enter sozinho. A tela decide se é 1º ou 2º bip, pergunta mesa/vidro quando necessário, e volta ao estado neutro em poucos segundos (vários operadores compartilham o mesmo login no mesmo PC).

Detalhes de usabilidade que já custaram bug: durante uma pergunta (mesa, vidro, quantidade, observação) o **auto-foco do leitor é desligado** e o campo de leitura não é renderizado — senão o cursor “fugia” do campo de observação.

---

## Início (dashboard)

- **Hero** com data/hora ao vivo e identificação do usuário, legível nos temas claro e escuro.
- **Quatro KPIs**: OPs em produção, peso em produção, concluídas no mês e setor mais carregado — calculados a partir do rastreio, não de números fixos.
- **Gráfico de OPs por setor** (barras horizontais com contagem e peso parado no setor).
- **Atalhos das rotinas** agrupados como no menu lateral, com busca, contador por grupo, abrir/fechar todos e primeiro grupo já aberto.
- Somente rotinas que o usuário tem permissão aparecem.

---

## Relatórios

### Apontamento de Produção

Lista as OPs dos clientes selecionados com **cliente, obra, OP, produto, vidro, setor atual, status e peso**. Inclui OP ainda não iniciada, porque a fonte é o cadastro da obra e não o rastreio.

- Filtro por cliente (múltipla seleção) e por status.
- Impressão direta e **PDF no padrão Casanova**: logo, título azul, régua, cabeçalho azul, linhas zebradas, KPIs e rodapé com página — o mesmo padrão do fechamento de mês.

### Fechamento de mês

Gera o backup mensal (planilha/arquivo), arquiva OPs e movimentações, registra peso total e envia cópia para o compartilhamento de rede. A senha de fechamento e as credenciais SMB ficam **no `.env`**, nunca no código.

---

## Módulos

| Módulo | O que faz |
|---|---|
| **Indústria** | Ordens de Produção, rastreio por QR/barcode, tela de Produção, mesas, etiquetas de vidro e esquadria, romaneio de carga |
| **PPCP** | Saldo de estoque por produto e local, movimentações, requisições |
| **Compras** | Requisições, pedidos ao fornecedor, cadastro de fornecedores |
| **Custos** | Custo por OP, custo por setor e custo de frete |
| **Comercial** | Pedidos de venda e propostas |
| **Financeiro** | Painel, contas a pagar, contas a receber e notas fiscais |
| **Pessoas** | Funcionários por setor, usuários e permissões por rotina |
| **Veículos** | Frota própria e vínculo com expedições |
| **Relatórios** | Apontamento de Produção (tela + PDF) e fechamento de mês |
| **Chat** | Canal global da fábrica com menções e abas por pessoa |
| **API REST** | Endpoints autenticados para dispositivos e integrações |

**Permissões**: cada rotina tem código e `url_name`; o perfil do usuário recebe as rotinas liberadas e a navegação se ajusta sozinha (menu, atalhos do início e bloqueio da view). Superusuário vê tudo. O chat é aberto a todos por definição.

---

## Arquitetura

```
                        ┌──────────────────────────────────────────┐
                        │              CLIENTES                    │
                        │  Navegador (PC)  ·  Celular/Tablet       │
                        │  Leitor laser    ·  Integrações API      │
                        └────────────────────┬─────────────────────┘
                                             │  HTTP/HTTPS
                        ┌────────────────────▼─────────────────────┐
                        │              NGINX  (1.28)               │
                        │  TLS · proxy reverso · estáticos         │
                        └────────────────────┬─────────────────────┘
                                             │
                        ┌────────────────────▼─────────────────────┐
                        │       GUNICORN  →  DJANGO 5.2            │
                        │                                          │
                        │  ┌────────────┐  ┌─────────────────────┐ │
                        │  │   Views    │  │   Django REST       │ │
                        │  │   + regras │  │   Framework (API)   │ │
                        │  │  de negócio│  └─────────────────────┘ │
                        │  └─────┬──────┘                          │
                        │        │  ORM                            │
                        └────────┼─────────────────────────────────┘
                                 │
              ┌──────────────────┼──────────────────┐
              │                  │                  │
     ┌────────▼────────┐ ┌───────▼────────┐ ┌───────▼────────────┐
     │   PostgreSQL    │ │  SQL Server    │ │   Arquivos         │
     │  (dados do      │ │  ERP Faktory   │ │   (mídia,          │
     │   sistema)      │ │  (OPs / engenh.)│ │   etiquetas)       │
     └─────────────────┘ └────────────────┘ └────────────────────┘
```

---

## Stack

| Camada | Tecnologia |
|---|---|
| **Backend** | Python 3.14 · Django 5.2 · Django REST Framework |
| **Banco principal** | PostgreSQL 16 |
| **Integração ERP** | Microsoft SQL Server via `mssql-django` + `pyodbc` |
| **Frontend** | Django Templates · Bootstrap 5 · JavaScript puro (sem build) |
| **Leitura de códigos** | `qrcode` (QR) · `python-barcode` (Code 128) · `html5-qrcode` (câmera) |
| **Servidor** | Gunicorn + Nginx · systemd |
| **Segurança** | CA local, TLS, CSRF, permissões por rotina, segredos no `.env` |
| **Documentos** | `openpyxl` (Excel) · `pdfplumber` / `pypdfium2` (PDF) · `reportlab` (PDF Casanova) |
| **Tempo real** | Polling incremental (chat e rastreio) — sem dependência de WebSocket na rede da fábrica |

---

## Estrutura do projeto

```
casanova/
├── core/                          # Aplicação principal
│   ├── models.py                  # 44 modelos de domínio
│   ├── views/                     # Regras de negócio por domínio
│   │   ├── rastreio.py            #   fluxo produtivo, duplo bip, mesa/vidro, observação
│   │   ├── ordem_producao.py      #   OPs, etiquetas, importação
│   │   ├── apontamento_producao.py#   relatório por cliente + PDF
│   │   ├── fechamento_mes.py      #   fechamento mensal + backup SMB
│   │   ├── chat.py                #   chat global, menções e polling
│   │   ├── certificado.py         #   distribuição da CA local
│   │   ├── frete.py  custo.py  veiculo.py  usuario.py  permissao.py
│   │   └── relatorio.py  relatorio_mes.py
│   ├── templates/                 # 90 templates (inclui o widget do chat)
│   ├── static/                    # CSS, JS, imagens e bibliotecas locais
│   │   ├── css/casanova.css       #   design system (tema claro/escuro)
│   │   ├── css/glass.css          #   ajustes visuais (menu, cards)
│   │   └── js/html5-qrcode.min.js
│   ├── migrations/                # 61 migrações versionadas
│   ├── templatetags/              # versao.py (tag git), br.py (números BR)
│   ├── api.py                     # Endpoints REST
│   └── middleware.py              # Detecção de dispositivo
├── setup/                         # Configuração do projeto
│   ├── settings.py
│   ├── urls.py                    # inclui roteamento de mídia
│   └── wsgi.py
├── scripts/sync_versao.py         # sincroniza VERSION com a tag publicada
├── VERSION                        # 2.0.0 (fallback quando não há tag)
└── requirements.txt
```

**Números do código:** 44 modelos · ~120 rotas · 90 templates · 61 migrações · 219 commits.

---

## Como executar

### Pré-requisitos

- Python 3.14+
- PostgreSQL 16+
- *(Opcional)* Driver ODBC 18 for SQL Server — apenas para a integração com o ERP

### Instalação

```bash
# 1. Clonar
git clone https://github.com/casanova-system/casanova.git
cd casanova

# 2. Ambiente virtual
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
.venv\Scripts\activate           # Windows

# 3. Dependências
pip install -r requirements.txt

# 4. Configuração — criar .env na raiz com as credenciais
#    DB_NAME, DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, SECRET_KEY
#    FECHAR_MES_SENHA, BACKUP_SMB_USUARIO, BACKUP_SMB_SENHA
#    (e as variáveis FAKTORY_* para a integração com o ERP)

# 5. Banco de dados
python manage.py migrate
python manage.py createsuperuser

# 6. Executar
python manage.py runserver 0.0.0.0:8000
```

### Produção

```bash
python manage.py collectstatic --noinput
gunicorn setup.wsgi:application --bind 0.0.0.0:8000 --workers 4
```

O Nginx atua como proxy reverso e serve estáticos e mídia. Em produção, `DEBUG=False` exige que `/media/` seja roteado explicitamente (ver `setup/urls.py`) e que o serviço seja reiniciado após `collectstatic`.

**Deploy atual:** servidor Linux interno, `systemd` (`casanova.service`), gunicorn na porta 8000 e Nginx na 80. Sem DNS público: atualização por envio de arquivos + verificação de md5 e reinício do serviço.

---

## Versionamento

A versão mostrada na sidebar é a **maior tag semver** publicada no repositório (`v2.0.0`, `v2.1.0`, ...). O template tag `versao.py` lê as tags do git, com fallback para o arquivo `VERSION`.

Ao publicar uma tag `v*`, o script auxiliar `scripts/sync_versao.py` mantém o arquivo `VERSION` alinhado com a maior tag — pode ser rodado à mão depois do `git push --tags` ou plugado num workflow do GitHub (requer token com escopo `workflow`).

```bash
git tag v2.1.0 && git push origin v2.1.0
python scripts/sync_versao.py
```

---

## API REST

| Método | Endpoint | Descrição |
|---|---|---|
| `POST` | `/api/login/` | Autenticação por token |
| `POST` | `/api/logout/` | Encerramento de sessão |
| `GET` | `/api/perfil/` | Perfil e setor do usuário |
| `GET` | `/api/setores/` | Setores de produção ativos |
| `GET` | `/api/rastreios/` | Lista de OPs em rastreio |
| `GET` | `/api/rastreios/<op_id>/` | Detalhe e histórico de uma OP |
| `POST` | `/api/escanear/` | Registro de movimentação |

---

## Segurança

- **Permissões por rotina** verificadas na view (`requer_rotina`), não só no menu.
- **Segredos fora do código**: senha de fechamento, usuário/senha SMB e chaves ficam no `.env` (lido com `decouple`).
- **CA interna** para HTTPS na rede local, com página de instalação guiada por plataforma.
- **CSRF** em todos os POSTs, inclusive nos endpoints JSON do chat.
- **Auditoria**: cada movimentação guarda quem entrou, quem saiu e os horários.
- **Bloqueio de login** após tentativas repetidas.

---

## Licença

**Proprietário.** Desenvolvido e mantido internamente pela Casanova Esquadrias.
Todos os direitos reservados. Este repositório é privado; o código não é licenciado para uso externo.

---

<div align="center">

<br/>

# 🇺🇸 English

### Production management, traceability and shop-floor communication

**From material planning to shipping — every unit tracked, every workstation talking in real time.**

<br/>

</div>

## About

**Casanova System** is the internal platform that runs production at **Casanova Esquadrias**, a manufacturer of aluminium and glass window and door systems.

It solves three concrete shop-floor problems: **knowing where each order is** (sector, since when, why it stopped), **knowing whether a unit is leaving complete** (the picking sector records missing profiles on the second scan), and **making the factory talk** — a global chat with `@sector` mentions that opens the mentioned person's panel, like an internal WhatsApp.

Every production order gets a label with **QR Code + barcode**, and each sector records the hand-off with a single scan.

> This repository is **private** and the source code is proprietary.

## 2.x highlights

- **Dashboard**: live KPIs (orders in production, weight in production, monthly completions, busiest sector), per-sector chart and grouped routine shortcuts, in light and dark themes.
- **Factory chat**: draggable floating panel, author photo/name/sector, `@user` mentions with per-person tabs, “!” badge and notification sound, plus a full-screen view with minimise/close.
- **Picking observation**: on the second scan the picking sector records whether the order is leaving with missing profiles — stored in the movement history.
- **Traceability insights**: modernised charts and a month-end weight forecast based on bench output.
- **Production report** by customer with print/PDF in the company's visual standard.
- **Automatic versioning**: the sidebar version comes from the highest git tag.

## Dual-scan workflow

A workstation cannot hold a unit hostage while the next one is backed up, and no stage can be skipped. The first scan starts work; the second finishes it and *releases* the unit downstream. Out-of-order scans are rejected. Start and finish keep **separate user and timestamp fields**, because the operator who starts a job is often not the one who finishes it.

## Production flow

```
Planning → Picking → Cutting → Machining → Assembly Bench → Glazing* → Shipping
                                                              ↑ optional
```

\* Glazing applies only to glass products — decided at the bench, where the system already knows the final configuration.

## Modules

| Module | Purpose |
|---|---|
| **Manufacturing** | Orders, QR/barcode traceability, operator screen, benches, labels, shipping manifests |
| **Planning (PPCP)** | Stock balances, movements, material requests |
| **Purchasing** | Requests, supplier orders, suppliers |
| **Costing** | Cost per order, per sector and freight cost |
| **Sales** | Sales orders and quotations |
| **Finance** | Dashboard, payables, receivables, invoices |
| **People** | Employees by sector, users and per-routine permissions |
| **Fleet** | Own vehicles and shipping linkage |
| **Reports** | Production report (screen + PDF) and monthly closing |
| **Chat** | Global shop-floor channel with mentions and per-user tabs |
| **REST API** | Authenticated endpoints for devices and integrations |

## Stack

| Layer | Technology |
|---|---|
| **Backend** | Python 3.14 · Django 5.2 · Django REST Framework |
| **Primary database** | PostgreSQL 16 |
| **ERP integration** | Microsoft SQL Server via `mssql-django` + `pyodbc` |
| **Frontend** | Django Templates · Bootstrap 5 · vanilla JavaScript |
| **Code scanning** | `qrcode` · `python-barcode` · `html5-qrcode` |
| **Serving** | Gunicorn + Nginx · systemd |
| **Security** | Local CA, TLS, CSRF, per-routine permissions, secrets in `.env` |
| **Documents** | `openpyxl` · `pdfplumber` / `pypdfium2` · `reportlab` |
| **Realtime** | Incremental polling (chat and traceability) — no WebSocket dependency on the factory network |

## Codebase

44 domain models · ~120 routes · 90 templates · 61 migrations · 219 commits.

## License

**Proprietary.** Built and maintained internally by Casanova Esquadrias. All rights reserved.

---

<div align="center">
<br/>
<img src="core/static/img/logo_semfundo.png" alt="Casanova Esquadrias" width="150"/>
<br/>
<sub><b>Casanova Esquadrias</b> — precisão em cada esquadria</sub>
<br/>
<sub>Documentação mantida pela equipe de tecnologia</sub>
<br/><br/>
</div>
