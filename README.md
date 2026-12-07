# PapraStreamableMCP

Lightweight standalone MCP server that gives AI agents document search and retrieval in [Papra](https://papra.app), over the MCP **streamable HTTP** transport. It runs next to Papra (Docker Swarm or plain Docker Compose) on a shared internal network.

![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

## Architecture

```
Shared internal network (overlay in Swarm)

  papra (:1221) ◄── papra-mcp (:8001) ◄── LiteLLM / MCP client
                          ▲
                          └── (optional) reverse proxy ◄── external agents
```

- papra-mcp calls Papra's REST API with a Papra **API key** (`PAPRA_API_TOKEN`).
- Clients call papra-mcp with a separate **bearer token** (`MCP_AUTH_TOKEN`). Every path except `/health` requires it.
- No ports are published. Clients on the same network use Docker DNS; external access goes through your reverse proxy.

## Quick start

### 1. Build the image

Docker Swarm cannot build images during `docker stack deploy`, so build first:

```bash
git clone https://github.com/<your-user>/PapraStreamableMCP.git
cd PapraStreamableMCP
docker build -t papra-streamable-mcp:1.1.0 .
```

On a multi-node swarm, push the image to a registry every node can pull from, and set `PAPRA_MCP_IMAGE`:

```bash
docker tag papra-streamable-mcp:1.1.0 ghcr.io/<your-user>/papra-streamable-mcp:1.1.0
docker push ghcr.io/<your-user>/papra-streamable-mcp:1.1.0
```

On a single node (or when you pin the service to the node that built the image with the commented-out `placement` block in `docker-compose.yaml`), the local image is enough.

### 2. Configure

```bash
cp .env.example .env
openssl rand -hex 32        # use the output as MCP_AUTH_TOKEN
```

Set at least `PAPRA_API_TOKEN`, `MCP_AUTH_TOKEN` and `PAPRA_NETWORK` (the name of the existing network Papra is attached to; check with `docker network ls`).

**API key permissions** (create the key in Papra → Settings → API keys):

| Use | Permissions |
|-----|-------------|
| Read-only tools | `documents:read`, `tags:read` |
| Org auto-discovery and `list_organizations` | `organizations:read` (not needed if `PAPRA_ORG_ID` is set and you don't use `list_organizations`) |
| `upload_document` | `documents:create` |
| `update_document`, `add_tag_to_document`, `remove_tag_from_document` | `documents:update` |
| `create_tag` | `tags:create` |
| `delete_document` | `documents:delete` |

Give the key only what you need. For agents that should only read, also set `PAPRA_MCP_READ_ONLY=true`; write tools are then not registered at all.

### 3. Deploy

**Swarm:**

```bash
set -a; . ./.env; set +a     # docker stack deploy does not read .env by itself
docker stack deploy -c docker-compose.yaml papra-mcp
```

**Plain Docker Compose** (reads `.env` automatically):

```bash
docker compose up -d
```

**Merge into an existing stack:** copy the `papra-mcp:` service block and the `papra_net` network entry from `docker-compose.yaml` into your stack file.

### 4. Verify

```bash
docker service ps papra-mcp_papra-mcp           # Swarm
docker service logs papra-mcp_papra-mcp          # startup log shows API URL, org, mode

# From any container on the same network:
curl http://papra-mcp:8001/health
# {"status":"ok","service":"papra-mcp","version":"1.1.0"}

curl -i http://papra-mcp:8001/mcp                # 401 without a token (auth works)
```

## Portainer (Swarm)

1. Build and push the image (step 1). Portainer cannot build images for Swarm stacks.
2. **Stacks** → **Add stack** → **Repository**.
3. Repository URL: your fork of this repo. Compose path: `docker-compose.yaml`.
4. Under **Environment variables** add `PAPRA_API_TOKEN`, `MCP_AUTH_TOKEN`, `PAPRA_NETWORK`, `PAPRA_MCP_IMAGE`, and optionally `PAPRA_ORG_ID` / `PAPRA_MCP_READ_ONLY`.
5. **Deploy the stack**.

## LiteLLM integration

Connect over the internal network (no TLS needed). Use the URL **without a trailing slash**: `/mcp/` is redirected to `/mcp`, and redirects can break behind a path-prefixing proxy.

```yaml
# litellm config.yaml
mcp_servers:
  papra_documents:
    url: "http://papra-mcp:8001/mcp"
    transport: "http"
    auth_type: "bearer_token"
    auth_value: os.environ/PAPRA_MCP_AUTH_TOKEN
```

`auth_type: bearer_token` makes LiteLLM send `Authorization: Bearer <auth_value>`. If your LiteLLM version doesn't resolve `os.environ/` for `auth_value`, put the token in directly or use `static_headers: {Authorization: "Bearer ..."}`.

Via an external reverse proxy instead:

```yaml
    url: "https://docs.example.com/mcp/papra/mcp"
```

## Reverse proxy (optional, Caddy)

Only needed for clients outside the internal network. Add inside an existing site block:

```caddyfile
handle_path /mcp/papra/* {
    reverse_proxy papra-mcp:8001
}
```

`handle_path` strips `/mcp/papra`, so the external MCP URL is `https://<your-domain>/mcp/papra/mcp`. The server enforces `MCP_AUTH_TOKEN` itself; nothing extra is needed in Caddy. Streaming responses are flushed by Caddy automatically.

## Available MCP tools

### Read

| Tool | Description |
|------|-------------|
| `search_documents(query, page_index?, page_size?)` | Search with Papra filter syntax (`tag:x`, `name:y`, `date:>2024-01-01`) |
| `list_recent_documents(page_index?, page_size?, sort_field?, sort_order?)` | Sorted listing without a query |
| `get_document(document_id)` | Metadata, tags and a 1000-char content preview |
| `get_document_content(document_id, offset?, limit?)` | Full extracted (OCR) text, in chunks |
| `download_document(document_id)` | Original file, base64-encoded (limited by `MAX_FILE_BYTES`) |
| `list_tags()` | All tags with IDs and colors |
| `list_organizations()` | Organizations visible to the API key |

### Write (not registered when `PAPRA_MCP_READ_ONLY=true`)

| Tool | Description |
|------|-------------|
| `upload_document(file_base64, filename, ocr_languages?)` | Upload a new document (limited by `MAX_FILE_BYTES`) |
| `update_document(document_id, name?, content?)` | Rename, or **replace** the searchable text |
| `create_tag(name, color?, description?)` | Create a tag (`color` as `#RRGGBB`) |
| `add_tag_to_document(document_id, tag_id)` | Attach a tag |
| `remove_tag_from_document(document_id, tag_id)` | Detach a tag |
| `delete_document(document_id)` | Move to trash |

Write tools carry MCP annotations (`destructiveHint`, `idempotentHint`) so clients can ask for confirmation. All failures (Papra errors, invalid IDs, size limits) come back as MCP tool errors (`isError: true`) with a short message.

## Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PAPRA_API_TOKEN` | **required** | Papra API key, sent as `Authorization: Bearer …` |
| `MCP_AUTH_TOKEN` | **required** | Token clients must send to this server (`openssl rand -hex 32`) |
| `PAPRA_URL` | `http://papra:1221/api` | Papra API base URL (service name + port on the shared network) |
| `PAPRA_ORG_ID` | auto-discover | Organization ID. Required if the key sees more than one org |
| `PAPRA_MCP_READ_ONLY` | `false` | `true` hides all write tools |
| `MAX_RESULT_CHARS` | `4000` | Max characters per text tool response |
| `MAX_FILE_BYTES` | `10485760` (10 MiB) | Max upload/download size. Keep well under the memory limit: a file is held in memory about 3× during transfer |
| `MCP_HOST` | `0.0.0.0` | Bind address |
| `MCP_PORT` | `8001` | Listen port |

Compose/stack-only variables:

| Variable | Description |
|----------|-------------|
| `PAPRA_NETWORK` | **Required.** Existing network shared with Papra (and LiteLLM / reverse proxy) |
| `PAPRA_MCP_IMAGE` | Image to deploy (default `papra-streamable-mcp:1.1.0`) |

## Resources

The stack limits the service to 160 MB RAM and 0.5 CPU. Measure on your own host with `docker stats` and adjust; raise the memory limit if you raise `MAX_FILE_BYTES`. The server runs in stateless HTTP mode (no per-session state), so it is safe to run more than one replica.

## Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| Container exits: `Missing required environment variable(s)` | Set `PAPRA_API_TOKEN` and `MCP_AUTH_TOKEN` |
| `docker stack deploy` fails on a `:?` variable | Export the variables first (`set -a; . ./.env; set +a`) or set them in Portainer |
| Client gets `401 unauthorized` | Client isn't sending `Authorization: Bearer <MCP_AUTH_TOKEN>`; check LiteLLM `auth_type` / `auth_value` |
| Tool error `Papra returned HTTP 401` | `PAPRA_API_TOKEN` invalid or revoked |
| Tool error `Papra returned HTTP 403` | API key lacks the permission for that tool (see the permissions table) |
| `No organizations visible to this API key` | Key lacks `organizations:read`; add it or set `PAPRA_ORG_ID` |
| `API key sees N organizations; set PAPRA_ORG_ID` | Pick one of the listed IDs and set `PAPRA_ORG_ID` |
| `Papra unreachable: ConnectError` | Wrong `PAPRA_URL` (service name / port), or the two services aren't on the same network |
| Service stuck in `Pending` / `No such image` | Image not available on the scheduled node: push it to a registry, or pin the service with `placement` |
| Client error after a redirect | Use `…/mcp`, not `…/mcp/` |
| Container restarts with exit code 137 | Out of memory: lower `MAX_FILE_BYTES` or raise the memory limit |

## Migrating to Papra's built-in MCP server

Papra has an upstream MCP server in development ([@czepter's branch](https://github.com/papra-hq/papra/compare/main...czepter:papra:feat/upstream-mcp-server)). Until it is merged and released, its configuration and tool set may change.

This server and the upstream one can run side by side: they are separate endpoints that both call Papra's API. When the upstream server ships:

1. Enable it in Papra as described in Papra's release notes.
2. Add it to LiteLLM as a second `mcp_servers` entry and compare behavior.
3. Update agent prompts that refer to tools by name; upstream tool names differ.
4. Remove the `papra_documents` entry from LiteLLM, then remove this service.

## License

MIT
