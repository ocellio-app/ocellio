# Quickstart

From a fresh clone to an agent that uses ocellio as its memory, in five steps.

You need Docker with Compose v2 and `openssl`. With semantic search (the
default) plan for 3–4 GB of RAM and a one-time ~2.5 GB model download; without
it, 1 GB is enough (see [Small machines](#small-machines)).

## 1. Start ocellio

```bash
git clone https://github.com/ocellio-app/ocellio.git && cd ocellio
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
docker compose up -d
docker compose logs app | grep "setup code"
```

The last line prints a one-time setup code. If it is empty, wait a few seconds
for the app to start and run it again.

## 2. Create the first admin

Open <http://localhost:8080/bootstrap>, paste the setup code and register a
passkey (Touch ID, Face ID, Windows Hello or a security key). The code works
once, for 24 hours, and stops working when the first passkey exists.

Later you sign in with **Sign in with passkey** on `/login`.

## 3. Create an agent

*Settings → Agents & apps → Create an agent.* Give it a name such as
`laptop-claude`. The token (`pt_…`) is shown once; keep it for the next step.

## 4. Connect your MCP client

Point the client at `http://localhost:8080/mcp` and send the token as a header:

```
Authorization: Bearer pt_…
```

For Claude Code:

```bash
claude mcp add --transport http ocellio http://localhost:8080/mcp \
  --header "Authorization: Bearer pt_…"
```

Clients that sign in with OAuth instead of a token (for example claude.ai
custom connectors) need a public HTTPS address, see [HTTPS](#https).

## 5. Give the agent its prompt

*Settings → Agent prompts* has ready-made texts that tell an agent to load its
context at the start, search before it answers, save what it learns and leave a
handoff at the end. Copy the one that fits:

| Prompt | Where it goes |
| --- | --- |
| Full system prompt | System prompt of your own agents |
| Project instructions | claude.ai project, ChatGPT custom instructions, any chat client with an instructions field |
| Coding agents | `CLAUDE.md` for Claude Code, `AGENTS.md` for Codex and others |
| Personal second brain | A private assistant, on top of one of the above |

Ask the agent something about your work. It reads and writes the graph; you
see the entries under **Knowledge** and the activity under **Pulse**.

## Next

### Small machines

Without embeddings ocellio uses word search only (including character search
for Chinese and Japanese):

```bash
docker compose -f docker-compose.yml -f docker-compose.stub.yml up -d
```

### HTTPS

Passkeys work on `localhost` or over HTTPS only. Put a TLS reverse proxy
(Caddy, Traefik, nginx) in front of port 8080 and set in `.env`:

```
OCELLIO_PUBLIC_ORIGIN=https://ocellio.example.org
OCELLIO_RP_ID=ocellio.example.org
```

Then run `docker compose up -d` again.

### Backups and updates

Backups run every hour, encrypted; copy the backup key somewhere safe. Details,
updates and the optional admin token: [README](../README.md#self-hosting-quickstart).
