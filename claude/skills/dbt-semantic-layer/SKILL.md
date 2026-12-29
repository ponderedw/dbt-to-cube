---
name: dbt-semantic-layer
description: How to annotate dbt models so dbt-cube-sync generates Cube.js schemas — covers inline MetricFlow entities, dimensions, metrics, filters, joins, pre-aggregations, and row-level security (access policies)
---

# dbt Semantic Layer

`dbt-cube-sync` reads `manifest.json` and generates Cube.js schemas from semantic layer definitions written inline on each dbt model, in native MetricFlow format.

**Minimum versions:** dbt 1.9+ or dbt-fusion 2.x; `dbt-cube-sync` 0.1.0a46+ (0.1.0a68+ for row-level security); `dbt_simple_metrics` 1.0.9+ (if used).

**Non-negotiable rules:**
- Every metric and every dimension must have a `label:` and a `description:`. They appear in downstream BI tools and power semantic search — a metric without them is incomplete.
- dbt is the single source of truth. Generated Cube.js files and BI datasets are never edited by hand.
- Tune query performance at the warehouse level (materialization strategy, clustering, sort/distribution keys). Cube pre-aggregations are a supported escape hatch but should not be the first tool reached for.

---

## Defining the semantic layer inline

The semantic model is embedded directly inside the model's `.yml` file. Each column carries its `entity:` or `dimension:` role, and metrics are listed at the model level. dbt compiles everything into `manifest['semantic_models']` and `manifest['metrics']`.

```yaml
# models/attendance_by_student_date.yml
version: 2
models:

  - name: attendance_by_student_date
    description: "One row per student per in-session day."

    semantic_model:
      enabled: true

    agg_time_dimension: date_of_attendance  # default time dim for all metrics

    columns:
      # --- entities (join keys) ---
      - name: student_id_date
        config:
          meta:
            primary-key: true      # → Cube.js primaryKey: true
        entity:
          type: primary

      - name: year_id
        entity:
          type: foreign

      - name: student_id
        entity:
          type: foreign

      # --- time dimension ---
      - name: date_of_attendance
        granularity: day
        dimension:
          type: time

      # --- categorical dimensions ---
      - name: school_year
        dimension:
          type: categorical

      - name: grade_level
        dimension:
          type: categorical

      - name: presence_status_cd
        dimension:
          type: categorical

    metrics:
      - name: present_days
        description: "Days present, excluding ODP students."
        type: simple
        agg: sum
        expr: >
          case
            when current_odp <> 0 then 0
            when presence_status_cd is null then 1
            when upper(presence_status_cd) = 'PRESENT' then 1
            else 0
          end
        fill_nulls_with: 0

      - name: total_days_enrolled
        type: simple
        agg: sum
        expr: "case when current_odp = 0 then 1 else 0 end"
        fill_nulls_with: 0

      - name: total_days_enrolled_including_odp
        type: simple
        agg: count
        expr: date_of_attendance    # counts non-null values; use expr: 1 to count rows
        fill_nulls_with: 0

    config:
      meta:
        owner: [data-team@example.com]
        contains_pii: true
```

**Key rules:**
- `semantic_model: enabled: true` opts the model into MetricFlow processing.
- Column roles are set with `entity: type:` (primary/foreign) or `dimension: type:` (categorical/time).
- `agg_time_dimension:` at the model level sets the default time dimension.
- Metrics are a list under `metrics:` on the model, each with `type: simple`, `agg:`, and `expr:`.
- `agg: count` counts non-null values of `expr`. Use `expr: 1` to count all rows.
- `fill_nulls_with:` is a MetricFlow hint; it is not forwarded to Cube.js.

### Aggregation types

Values for `agg:` on a `type: simple` metric:

| `agg:` | SQL | Cube.js measure type |
|--------|-----|----------------------|
| `sum` | `SUM(expr)` | `sum` |
| `average` | `AVG(expr)` | `avg` |
| `min` | `MIN(expr)` | `min` |
| `max` | `MAX(expr)` | `max` |
| `count` | `COUNT(expr)` | `count` |
| `count_distinct` | `COUNT(DISTINCT expr)` | `countDistinct` |

Write `average`, not `avg` — dbt rejects `avg`.

Do not use `median`, `percentile`, or `sum_boolean`. dbt accepts them, but dbt-cube-sync currently generates incorrect measures for them. Instead of `sum_boolean`, use `agg: sum` with `expr: "case when <condition> then 1 else 0 end"`.

---

## Common patterns

### CASE WHEN vs `filter:` — semantically different operations

These are not alternatives. Choose based on what the SQL must do:

| Pattern | Where it goes | What it does |
|---------|---------------|--------------|
| `case when … then v else null end` in `expr:` | on the metric | **Pre-aggregation** — controls what rows contribute to the SUM/COUNT |
| `filter:` on the metric | top-level on the metric | **Post-aggregation** — restricts which grouped rows are returned, like a WHERE on the outer query |

Use CASE WHEN in `expr:` for conditional aggregation (the dominant pattern — exclusion logic, scoring, presence flags):

```yaml
expr: "case when is_odp = 0 then amount else null end"
```

