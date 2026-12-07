# PapraStreamableMCP

Lightweight standalone MCP server that gives AI agents document search and retrieval in [Papra](https://papra.app), over the MCP **streamable HTTP** transport. It runs next to Papra (Docker Swarm or plain Docker Compose) on a shared internal network.

![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

## Architecture

Recommended setup, with an MCP gateway in front:

```
  agent A ──key A──┐
  agent B ──key B──┼──► LiteLLM ──MCP_AUTH_TOKEN──► papra-mcp ──API key──► papra
  agent C ──key C──┘   (MCP gateway)                 (:8001)                (:1221)

  LiteLLM, papra-mcp and papra share one internal network (overlay in Swarm).
  LiteLLM handles per-agent keys, access control and central logging.
```

- papra-mcp calls Papra's REST API with a Papra **API key** (`PAPRA_API_TOKEN`).
- The gateway calls papra-mcp with a separate **bearer token** (`MCP_AUTH_TOKEN`). Every path except `/health` requires it. Agents never see this token or the Papra key.
- Agents authenticate to the gateway with their own keys, so each agent can be allowed or denied this server individually and its tool calls show up under its own key.
- No ports are published. papra-mcp is reachable only on the internal network.

A gateway is recommended, not required: papra-mcp is a standard streamable-HTTP MCP server, and any MCP client that can send a bearer token can use it directly (see [Direct access without a gateway](#direct-access-without-a-gateway)).

## Quick start

### 1. Build the image

Docker Swarm cannot build images during `docker stack deploy`, so build first:

```bash
git clone https://github.com/<your-user>/PapraStreamableMCP.git
cd PapraStreamableMCP
docker build -t papra-streamable-mcp:1.2.0 .
```

On a multi-node swarm, push the image to a registry every node can pull from, and set `PAPRA_MCP_IMAGE`:

```bash
docker tag papra-streamable-mcp:1.2.0 ghcr.io/<your-user>/papra-streamable-mcp:1.2.0
docker push ghcr.io/<your-user>/papra-streamable-mcp:1.2.0
```

Or let GitHub build it: the included workflow (`.github/workflows/docker-publish.yml`) builds `linux/amd64` and `linux/arm64` images and pushes them to `ghcr.io/<owner>/papra-streamable-mcp` on every push to `main` (tag `main`) and on version tags like `v1.1.0` (tags `1.1.0`, `1.1`, `latest`). New GHCR packages are private: make the package public in its GitHub settings, or run `docker login ghcr.io` on each Swarm node.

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
| `list_custom_properties`, `get_document_custom_properties` | add `custom-properties:read` |
| Org auto-discovery and `list_organizations` | `organizations:read` (not needed if `PAPRA_ORG_ID` is set and you don't use `list_organizations`) |
| `upload_document` | `documents:create` |
| `update_document`, `replace_document_content`, `reprocess_document` | `documents:update` |
| `add_tag_to_document`, `remove_tag_from_document`, `batch_tag_documents` | `documents:update`, `tags:read` |
| `set_document_custom_property`, `clear_document_custom_property` | `documents:update`, `custom-properties:read` |
| `create_tag` / `update_tag` / `delete_tag` | `tags:create` / `tags:update` / `tags:delete` |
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
# {"status":"ok","service":"papra-mcp","version":"1.2.0"}

curl -i http://papra-mcp:8001/mcp                # 401 without a token (auth works)
```

## Portainer (Swarm)

1. Build and push the image (step 1). Portainer cannot build images for Swarm stacks.
2. **Stacks** → **Add stack** → **Repository**.
3. Repository URL: your fork of this repo. Compose path: `docker-compose.yaml`.
4. Under **Environment variables** add `PAPRA_API_TOKEN`, `MCP_AUTH_TOKEN`, `PAPRA_NETWORK`, `PAPRA_MCP_IMAGE`, and optionally `PAPRA_ORG_ID` / `PAPRA_MCP_READ_ONLY`.
5. **Deploy the stack**.

## Recommended: behind LiteLLM as an MCP gateway

[LiteLLM](https://docs.litellm.ai/docs/mcp) can proxy and aggregate many MCP servers behind one endpoint. Running papra-mcp behind it gives you:

- **One endpoint for agents**: agents connect to LiteLLM, not to each MCP server.
- **Per-agent keys**: each agent uses its own LiteLLM virtual key; `MCP_AUTH_TOKEN` stays a secret between LiteLLM and papra-mcp.
- **Access control**: allow or deny this server (or single tools) per key or team.
- **Central logging**: every tool call goes through LiteLLM and is attributed to the calling key.

### 1. Register papra-mcp in LiteLLM

LiteLLM reaches papra-mcp over the internal network (no TLS needed). Use the URL **without a trailing slash**: `/mcp/` is redirected to `/mcp`.

```yaml
# litellm config.yaml
mcp_servers:
  papra_documents:
    url: "http://papra-mcp:8001/mcp"
    transport: "http"
    auth_type: "bearer_token"
    auth_value: os.environ/PAPRA_MCP_AUTH_TOKEN   # same value as MCP_AUTH_TOKEN
```

`auth_type: bearer_token` makes LiteLLM send `Authorization: Bearer <auth_value>`. If your LiteLLM version doesn't resolve `os.environ/` for `auth_value`, put the token in directly or use `static_headers: {Authorization: "Bearer ..."}`.

### 2. Decide which agents may use it

Grant the server per key (or per team with `/team/new`) through `object_permission`:

```bash
curl -X POST "http://litellm:4000/key/generate" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "key_alias": "invoice-agent",
        "object_permission": {
          "mcp_servers": ["papra_documents"],
          "mcp_tool_permissions": {
            "papra_documents": ["search_documents", "get_document", "get_document_content"]
          }
        }
      }'
```

`mcp_tool_permissions` is optional and narrows the key to specific tools. Without any `object_permission` lists, a key can reach every MCP server, so set them explicitly (see `require_key_mcp_access_defined` in LiteLLM's [MCP permission docs](https://docs.litellm.ai/docs/mcp_control)). Field names can change between LiteLLM versions; check the docs for yours.

To give some agents write access and others read-only, you can also run two instances (one with `PAPRA_MCP_READ_ONLY=true`) and register both in LiteLLM.

### 3. Point agents at LiteLLM

Agents use LiteLLM's MCP endpoint with their own key. To expose only this server, put its name in the path:

```json
{
  "url": "http://litellm:4000/papra_documents/mcp",
  "headers": { "x-litellm-api-key": "Bearer sk-<agent-key>" }
}
```

`http://litellm:4000/mcp` serves all MCP servers the key is allowed to use.

## Direct access without a gateway

Any MCP client on the internal network can connect directly to `http://papra-mcp:8001/mcp` with `Authorization: Bearer <MCP_AUTH_TOKEN>`. All such clients share one token and are not distinguished from each other.

For clients outside the network, publish it through a reverse proxy. Caddy example, inside an existing site block:

```caddyfile
handle_path /mcp/papra/* {
    reverse_proxy papra-mcp:8001
}
```

`handle_path` strips `/mcp/papra`, so the external MCP URL is `https://<your-domain>/mcp/papra/mcp`. The server enforces `MCP_AUTH_TOKEN` itself; nothing extra is needed in Caddy. If you use LiteLLM, publish LiteLLM instead and leave papra-mcp internal.

## Available MCP tools

### Read

| Tool | Description |
|------|-------------|
| `search_documents(query, page_index?, page_size?)` | Search with Papra filter syntax (`tag:x`, `name:y`, `date:>2024-01-01`, custom properties like `status:paid` or `has:status`) |
| `list_recent_documents(page_index?, page_size?, sort_field?, sort_order?)` | Sorted listing without a query |
| `get_document(document_id)` | Metadata, tags, notes and a 1000-char content preview |
| `get_document_content(document_id, offset?, limit?)` | Full extracted (OCR) text, in chunks |
| `download_document(document_id)` | Original file, base64-encoded (limited by `MAX_FILE_BYTES`) |
| `list_tags()` | All tags with IDs and colors |
| `list_organizations()` | Organizations visible to the API key |
| `get_statistics()` | Document counts and storage sizes, active and in trash |
| `get_document_activity(document_id, page_index?, page_size?)` | Document history: created, updated, tagged, untagged |
| `list_custom_properties()` | Custom property definitions with IDs, types and select options |
| `get_document_custom_properties(document_id)` | Custom property values set on a document |

### Write (not registered when `PAPRA_MCP_READ_ONLY=true`)

| Tool | Description |
|------|-------------|
| `upload_document(file_base64, filename, ocr_languages?)` | Upload a new document (limited by `MAX_FILE_BYTES`) |
| `update_document(document_id, name?, notes?, document_date?)` | Metadata only: rename, set notes (max 2048 chars, Papra 26.5.0+), set the document date (`YYYY-MM-DD`) |
| `replace_document_content(document_id, content)` | **Replace** the whole extracted (OCR) text; kept separate because it overwrites what search runs on |
| `reprocess_document(document_id)` | Re-run OCR on the original file (rate-limited by Papra) |
| `create_tag(name, color?, description?)` | Create a tag (`color` as `#RRGGBB`) |
| `update_tag(tag_id, name?, color?, description?)` | Rename a tag or change its color or description |
| `delete_tag(tag_id)` | Delete a tag (removes it from all documents) |
| `add_tag_to_document(document_id, tag_id)` | Attach a tag |
| `remove_tag_from_document(document_id, tag_id)` | Detach a tag |
| `batch_tag_documents(add_tag_ids?, remove_tag_ids?, document_ids? \| query?)` | Add/remove up to 50 tags on up to 1000 listed documents, or on all documents matching a search |
| `set_document_custom_property(document_id, property_id, value)` | Set a custom property value (type-dependent: text, number, date, boolean, option IDs) |
| `clear_document_custom_property(document_id, property_id)` | Remove a custom property value |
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
| `PAPRA_MCP_IMAGE` | Image to deploy (default `papra-streamable-mcp:1.2.0`) |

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
