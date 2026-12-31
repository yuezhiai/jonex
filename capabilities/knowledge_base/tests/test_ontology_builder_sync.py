# -*- coding:utf-8 -*-
"""OntologyBuilderSyncService：v3 导出回退 legacy 时不能静默丢公理。"""
from __future__ import annotations

import pytest

from capabilities.knowledge_base.services.ontology_builder_sync import (
    OntologyBuilderSyncService,
)

V3_YAML = "format: jonex-ontology-exchange\nversion: 3\nprofile: release\n"
LEGACY_YAML = "version: 1\ndomain: abstract\nentity_types: []\n"


class FakeCompiler:
    def __init__(self, v3=None, legacy=None):
        self.v3 = v3
        self.legacy = legacy
        self.calls: list[tuple[str | None, int]] = []

    async def export_compiled_schema_yaml(
        self, knowledge_base_id, tenant_id, *, profile=None, format_version=1,
    ):
        self.calls.append((profile, format_version))
        value = self.v3 if profile == "release" else self.legacy
        if isinstance(value, Exception):
            raise value
        return value


class FakeTransport:
    def __init__(self):
        self.calls: list[tuple[str, dict, dict]] = []

    async def post_json(self, url, payload, headers):
        self.calls.append((url, payload, headers))
        return {"ok": True}


def _service(compiler: FakeCompiler, transport: FakeTransport) -> OntologyBuilderSyncService:
    return OntologyBuilderSyncService(
        compiler=compiler,
        knowledge_infos=None,
        transport=transport,
        base_url="http://ob.local",
        secret="test-secret",
    )


@pytest.mark.asyncio
async def test_v3_success_syncs_without_fallback_and_no_warnings():
    compiler = FakeCompiler(v3={"yaml_text": V3_YAML, "warnings": []}, legacy={"yaml_text": LEGACY_YAML})
    transport = FakeTransport()

    outcome = await _service(compiler, transport).sync_compiled_schema("tenant_a", "kb1")

    assert outcome["status"] == "synced"
    assert outcome.get("warnings") == []
    assert outcome.get("fallback_reason") is None
    assert outcome.get("identity_migration_required") is not True
    assert compiler.calls == [("release", 3)]
    assert transport.calls[0][1]["schemaYaml"] == V3_YAML


@pytest.mark.asyncio
async def test_identity_migration_required_falls_back_but_surfaces_warning():
    compiler = FakeCompiler(
        v3={
            "yaml_text": None,
            "identity_migration_required": True,
            "missing_identity": ["entity:Order", "attribute:Order.amount"],
            "warnings": ["存在缺少稳定身份的条目，请先执行 migrate_compiled_schema_identity"],
        },
        legacy={"yaml_text": LEGACY_YAML, "warnings": []},
    )
    transport = FakeTransport()

    outcome = await _service(compiler, transport).sync_compiled_schema("tenant_a", "kb1")

    assert outcome["status"] == "synced"
    assert outcome.get("identity_migration_required") is True
    assert outcome.get("fallback_reason") == "identity_migration_required"
    warnings = outcome.get("warnings") or []
    joined = "\n".join(warnings)
    assert "identity_migration_required" in joined
    assert "2" in joined
    assert "axioms" in joined
    assert transport.calls[0][1]["schemaYaml"] == LEGACY_YAML
    assert compiler.calls == [("release", 3), (None, 1)]


@pytest.mark.asyncio
async def test_v3_export_exception_falls_back_but_surfaces_warning():
    compiler = FakeCompiler(v3=RuntimeError("boom"), legacy={"yaml_text": LEGACY_YAML, "warnings": []})
    transport = FakeTransport()

    outcome = await _service(compiler, transport).sync_compiled_schema("tenant_a", "kb1")

    assert outcome["status"] == "synced"
    assert outcome.get("fallback_reason") == "v3_export_error"
    warnings = outcome.get("warnings") or []
    joined = "\n".join(warnings)
    assert "boom" in joined
    assert "axioms" in joined
    assert transport.calls[0][1]["schemaYaml"] == LEGACY_YAML
    assert compiler.calls == [("release", 3), (None, 1)]