Use `filter:` only when you need to expose a categorical restriction as a parameterizable slice in Cube / BI (e.g. `country = 'US'` on a count metric). Never use `filter:` as a substitute for CASE WHEN when the goal is conditional inclusion in the aggregation itself.

### Backtick safety in descriptions

Descriptions are written as JavaScript template literals in the generated Cube.js file. Any backtick in a description is automatically replaced with a single quote by the generator, so raw SQL examples in descriptions are safe to write.

### Cross-model joins

A `foreign` entity whose name matches a `primary` or `unique` entity on another model automatically generates a Cube.js `joins:` block with `many_to_one` cardinality.

### Pre-aggregations

Add `pre_aggregations:` under `semantic_model.config.meta`. Under the model's own `config.meta` they are silently ignored.

```yaml
models:
  - name: orders
    semantic_model:
      enabled: true
      config:
        meta:
          pre_aggregations:          # optional rollup caching
            orders_by_region_monthly:
              type: rollup
              measures: [total_revenue]
              dimensions: [region]
              time_dimension: created_at
              granularity: month
              refresh_key:
                every: "1 day"
```

The `measures` and `dimensions` lists reference metric and dimension names on the model; `time_dimension` references a time dimension name.

### Row-level security (access policies)

Add `cube_access_policy:` under the model's own `config.meta`. This is the opposite of `pre_aggregations:`: under `semantic_model.config.meta` it is silently ignored.

```yaml
models:
  - name: orders
    config:
      meta:
        cube_access_policy:
          - group: Admin
            row_level:
              allow_all: true          # sees every row
          - group: Public
            row_level:
              filters:
                - member: country      # a dimension of this model
                  operator: equals
                  values:
                    - "{ userAttributes.country }"
    semantic_model:
      enabled: true
```

The list is copied as written into the cube's `access_policy`, so anything Cube accepts there works, including `member_level`. A second copy goes into the cube's `meta.access_policy`, because Cube's `/v1/meta` returns `meta` but never `access_policy`. Write only `cube_access_policy`; the generator makes both.

**Rules:**
- Once a cube has a policy, anyone without a matching group cannot see it at all. Always include a group that sees everything.
- Group names must match the groups in the Cube token exactly, including case.
- Use single braces, `{ userAttributes.x }`. Double braces are Jinja. Cube Core reads the value from `cubeCloud.userAttributes.x` in the token; `{ securityContext.x }` reads it from the top level instead.
- Every attribute a filter uses must be in the token. Without it Cube returns no rows or an error.
- `member:` must be a dimension of the same model. To filter by a joined table's column, add that column to this model.
- Anyone who can see a cube through Cube's API can read its rules in `meta`. Leave secrets and personal data out of fixed `values:`.
- A cross-model view takes the policies of its cubes. When two cubes have a policy for the same group, the view keeps the one from the cube that comes first alphabetically. The cubes' own policies still apply.

Policies work only if Cube knows each person's groups. `cube.js` must have `contextToGroups`, or every policy for a named group denies everyone. See "Row-level security" in the `dbt-cube-sync` skill before deploying the first policy.

### `format` and `filter` on metrics

`filter:` and `format:` follow different rules because one is native MetricFlow and the other is not:

| Field | Placement | Syntax |
|-------|-----------|--------|
| `filter:` | top-level on the metric | `{{ Dimension('entity__col') }} = 'val'` |
| `format:` | `config.meta.format` | `"percent"` or `"currency"` |

```yaml
metrics:
  - name: us_orders
    label: "US Orders"
    description: "Count of orders from the United States."
    type: simple
    agg: count
    expr: 1
    filter: "{{ Dimension('order__country') }} = 'US'"   # top-level, native MetricFlow

  - name: return_rate
    label: "Return Rate"
    description: "Returned orders as a share of total orders."
    type: ratio
    numerator: returned_orders
    denominator: total_orders
    config:
      meta:
        format: "percent"   # config.meta only — not a native MetricFlow field
```

`filter:` uses `{{ Dimension('entity__col') }}` where `entity` is the entity name and `col` is the dimension name. dbt-cube-sync converts this to `${CUBE}.col` in the generated Cube.js `filters:` block. The `entity__` prefix is stripped automatically.

### Derived metrics

For `type: derived`, reference other metrics by name in `expr:`; list them under `input_metrics:`:

```yaml
metrics:
  - name: sessions
    label: "Sessions"
    description: "Total session count."
    type: simple
    agg: count
    expr: session_id

  - name: conversions
    label: "Conversions"
    description: "Sessions that resulted in a conversion."
    type: simple
    agg: sum
    expr: is_converted

  - name: conversion_rate
    label: "Conversion Rate"
    description: "Conversions divided by total sessions."
    type: derived
    expr: conversions / sessions
    input_metrics:
      - name: conversions
      - name: sessions
    config:
      meta:
        format: "percent"
```

**Prefer `type: ratio` for binary x ÷ y metrics** — it has explicit `numerator:` / `denominator:` fields, is easier for BI tools to interpret, and signals intent clearly. Use `type: derived` only when the formula involves more than two input metrics or non-division arithmetic.
