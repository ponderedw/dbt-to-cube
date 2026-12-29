---
name: dbt-cube-sync
description: How to install and run dbt-cube-sync to generate Cube.js schemas from dbt models and sync them to BI tools, including row-level security setup
---

# dbt-cube-sync

Converts dbt models to Cube.js schemas. Reads `manifest.json` (and optionally `catalog.json`) directly — no dbt runtime needed. Syncs generated schemas to Superset, Tableau, and PowerBI.

## Installation

```bash
pip install dbt-cube-sync
# or in a Poetry project:
poetry add dbt-cube-sync
```

For database-based column type resolution, also install the driver:
```bash
pip install psycopg2-binary   # PostgreSQL
pip install snowflake-sqlalchemy  # Snowflake
pip install sqlalchemy-bigquery   # BigQuery
```

## Commands

### `sync-all` — full incremental pipeline (recommended)

```bash
dbt-cube-sync sync-all \
  --manifest ./target/manifest.json \
  --catalog  ./target/catalog.json \
  --output   ./cube_output

# with Superset sync
dbt-cube-sync sync-all \
  --manifest ./target/manifest.json \
  --catalog  ./target/catalog.json \
  --output   ./cube_output \
  --superset-url      http://localhost:8088 \
  --superset-username admin \
  --superset-password admin

# skip catalog, use live DB instead
dbt-cube-sync sync-all \
  --manifest       ./target/manifest.json \
  --sqlalchemy-uri postgresql://user:pass@localhost:5432/mydb \
  --output         ./cube_output

# force full rebuild (ignore cached state)
dbt-cube-sync sync-all -m manifest.json -c catalog.json -o ./cube_output --force-full-sync
```

| Option | Required | Description |
|--------|----------|-------------|
| `--manifest` / `-m` | Yes | Path to `manifest.json` |
| `--catalog` / `-c` | No* | Path to `catalog.json` |
| `--sqlalchemy-uri` / `-s` | No* | DB URI for column types |
| `--output` / `-o` | Yes | Output directory |
| `--state-path` | No | State file (default: `.dbt-cube-sync-state.json`) |
| `--force-full-sync` | No | Rebuild everything, ignore state |
| `--superset-url` | No | Superset base URL |
| `--superset-username` | No | Superset username |
| `--superset-password` | No | Superset password |
| `--cube-connection-name` | No | Cube connection name in Superset (default: `Cube`) |
| `--rag-api-url` | No | RAG API for embedding updates |

*Either `--catalog` or `--sqlalchemy-uri` is required.

### `dbt-to-cube` — Cube.js generation only

```bash
dbt-cube-sync dbt-to-cube \
  --manifest ./target/manifest.json \
  --catalog  ./target/catalog.json \
  --output   ./cube_output

# filter to specific models
dbt-cube-sync dbt-to-cube -m manifest.json -c catalog.json -o output/ \
  --models attendance_by_student_date,enrollment_summary
```

### `cube-to-bi` — BI sync only

```bash
dbt-cube-sync cube-to-bi superset \
  --cube-files ./cube_output \
  --url        http://localhost:8088 \
  --username   admin \
  --password   admin \
  --cube-connection-name Cube
```

## Row-level security

Needs 0.1.0a68 or later; earlier versions drop the policies of semantic models. Policies come from `cube_access_policy` in dbt: see the `dbt-semantic-layer` skill for the format. Set up these two things **before** deploying the first policy.

**1. Tell Cube where the groups are.** In every `cube.js` that loads the generated files, including the one CI uses for `validate-cubes`:

```js
module.exports = {
  contextToGroups: ({ securityContext }) => securityContext?.groups || [],
};
```

Without it, cubes with policies disappear for everyone.

**2. Give dbt-cube-sync a group that sees everything:**

```bash
export CUBE_API_GROUPS=Admin   # comma-separated for more than one
```

It goes into the token that `sync-all`, `cube-to-bi` and `validate-cubes` sign with `--cube-api-secret`; without the secret it does nothing. If the group is missing or wrong, Cube hides those cubes from the tool. Then `validate-cubes` reports them as missing, and a full `cube-to-bi superset` sync **deletes their Superset datasets**.

**Superset:** `sync-all` with the Superset options also creates a Superset row-level security rule for each policy with `row_level.filters`, turning `{ userAttributes.x }` into `{{ x }}`. The rules are created without roles, so assign roles in Superset. `cube-to-bi` does not create them. Queries that reach Cube through its SQL API need groups too, for example from `checkSqlAuth` in `cube.js`.

**Check the result:** `/cubejs-api/v1/meta`, called with a token that has the group, returns each cube's rules in `meta.access_policy`. That shows what is written, not that Cube enforces it. To see that, call `/cubejs-api/v1/sql` with a token for a limited group and look for the filter in the `WHERE`.

## Incremental state

State is stored in `.dbt-cube-sync-state.json`. On each run the tool:
1. Checksums every node in `manifest.json`
2. Compares against stored checksums
3. Regenerates only changed/added models; deletes `.js` files for removed models
4. Updates the state file

Delete the state file (or pass `--force-full-sync`) to trigger a full rebuild.

## Which models get picked up

A model is included if it sets `semantic_model: enabled: true`. It also needs at least one metric: a semantic model without metrics is skipped without a warning. See the `dbt-semantic-layer` skill for the full YAML.

## Column type resolution priority

1. `data_type:` explicitly set in the model's `.yml` column definition
2. `catalog.json` (from `dbt docs generate`)
3. Live database via `--sqlalchemy-uri`

If none of the above supply a type, the column defaults to `string`.
