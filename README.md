# agy-local-mcp

Serveur MCP stdio qui branche l'**Antigravity Python SDK** (`google-antigravity`) sur un endpoint OpenAI-compatible (vLLM / LiteLLM).

## Installation rapide (`uvx`)

Sans `git clone` ni chemin `--directory`, sur Linux / macOS / Windows :

```json
{
  "mcpServers": {
    "agy-local": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/ccdv-ai/agy-local-mcp",
        "agy-local-mcp"
      ],
      "env": {
        "VLLM_BASE_URL": "https://vllm.example.com/v1",
        "VLLM_API_KEY": "ta-cle-api"
      }
    }
  }
}
```

Seuls `VLLM_BASE_URL` et `VLLM_API_KEY` sont à renseigner (tu peux aussi les exporter en variables d'environnement système au lieu de les écrire dans le JSON). Pour mettre à jour : `uvx --refresh --from git+https://github.com/ccdv-ai/agy-local-mcp agy-local-mcp`.

## Pourquoi un proxy loopback intégré ?

Dans `google-antigravity==0.1.24`, `LocalOpenAIAgentConfig` utilise le proto `GemmaEndpoint`, qui n'expose que `base_url` (ni `api_key` ni `http_headers`).  
Ce serveur lance donc un petit proxy interne **strictement sur `127.0.0.1:<port_aléatoire>`** qui ajoute l'en-tête `Authorization: Bearer <VLLM_API_KEY>` vers `VLLM_BASE_URL` (avec support du streaming SSE).

## Outils exposés

- **`local_subagent`** : lance un vrai sous-agent autonome `google-antigravity` sur `large` (défaut), `medium` ou `small`.
  - Par défaut : **lecture seule** (`LIST_DIR`, `SEARCH_DIR`, `FIND_FILE`, `VIEW_FILE`, `FINISH`).
  - Avec `allow_edits=True` : ajoute `CREATE_FILE`, `EDIT_FILE`, `RUN_COMMAND` confinés au `workspace` via `policy.workspace_only`.
  - Garde-fou `max_model_calls` (défaut `12`, max `50`).
- **`local_ask`** : appel direct stateless `/chat/completions` sans boucle d'outils (rapide, idéal pour relecture type *Goldfish*).
- **`local_models`** : affiche la config (sans exposer la clé) et teste `GET /models`.

## Configuration

Variables d'environnement :

| Variable | Défaut | Description |
| :--- | :--- | :--- |
| `VLLM_BASE_URL` | `https://vllm.example.com/v1` | URL OpenAI-compatible (avec `/v1`) |
| `VLLM_API_KEY` | *(vide)* | Clé Bearer (obligatoire pour les endpoints protégés) |
| `VLLM_DEFAULT_MODEL` | `large` | Modèle par défaut |
| `VLLM_ALLOWED_MODELS` | `large,medium,small` | Alias autorisés |
| `AGY_LOCAL_ROOT` | *(libre)* | Dossier racine autorisé pour `workspace` et `context_files` (`*` pour désactiver) |
| `AGY_LOCAL_SCRATCH_TTL_DAYS` | `7` | Durée de rétention des dossiers dans `SCRATCH_ROOT` (`0` pour désactiver) |
| `VLLM_TIMEOUT_SECONDS` | `180` | Timeout HTTP vers l'upstream |

Voir [mcp_config.example.json](mcp_config.example.json) pour l'entrée à ajouter dans `~/.gemini/config/mcp_config.json`.

## Modes de `local_subagent`

- `mode="readonly"` (défaut) : `LIST_DIR`, `SEARCH_DIR`, `FIND_FILE`, `VIEW_FILE` uniquement.
- `mode="self"` : outils intégrés du SDK (fichiers, `RUN_COMMAND`, web, workflows, sous-agents à 1 niveau), serveurs MCP actifs de `mcp_config.json` (sauf `agy-local` et `disabled: true`; restreindre avec `mcp_servers=["godot"]`) et skills (globales + `.agents/skills` / `.gemini/skills` du workspace).
- `persist_session=True` : conserve l'état dans `<scratch_dir>/.agy_state` pour pouvoir reprendre une session en repassant le même `scratch_dir`.
- Retourne un pied de page concis (`model`, durée, nombre d'appels d'outils, `stop_reason`, `tokens`, `scratch_dir`).
- Pas d'historique de conversation du parent : passer `context` (résumé, tronqué à `AGY_LOCAL_MAX_CONTEXT_CHARS`, 8000 par défaut) et/ou `context_files` (chemins que l'agent lit lui-même).
- Limites : le confinement au workspace n'est pas vérifié en mode `self` (`RUN_COMMAND` actif). Variable optionnelle `AGY_LOCAL_MCP_CONFIG` pour pointer vers un autre `mcp_config.json`.

## `local_ask`

Appel direct `/chat/completions`. Passer `include_usage=True` pour inclure les tokens et le `reasoning_content` éventuel.

## Plugin Antigravity & Skills

Ce dépôt est directement packagé comme plugin Antigravity :

- [plugin.json](plugin.json) : manifeste du plugin `agy-local`.
- [mcp_config.json](mcp_config.json) : configuration MCP **sans clé API** (à fournir via la variable d'environnement système `VLLM_API_KEY`, et adapter `--directory` si cloné ailleurs).
- [skills/agy-local-delegation/SKILL.md](skills/agy-local-delegation/SKILL.md) : skill de délégation (`local_ask` / relecture Goldfish, `readonly`, `self`, reprise de session).
- [.agents/skills/agy-local-maintenance/SKILL.md](.agents/skills/agy-local-maintenance/SKILL.md) : skill de maintenance locale au dépôt.

> Si tu actives ce plugin dans Antigravity, retire l'entrée dupliquée `agy-local` de `~/.gemini/config/mcp_config.json` (son cycle de vie sera alors géré par le plugin).

## Tests

```powershell
uv run python -m unittest discover -s tests -v
```