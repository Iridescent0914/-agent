"""Printed-code field normalization never invents a missing page or ignores a conflict."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import page_extraction


EXPECTED = {
    'artifact_code': '532F348573894692', 'instance_code': 'RAT-5UM6-3W7G',
    'artifact_revision_no': 1, 'version_no': 1, 'layout_version': 'answer-card-v3',
    'page_no': 2, 'total_pages': 2,
}


@pytest.mark.parametrize('swapped', [False, True])
@pytest.mark.parametrize('missing_version', [False, True])
def test_printed_codes_bind_the_frozen_page_without_changing_raw_observation(monkeypatch, swapped, missing_version):
    monkeypatch.setattr(page_extraction, 'matched_identity', lambda *_: None)
    observed = deepcopy(EXPECTED)
    if swapped:
        observed['artifact_code'], observed['instance_code'] = observed['instance_code'], observed['artifact_code']
    if missing_version:
        observed['version_no'] = None
    parsed = {'observed_identity': observed}
    before = deepcopy(parsed)
    task = SimpleNamespace(snapshot={'expected_identity': EXPECTED})
    checked = page_extraction.checked_identity(None, task, parsed, automatic=True)
    assert checked['status'] == 'verified'
    if swapped or missing_version:
        assert checked['source'] == 'printed_identity'
        assert checked['version_from_frozen_artifact'] is missing_version
    assert parsed == before
    if swapped:
        assert page_extraction.checked_identity(None, task, parsed)['status'] == 'mismatch'


@pytest.mark.parametrize('field,value', [
    ('artifact_code', 'OTHER'), ('instance_code', 'OTHER'), ('version_no', 99),
    ('artifact_revision_no', 99), ('layout_version', 'other-layout'), ('page_no', 1), ('total_pages', 3),
    ('artifact_code', None), ('instance_code', None), ('artifact_revision_no', None),
    ('layout_version', None), ('page_no', None), ('total_pages', None),
])
def test_swapped_codes_do_not_authorize_conflicting_or_missing_page_markers(field, value):
    observed = deepcopy(EXPECTED)
    observed['artifact_code'], observed['instance_code'] = observed['instance_code'], observed['artifact_code']
    observed[field] = value
    assert page_extraction._printed_identity_check({'observed_identity': observed}, EXPECTED) is None


@pytest.mark.parametrize('missing', [('instance_code',), ('instance_code', 'version_no')])
def test_unique_frozen_artifact_binds_missing_redundant_identifiers(monkeypatch, missing):
    monkeypatch.setattr(page_extraction, 'matched_identity', lambda *_: None)
    observed = deepcopy(EXPECTED)
    for field in missing:
        observed[field] = None
    parsed = {'observed_identity': observed}
    before = deepcopy(parsed)
    task = SimpleNamespace(snapshot={'expected_identity': EXPECTED})
    assert page_extraction.checked_identity(None, task, parsed)['status'] == 'unconfirmed'
    checked = page_extraction.checked_identity(None, task, parsed, automatic=True)
    assert checked['status'] == 'verified' and checked['source'] == 'printed_identity'
    assert set(checked['inferred_fields']) == set(missing)
    assert checked['instance_from_frozen_artifact'] is True
    assert checked['version_from_frozen_artifact'] is ('version_no' in missing)
    assert parsed == before


@pytest.mark.parametrize('field,value', [
    ('artifact_code', None), ('artifact_code', 'OTHER'),
    ('artifact_revision_no', None), ('artifact_revision_no', 99),
    ('layout_version', None), ('layout_version', 'other-layout'),
    ('page_no', None), ('page_no', 1), ('total_pages', None), ('total_pages', 3),
    ('instance_code', 'OTHER'), ('version_no', 99),
])
def test_artifact_binding_never_infers_a_missing_anchor_or_ignores_an_explicit_conflict(field, value):
    observed = {**EXPECTED, 'instance_code': None, 'version_no': None, field: value}
    assert page_extraction._printed_identity_check({'observed_identity': observed}, EXPECTED) is None
