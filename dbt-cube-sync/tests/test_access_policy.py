import base64
import json

import yaml

from dbt_cube_sync.core.cube_generator import CubeGenerator
from dbt_cube_sync.core.dbt_parser import DbtParser
from dbt_cube_sync.cube_auth import cube_jwt

POLICY = [
    {'group': 'Admin', 'row_level': {'allow_all': True}},
    {'group': 'Public', 'row_level': {'filters': [
        {'member': 'country', 'operator': 'equals', 'values': ['{ userAttributes.country }']}]}},
]


def generate(tmp_path, meta):
    manifest = {
        'nodes': {'model.p.orders': {
            'resource_type': 'model', 'name': 'orders', 'alias': 'orders', 'schema': 's',
            'config': {'meta': meta}, 'columns': {}}},
        'semantic_models': {'semantic_model.p.orders': {
            'name': 'orders', 'model': "ref('orders')",
            'node_relation': {'alias': 'orders', 'schema_name': 's', 'database': 'd'},
            'entities': [{'name': 'order', 'type': 'primary', 'expr': 'order_id'}],
            'dimensions': [{'name': 'country', 'type': 'categorical'}],
            'measures': [{'name': 'total', 'agg': 'sum', 'expr': 'amount'}]}},
        'metrics': {},
    }
    path = tmp_path / 'manifest.json'
    path.write_text(json.dumps(manifest))
    out = tmp_path / 'cubes'
    models = DbtParser(manifest_path=str(path)).parse_metricflow_models()
    CubeGenerator(str(tmp_path / 'templates'), str(out)).generate_cube_files(models)
    text = (out / 'Orders.yaml').read_text()
    return text, yaml.safe_load(text)['cubes'][0]


def test_semantic_model_keeps_its_policy_and_reports_it_in_meta(tmp_path):
    text, cube = generate(tmp_path, {'cube_access_policy': POLICY})
    assert cube['access_policy'] == POLICY
    shown = cube['meta']['access_policy']
    assert shown[0] == POLICY[0]
    assert shown[1]['row_level']['filters'][0]['values'] == ['\\{ userAttributes.country \\}']
    assert '&id' not in text  # no YAML anchors


def test_no_policy_adds_nothing(tmp_path):
    _, cube = generate(tmp_path, {})
    assert 'access_policy' not in cube and 'meta' not in cube


def test_token_carries_groups_only_when_asked(monkeypatch):
    def claims():
        part = cube_jwt('s').split('.')[1]
        return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    monkeypatch.delenv('CUBE_API_GROUPS', raising=False)
    assert 'groups' not in claims()
    monkeypatch.setenv('CUBE_API_GROUPS', 'Admin, Other')
    assert claims()['groups'] == ['Admin', 'Other']
