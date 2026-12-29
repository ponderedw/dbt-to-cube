"""
dbt manifest parser - extracts models, metrics, and column information
"""
import json
import os
from typing import Any, Dict, List, Optional
from pathlib import Path

from .models import DbtModel, DbtColumn, DbtMetric, DbtPreAggregation, DbtRefreshKey
from .db_inspector import DatabaseInspector
from .macro_resolver import MacroResolver


def _map_dbt_format(format_str: Optional[str]) -> Optional[str]:
    """Map a dbt format hint to a Cube.js format string."""
    if not format_str:
        return None
    fmt = format_str.strip()
    fmt_lower = fmt.lower()
    if fmt_lower == 'percent' or '%' in fmt:
        return 'percent'
    if fmt_lower == 'currency' or fmt.startswith('$'):
        return 'currency'
    return fmt or None


class DbtParser:
    """Parses dbt manifest.json to extract model and metric information"""

    def __init__(
        self,
        manifest_path: str,
        catalog_path: Optional[str] = None,
        sqlalchemy_uri: Optional[str] = None,
        model_filter: Optional[List[str]] = None,
    ):
        """
        Initialize the parser

        Args:
            manifest_path: Path to dbt manifest.json file
            catalog_path: Optional path to dbt catalog.json for column types
            sqlalchemy_uri: Optional SQLAlchemy URI to connect to database for column types
            model_filter: Optional list of model names to process (if None, processes all models)
        """
        self.manifest_path = manifest_path
        self.catalog_path = catalog_path
        self.sqlalchemy_uri = sqlalchemy_uri
        self.model_filter = model_filter
        self.manifest = self._load_manifest()
        self.catalog = self._load_catalog() if catalog_path else None
        self.db_inspector = DatabaseInspector(sqlalchemy_uri) if sqlalchemy_uri else None
        self.macro_resolver = MacroResolver.from_manifest(self.manifest)
    
    def _load_manifest(self) -> dict:
        """Load the dbt manifest.json file"""
        if not os.path.exists(self.manifest_path):
            raise FileNotFoundError(f"Manifest file not found: {self.manifest_path}")
        
        with open(self.manifest_path, 'r') as f:
            return json.load(f)
    
    def _load_catalog(self) -> dict:
        """Load the dbt catalog.json file if available"""
        if not self.catalog_path or not os.path.exists(self.catalog_path):
            return None
        
        try:
            with open(self.catalog_path, 'r') as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not load catalog file {self.catalog_path}: {e}")
            return None
    
    def parse_models(self, node_ids_filter: Optional[List[str]] = None) -> List[DbtModel]:
        """
        Extract models with metrics and columns from manifest

        Args:
            node_ids_filter: Optional list of node_ids to parse (for incremental sync).
                             If provided, only these specific nodes are processed.

        Returns:
            List of DbtModel instances
        """
        models = []
        nodes = self.manifest.get('nodes', {})

        for node_id, node_data in nodes.items():
            # Only process models
            if node_data.get('resource_type') != 'model':
                continue

            # Apply node_ids filter if specified (for incremental sync)
            if node_ids_filter is not None and node_id not in node_ids_filter:
                continue

            # Apply model filter if specified
            model_name = node_data.get('name', '')
            if self.model_filter and model_name not in self.model_filter:
                continue

            # Check if model has metrics BEFORE parsing (avoid unnecessary DB lookups)
            config = node_data.get('config', {})
            meta = config.get('meta', {})
            metrics = meta.get('metrics', {})
            if not metrics:
                continue

            model = self._parse_model(node_id, node_data)
            # Include models that have columns (measures already confirmed above)
            if model and model.columns:
                models.append(model)

        # Close database inspector if it was used
        if self.db_inspector:
            self.db_inspector.close()

        return models

    def get_manifest_nodes_with_metrics(self) -> Dict[str, dict]:
        """
        Get all manifest nodes that have metrics defined.

        This is used by the StateManager to compare checksums for incremental sync.

        Returns:
            Dict of node_id -> node_data for all models with metrics
        """
        nodes_with_metrics = {}
        nodes = self.manifest.get('nodes', {})

        for node_id, node_data in nodes.items():
            # Only process models
            if node_data.get('resource_type') != 'model':
                continue

            # Apply model filter if specified
            model_name = node_data.get('name', '')
            if self.model_filter and model_name not in self.model_filter:
                continue

            # Check if model has metrics defined
            config = node_data.get('config', {})
            meta = config.get('meta', {})
            metrics = meta.get('metrics', {})

            if metrics:
                nodes_with_metrics[node_id] = node_data

        return nodes_with_metrics

    def get_manifest_semantic_model_nodes(self) -> Dict[str, dict]:
        """
        Return MetricFlow semantic model entries as synthetic manifest node stubs.

        The state manager tracks models by node_id.  MetricFlow cubes are saved
        with IDs like ``semantic_model.<project>.<name>`` but those keys live in
        ``manifest['semantic_models']``, not ``manifest['nodes']``.
        Without this method, the removal check sees those IDs in the previous
        state but not in ``manifest_nodes`` (which only covers ``nodes`` with
        metrics) and wrongly deletes the generated files.
        """
        nodes: Dict[str, dict] = {}
        for sm_id, sm_data in self.manifest.get('semantic_models', {}).items():
            # Use the same synthetic key format as MetricFlowParser so state
            # node_ids always match: semantic_model.<name>.<name>
            sm_name = sm_data.get('name') or sm_id.rsplit('.', 1)[-1]
            synthetic_id = f"semantic_model.{sm_name}.{sm_name}"
            nodes[synthetic_id] = {
                'checksum': {'checksum': ''},
                'config': {'meta': sm_data},
            }
        return nodes

    def parse_metricflow_models(self) -> List[DbtModel]:
        """
        Parse MetricFlow semantic models and metrics from manifest.json.

        dbt compiles ``semantic_models`` and ``metrics`` YAML blocks into the
        manifest (``manifest['semantic_models']`` / ``manifest['metrics']``),
        so no separate project directory scan is needed.

        Returns an empty list when no MetricFlow definitions are present.
        Cross-model measures (SQL with ${OtherCube.xxx} refs) are excluded —
        they live in view files generated by parse_metricflow_views() instead.
        """
        from .metricflow_parser import MetricFlowParser
        import re
        mf_parser = MetricFlowParser(self.manifest)
        models = mf_parser.parse()
        # Strip out cross-model measures so they don't duplicate the view measures
        cross_ref = re.compile(r'\$\{[A-Z][A-Za-z0-9]*\.[^}]+\}')
        for m in models:
            m.metrics = {k: v for k, v in m.metrics.items()
                         if not (v.sql and cross_ref.search(v.sql))}
        return models

    def parse_metricflow_views(self) -> 'List':
        """Extract cross-model MetricFlow metrics as Cube.js CubeViewSchema objects.

        A metric is cross-model when its SQL expression (after metricflow_parser
        converts it) contains a reference like ${OtherCube.measure_name}.  Those
        metrics are unsuitable as plain cube measures because they cause row
        multiplication on many-to-many joins.  Instead, dbt-cube-sync generates a
        Cube.js view with multi_stage: true so each contributing cube is aggregated
        independently before the math is applied.

        Access policies are read from config.meta.cube_access_policy on the dbt
        node that the semantic model references.
        """
        from .metricflow_parser import MetricFlowParser
        from .models import CubeViewSchema
        from .cube_generator import CubeGenerator
        import re

        mf_parser = MetricFlowParser(self.manifest)
        models = mf_parser.parse()

        if not models:
            return []

        # Build {snake_name -> pascal_name} for all semantic-model cubes
        snake_to_pascal = {m.name: CubeGenerator._to_pascal_case(m.name) for m in models}

        # Build reverse: {pascal_name -> DbtModel} for access-policy lookup
        pascal_to_model = {snake_to_pascal[m.name]: m for m in models}

        # Pattern that matches ${OtherCube.measure} in a measure SQL
        cross_ref = re.compile(r'\$\{([A-Z][A-Za-z0-9]*)\.([^}]+)\}')
        # Pattern that matches ${home_measure} (no cube qualifier)
        home_ref = re.compile(r'\$\{([^.}]+)\}')

        # Group cross-model metrics: frozenset(cube_names) -> list of (DbtMetric, home_pascal)
        groups: Dict[frozenset, list] = {}

        for model in models:
            home_pascal = snake_to_pascal[model.name]
            for metric in model.metrics.values():
                if not metric.sql:
                    continue
                others = cross_ref.findall(metric.sql)
                if not others:
                    continue
                other_cubes = {cube for cube, _ in others}
                key = frozenset({home_pascal} | other_cubes)
                groups.setdefault(key, []).append((metric, home_pascal))

        if not groups:
            return []

        # Read access policies from manifest nodes for semantic model aliases
        def _policy_for_cube(pascal_name: str) -> list:
            model = pascal_to_model.get(pascal_name)
            if model and model.access_policy:
                return model.access_policy
            # Fallback: look up via manifest nodes using the model alias
            sm_nodes = self.manifest.get('semantic_models', {})
            for sm in sm_nodes.values():
                alias = sm.get('node_relation', {}).get('alias', '')
                if CubeGenerator._to_pascal_case(alias) == pascal_name or alias == pascal_name:
                    # Find the dbt node with this alias
                    for node in self.manifest.get('nodes', {}).values():
                        if node.get('alias') == alias or node.get('name') == alias:
                            return node.get('config', {}).get('meta', {}).get(
                                'cube_access_policy', [])
            return []

        views = []
        for cube_names, metrics in groups.items():
            sorted_names = sorted(cube_names)
            view_name = ''.join(sorted_names) + 'View'

            # Collect which measures from each cube are referenced
            cube_includes: Dict[str, set] = {n: set() for n in sorted_names}
            view_measures = []

            for metric, home_pascal in metrics:
                sql = metric.sql
                # Collect home-cube refs
                for ref in home_ref.findall(sql):
                    cube_includes[home_pascal].add(ref)
                # Collect other-cube refs
                for other_cube, other_measure in cross_ref.findall(sql):
                    if other_cube in cube_includes:
                        cube_includes[other_cube].add(other_measure)

                # Transform SQL for view measure context:
                #   ${measure}            -> {HomeCube.measure}
                #   ${OtherCube.measure}  -> {OtherCube.measure}
                transformed = cross_ref.sub(
                    lambda m: '{' + m.group(1) + '.' + m.group(2) + '}',
                    sql,
                )
                transformed = home_ref.sub(
                    lambda m: '{' + home_pascal + '.' + m.group(1) + '}',
                    transformed,
                )

                m_def: Dict[str, Any] = {
                    'name': metric.name,
                    'type': 'number',
                    'multi_stage': True,
                    'sql': transformed,
                }
                if metric.title:
                    m_def['title'] = metric.title
                if metric.description:
                    m_def['description'] = metric.description
                if metric.format:
                    m_def['format'] = metric.format
                view_measures.append(m_def)

            # Build cubes section — include measures referenced by cross-model SQL
            # plus all dimension/entity columns so the view exposes dimensions too.
            # Deduplicate: if the same column name appears in multiple cubes, only
            # include it in the first cube to avoid Cube.js "conflicts with existing
            # member" errors (e.g. entity columns like 'customer' shared by both sides).
            claimed_columns: set = set()
            for pascal_name in sorted_names:
                model = pascal_to_model.get(pascal_name)
                if model:
                    for col_name in model.columns:
                        if col_name not in claimed_columns:
                            cube_includes[pascal_name].add(col_name)
                            claimed_columns.add(col_name)

            view_cubes = [
                {'join_path': name, 'includes': sorted(cube_includes[name])}
                for name in sorted_names
            ]

            # Merge access policies from all participating cubes (deduplicate by role)
            seen_groups: set = set()
            merged_policy = []
            for name in sorted_names:
                for p in _policy_for_cube(name):
                    group = p.get('group') or (p.get('groups') or [''])[0]
                    if group and group not in seen_groups:
                        seen_groups.add(group)
                        merged_policy.append(p)

            views.append(CubeViewSchema(
                view_name=view_name,
                description=f'Cross-model view combining {" and ".join(sorted_names)} measures.',
                cubes=view_cubes,
                measures=view_measures,
                access_policy=merged_policy,
            ))

        return views

    def _parse_model(self, node_id: str, node_data: dict) -> DbtModel:
        """Parse a single model from the manifest"""
        model_name = node_data.get('name', '')
        model_alias = node_data.get('alias', model_name)
        model_schema = node_data.get('schema', '')
        model_database = node_data.get('database', '')
        
        # Parse columns
        columns = self._parse_columns(node_id, node_data)
        
        # Parse metrics from config.meta.metrics
        metrics = self._parse_metrics(node_data)

        # Parse pre-aggregations from config.meta.pre_aggregations
        pre_aggregations = self._parse_pre_aggregations(node_data)

        # Parse access policies from config.meta.cube_access_policy
        access_policy = self._parse_access_policy(node_data)

        return DbtModel(
            name=model_name,
            alias=model_alias,
            database=model_database,
            schema_name=model_schema,
            node_id=node_id,
            columns=columns,
            metrics=metrics,
            pre_aggregations=pre_aggregations,
            access_policy=access_policy,
            description=node_data.get('description') or None,
        )
    
    def _parse_columns(self, node_id: str, node_data: dict) -> Dict[str, DbtColumn]:
        """
        Parse columns for a model using hybrid metadata approach.

        Priority order for column types:
        1. Manifest `data_type` - When explicitly defined in dbt .yml files
        2. Catalog `type` - When catalog.json is provided
        3. SQLAlchemy Reflection - Fallback using database inspector
        """
        columns = {}
        manifest_columns = node_data.get('columns', {})

        # Get catalog columns for type information (if catalog is available)
        catalog_columns = {}
        if self.catalog and node_id in self.catalog.get('nodes', {}):
            catalog_columns = self.catalog['nodes'][node_id].get('columns', {})

        # Check if we need database lookup - only if we have columns missing types
        need_db_lookup = False
        if manifest_columns:
            for col_name, col_data in manifest_columns.items():
                # Check manifest data_type first
                manifest_data_type = col_data.get('data_type')
                if manifest_data_type:
                    continue
                # Check catalog
                if col_name in catalog_columns and catalog_columns[col_name].get('type'):
                    continue
                # Need database lookup for this column
                need_db_lookup = True
                break

        # Get database columns only if needed (lazy loading)
        db_columns = {}
        if need_db_lookup and self.db_inspector:
            schema = node_data.get('schema', '')
            table_name = node_data.get('alias', node_data.get('name', ''))
            if schema and table_name:
                db_columns = self.db_inspector.get_table_columns(schema, table_name)

        # If manifest has columns, use them with hybrid type resolution
        if manifest_columns:
            for col_name, col_data in manifest_columns.items():
                data_type = None

                # Priority 1: Manifest data_type (explicitly defined in dbt .yml)
                manifest_data_type = col_data.get('data_type')
                if manifest_data_type:
                    data_type = manifest_data_type
                # Priority 2: Catalog type
                elif col_name in catalog_columns:
                    data_type = catalog_columns[col_name].get('type', '')
                # Priority 3: Database reflection
                elif col_name in db_columns:
                    data_type = db_columns[col_name]

                config_meta = (col_data.get('config') or {}).get('meta') or {}
                direct_meta = col_data.get('meta') or {}
                meta = {**config_meta, **direct_meta}
                columns[col_name] = DbtColumn(
                    name=col_name,
                    data_type=data_type,
                    description=col_data.get('description'),
                    meta=meta
                )
        else:
            # If no manifest columns, use catalog or database columns
            source_columns = catalog_columns or db_columns
            for col_name in source_columns:
                if catalog_columns:
                    col_data = catalog_columns[col_name]
                    data_type = col_data.get('type', '')
                    description = f"Column from catalog: {col_name}"
                else:
                    data_type = db_columns[col_name]
                    description = f"Column from database: {col_name}"

                columns[col_name] = DbtColumn(
                    name=col_name,
                    data_type=data_type,
                    description=description,
                    meta={}
                )

        return columns
    
    def _parse_metrics(self, node_data: dict) -> Dict[str, DbtMetric]:
        """Parse metrics from model configuration"""
        metrics = {}
        
        # Look for metrics in config.meta.metrics
        config = node_data.get('config', {})
        meta = config.get('meta', {})
        metrics_data = meta.get('metrics', {})
        
        for metric_name, metric_config in metrics_data.items():
            if isinstance(metric_config, dict):
                raw_sql = metric_config.get('sql')
                resolved_sql = self.macro_resolver.resolve(raw_sql) if raw_sql else raw_sql
                resolved_sql = self._normalize_decimal(resolved_sql) if resolved_sql else resolved_sql

                raw_filter = metric_config.get('filter')
                cube_filters = [raw_filter] if raw_filter else None

                metrics[metric_name] = DbtMetric(
                    name=metric_name,
                    type=metric_config.get('type', 'sum'),
                    sql=resolved_sql,
                    title=metric_config.get('label') or metric_config.get('title') or metric_name.replace('_', ' ').title(),
                    description=metric_config.get('description'),
                    format=_map_dbt_format(metric_config.get('format')),
                    filters=cube_filters,
                )
        
        return metrics
    
    def _parse_pre_aggregations(self, node_data: dict) -> Dict[str, DbtPreAggregation]:
        """Parse pre-aggregations from model configuration"""
        pre_aggregations = {}
        
        # Look for pre-aggregations in config.meta.pre_aggregations
        config = node_data.get('config', {})
        meta = config.get('meta', {})
        pre_aggs_data = meta.get('pre_aggregations', {})
        
        for pre_agg_name, pre_agg_config in pre_aggs_data.items():
            if isinstance(pre_agg_config, dict):
                # Parse refresh_key if present
                refresh_key = None
                refresh_key_config = pre_agg_config.get('refresh_key')
                if refresh_key_config and isinstance(refresh_key_config, dict):
                    refresh_key = DbtRefreshKey(
                        every=refresh_key_config.get('every'),
                        sql=refresh_key_config.get('sql'),
                        incremental=refresh_key_config.get('incremental'),
                        update_window=refresh_key_config.get('update_window')
                    )
                
                pre_aggregations[pre_agg_name] = DbtPreAggregation(
                    name=pre_agg_name,
                    type=pre_agg_config.get('type', 'rollup'),
                    measures=pre_agg_config.get('measures', []),
                    dimensions=pre_agg_config.get('dimensions', []),
                    time_dimension=pre_agg_config.get('time_dimension'),
                    granularity=pre_agg_config.get('granularity'),
                    refresh_key=refresh_key
                )
        
        return pre_aggregations
    
    @staticmethod
    def _parse_access_policy(node_data: dict) -> list:
        """Read cube_access_policy from config.meta as a raw list (1:1 mapping to Cube.js).

        The structure is passed through unchanged — whatever you write in dbt YAML
        is serialized directly into the Cube.js access_policy array.

        Example dbt YAML:

          config:
            meta:
              cube_access_policy:
                - group: admin
                - group: finance
                  row_level:
                    filters:
                      - member: "Orders.status"
                        operator: equals
                        values: [completed]
                - group: viewer
                  row_level:
                    sql_where: "is_public = true"
        """
        config = node_data.get('config') or {}
        meta = config.get('meta') or {}
        raw = meta.get('cube_access_policy', [])
        return raw if isinstance(raw, list) else []

    @staticmethod
    def _normalize_decimal(sql: str) -> str:
        """Replace bare DECIMAL/NUMERIC (no precision) with DECIMAL(36, 10).

        CAST(x AS DECIMAL) without explicit precision causes the driver to infer
        precision, and division results can exceed Arrow Decimal128's limit of 38,
        raising "Decimal precision is higher than requested: expected 38, got 39".
        """
        import re
        # Match DECIMAL or NUMERIC not already followed by '('
        return re.sub(r'\b(DECIMAL|NUMERIC)\b(?!\s*\()', r'DECIMAL(36, 10)', sql, flags=re.IGNORECASE)

    # All valid Cube.js measure/metric types
    VALID_METRIC_TYPES = {
        'count', 'number', 'string', 'boolean', 'time',
        'sum', 'avg', 'min', 'max',
        'countDistinct', 'runningTotal', 'countDistinctApprox'  # For custom SQL expressions
    }

    @staticmethod
    def map_dbt_type_to_cube_type(dbt_type: str) -> str:
        """Map dbt metric types to Cube.js measure types.

        Supported types:
        - count, number, string, boolean, time
        - sum, avg, min, max
        - countDistinct, runningTotal, countDistinctApprox
        - sql (for custom SQL expressions)
        """
        type_mapping = {
            # Standard aggregations
            'sum': 'sum',
            'average': 'avg',
            'avg': 'avg',
            'count': 'count',
            'min': 'min',
            'max': 'max',
            # Distinct counts
            'count_distinct': 'countDistinct',
            'countdistinct': 'countDistinct',
            'countDistinct': 'countDistinct',
            'countdistinctapprox': 'countDistinctApprox',
            'countDistinctApprox': 'countDistinctApprox',
            # Running totals
            'runningtotal': 'runningTotal',
            'runningTotal': 'runningTotal',
            # Primitive types (for calculated/derived measures)
            'number': 'number',
            'string': 'string',
            'boolean': 'boolean',
            'time': 'time',
            # Custom SQL
            'sql': 'sql',
        }
        return type_mapping.get(dbt_type, type_mapping.get(dbt_type.lower(), 'number'))
    
    @staticmethod
    def map_data_type_to_cube_type(data_type: str) -> str:
        """Map SQL/dbt data types to Cube.js dimension types"""
        if not data_type:
            return 'string'
        
        data_type = data_type.lower()
        
        if any(t in data_type for t in ['int', 'bigint', 'decimal', 'numeric', 'float', 'double', 'real']):
            return 'number'
        elif any(t in data_type for t in ['timestamp', 'datetime', 'date']):
            return 'time'
        elif any(t in data_type for t in ['bool']):
            return 'boolean'
        else:
            return 'string'