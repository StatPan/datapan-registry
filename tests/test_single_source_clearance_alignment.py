#!/usr/bin/env python3
"""Regression tests aligning all 3 registry generators
to the single canonical policy/source-legal-clearance.v1.json helper.

Covers all 5 regression cases across:
- scripts/source_legal_clearance.py
- scripts/generate-dataset-resolvers.py
- scripts/build-unified-api-specs.py
- scripts/build-public-catalog-index.py
"""

from __future__ import annotations

import copy
import importlib.util
import contextlib
import io
import json
import pathlib
import sys
import tarfile
import tempfile
import unittest

from tests.rights_fixture import (
    bind_registry, bound_inputs, catalog_url, complete_manifest, registry_rows, snapshot, write_rights,
)
from datetime import UTC, datetime, timedelta
from typing import Any

import jsonschema


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import source_legal_clearance as CLEARANCE  # noqa: E402


def _load_script(name: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / name)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RESOLVERS = _load_script("generate-dataset-resolvers.py", "resolvers_clearance_test")
UNIFIED_SPECS = _load_script("build-unified-api-specs.py", "unified_specs_clearance_test")
PUBLIC_INDEX = _load_script("build-public-catalog-index.py", "public_index_clearance_test")

POLICY_PATH = ROOT / "policy/source-legal-clearance.v1.json"
MANIFEST_PATH = ROOT / "reports/data-go-kr/operation-manifest.json"
SPEC_SCHEMA = json.loads((ROOT / "schemas/datapan.api-spec.v1.schema.json").read_text(encoding="utf-8"))
INDEX_SCHEMA = json.loads((ROOT / "schemas/datapan.api-spec-index.v1.schema.json").read_text(encoding="utf-8"))
RESOLVER_SCHEMA = json.loads((ROOT / "schemas/datapan.dataset-resolver.v1.schema.json").read_text(encoding="utf-8"))

FIXED_NOW = datetime(2026, 12, 28, 4, 0, 0, tzinfo=UTC)


def _base_policy() -> dict[str, Any]:
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def _make_rights(
    *,
    spec_id: str = "15157820",
    license_code: str | None = "kogl_1",
    commercial_ok: Any = True,
    derivative_ok: Any = True,
    third_party_rights: Any = False,
    fetch_status: str = "ok",
    is_free: Any = True,
    provider: str | None = None,
    expires_at: Any = None,
    include_expires_at: bool = False,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "spec_id": spec_id,
        "fetch_status": fetch_status,
        "license_code": license_code,
        "commercial_ok": commercial_ok,
        "derivative_ok": derivative_ok,
        "third_party_rights": third_party_rights,
        "is_free": is_free,
        "observed_at": "2026-12-23T02:20:00Z",
    }
    if provider is not None:
        row["provider"] = provider
    if include_expires_at:
        row["expires_at"] = expires_at
    return row


def _sample_manifest_for_ids(dataset_ids: list[str], provider: str = "data.go.kr") -> dict[str, Any]:
    return complete_manifest({
        "schema_version": "datapan.data-go-kr-operation-manifest.v1",
        "source_snapshot": {
            "path": "data/data-go-kr.registry.json",
            "bytes": 123,
            "sha256": "a" * 64,
        },
        "operations": [
            {
                "operation_id": f"{idx:064x}",
                "protocol": "REST",
                "provenance": {
                    "provider": provider,
                    "dataset_id": ds_id,
                    "source_system": "data.go.kr",
                    "upstream_operation_key": f"key-{idx}",
                    "operation_name": f"op_{ds_id}",
                },
                "transport": {
                    "endpoint": f"https://apis.data.go.kr/test/{ds_id}",
                    "method": "GET",
                },
                "requirements": {
                    "auth_parameter_names": ["serviceKey"],
                    "approval_parameter_names": [],
                },
            }
            for idx, ds_id in enumerate(dataset_ids, start=1)
        ],
    })


def _sample_registry_for_ids(dataset_ids: list[str], provider: str = "data.go.kr") -> list[dict[str, Any]]:
    return [
        {
            "id": ds_id,
            "title": f"Dataset {ds_id}",
            "description": f"Description for {ds_id}",
            "organization": "중소벤처기업부",
            "source_category": "산업고용",
            "provider": provider,
            "source": {
                "system": "data.go.kr",
                "url": f"https://www.data.go.kr/data/{ds_id}/openapi.do",
                "raw": {
                    "api_type": "REST",
                    "request_cnt": 1000 - idx,
                    "updated_at": "2026-12-23",
                },
            },
            "operations": [{
                "name": f"op_{ds_id}", "endpoint": f"https://apis.data.go.kr/test/{ds_id}",
                "source": {"system": "data.go.kr", "url": catalog_url(ds_id),
                           "raw": {"operation_seq": f"key-{idx + 1}"}},
                "request_params": [{"name": "serviceKey"}],
            }],
        }
        for idx, ds_id in enumerate(dataset_ids)
    ]


class SingleSourceClearanceAlignmentTests(unittest.TestCase):
    def test_unbound_registry_cannot_remove_byo_restriction(self):
        rows = _sample_registry_for_ids(["15157820"])
        rows[0]["expires_at"] = FIXED_NOW.isoformat()
        doc = snapshot([_make_rights()], FIXED_NOW.isoformat())
        manifest, registry, rights = bound_inputs(self, rows, doc)

        def build(source):
            return PUBLIC_INDEX.build_public_catalog_index(
                source, rights, operation_manifest_path=manifest, now=FIXED_NOW)

        self.assertEqual(build(registry)["datasets"][0]["distribution_policy"], "byo_local_only")
        del rows[0]["expires_at"]
        with self.assertRaisesRegex(ValueError, "registry bytes"):
            result = build(rows)
            self.fail(result["datasets"][0]["distribution_policy"])

    def test_join_requires_original_inputs_before_filtering(self):
        from rights_snapshot import load_join

        class DerivedBytes(bytes):
            pass

        class DerivedPath(type(pathlib.Path())):
            pass

        key = "15157820"
        rows = _sample_registry_for_ids([key])
        doc = snapshot([_make_rights()], FIXED_NOW.isoformat())
        m, r, sr = bound_inputs(self, rows, doc)
        raw = r.read_bytes()
        for build in (
            lambda a, b, c: load_join(a, b, c, FIXED_NOW),
            lambda a, b, c: PUBLIC_INDEX.build_public_catalog_index(
                b, c, operation_manifest_path=a, now=FIXED_NOW),
            lambda a, b, c: RESOLVERS.build_resolver_payloads(
                a, registry=b, rights_snapshot=c, dataset_filter={"other"}, now=FIXED_NOW),
            lambda a, b, c: UNIFIED_SPECS.compile_data_go_kr(
                a, b, FIXED_NOW.isoformat(), source_rights_path=c, now=FIXED_NOW),
        ):
            build(m, raw, sr)
            for invalid in (rows, {"specs": rows}, bytearray(raw), memoryview(raw), DerivedBytes(raw),
                            DerivedPath(r), raw.replace(b"15157820", b"15157821")):
                with self.assertRaisesRegex(ValueError, "registry bytes"):
                    build(m, invalid, sr)
            for invalid in (doc, doc["entries"], sr.read_bytes(), DerivedPath(sr)):
                with self.assertRaisesRegex(ValueError, "source-rights path"):
                    build(m, r, invalid)
            with self.assertRaisesRegex(ValueError, "manifest path"):
                build(json.loads(m.read_bytes()), r, sr)
        for detached in ({}, {key: doc["entries"][0]}):
            with self.assertRaisesRegex(ValueError, "detached rights map"):
                RESOLVERS.build_resolver_payloads(m, registry=r, rights_by_dataset=detached)

    def test_direct_resolver_checks_observation_before_filtering(self):
        key = "15157820"
        manifest = _sample_manifest_for_ids([key])
        doc = snapshot([_make_rights()], FIXED_NOW.isoformat())
        m, registry, rights = bound_inputs(self, _sample_registry_for_ids([key]), doc, manifest)

        def build(row, selected=None):
            return RESOLVERS.build_resolver_payloads(
                m, registry=registry, rights_snapshot=write_rights(rights, json.dumps(doc | {"entries": [row]})),
                dataset_filter=selected, now=FIXED_NOW
            )[1]

        fresh = snapshot([_make_rights()], (FIXED_NOW - timedelta(days=14)).isoformat())["entries"][0]
        self.assertEqual(build(fresh)["datasets"][key]["distribution_policy"], "hosted_pack_ok")
        for row in (
            *({k: v for k, v in fresh.items() if k != field} for field in (
                "observed_at", "fetch_status", "provider", "source_url", "license_raw", "license_url",
            )),
            {k: v for k, v in fresh.items() if k not in ("provider", "source_url")},
            fresh | {"dataset_id": "other"},
            fresh | {"source_id": "other"},
            fresh | {"is_free": 1},
            fresh | {"fetch_status": " ok "},
            fresh | {"observed_at": (FIXED_NOW - timedelta(days=15)).isoformat()},
            fresh | {"observed_at": (FIXED_NOW + timedelta(seconds=1)).isoformat()},
            fresh | {"expires_at": FIXED_NOW.isoformat()},
            fresh | {"spec_id": "other"},
        ):
            for selected in (None, {"other"}):
                with self.subTest(row=row, selected=selected), self.assertRaises(ValueError):
                    build(row, selected)

        for change in ({"fetch_status": "error"}, {"is_free": False}, {"is_free": None}):
            with self.subTest(change=change):
                self.assertNotEqual(build(fresh | change)["datasets"][key]["distribution_policy"], "hosted_pack_ok")

        self.assertNotEqual(build({k: v for k, v in fresh.items() if k != "is_free"})["datasets"][key]["distribution_policy"], "hosted_pack_ok")
        manifest["source_snapshot"]["sha256"] = "0" * 64
        m.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "source_snapshot"):
            build(fresh)

    def test_embedded_portals_are_bound_before_validation_or_replacement(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = pathlib.Path(tmp)
            ids = ["15157820", "15157821"]
            manifest, reg, rights = (root / name for name in ("manifest", "registry", "rights"))
            manifest.write_text(json.dumps(_sample_manifest_for_ids(ids)))
            reg.write_text(json.dumps(_sample_registry_for_ids(ids)))
            bind_registry(manifest, reg)
            good = snapshot([_make_rights(spec_id=k) for k in ids])
            write_rights(rights, json.dumps(good))
            payload = UNIFIED_SPECS.compile_data_go_kr(manifest, reg, good["generated_at"], source_rights_path=rights)
            first, second = payload["datasets"]
            first["portal_url"] = catalog_url(ids[0])
            self.assertTrue(all(d["distribution_policy"] == "hosted_pack_ok" for d in (first, second)))
            spec = root / "input.spec.json"
            out = root / "out"
            common = ["--specs-dir", str(root), "--operation-manifest", str(root / "absent")]
            modes = [["--validate"], ["--archive-dir", str(out)]]
            spec.write_text(json.dumps(payload))
            for mode in modes:
                self.assertEqual(UNIFIED_SPECS.main(common + mode), 0)

            def files():
                return {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

            prior = files()
            self.assertTrue(prior)
            url = first["portal_url"]
            duplicate = second | {"portal_url": url}
            cases = [[first | {"dataset_id": ids[1]}], [first, duplicate], [duplicate, first],
                     [{k: v for k, v in first.items() if k != "portal_url"}]]
            for bad in (None, "", " ", url + " ", url + "?x", url + "#x", url + "/extra",
                        url.replace("www.data.go.kr", "example.org"), second["portal_url"]):
                cases.append([first | {"portal_url": bad}])
            request = {"name": "p", "type": "integer", "required": True, "description": None,
                       "default": None, "enum": None}
            response = {"name": "p", "type": "integer", "nullable": True, "description": None}
            for change in ({"operation_id": "invalid"}, {"endpoint": "https:///missing-host"},
                           {"endpoint": "https://example.org/a/../b"}, {"auth_params": ["p", "p"]},
                           {"fixed_params": {"p": "1"}, "request_params": [request]},
                           {"request_params": [request, request | {"type": "string"}]},
                           {"response_fields": [response, response | {"nullable": False}]}):
                cases.append([first | {"operations": [first["operations"][0] | change]}])
            for bad_id in ("../123", "１２３", "0123", "123?x"):
                cases.append([first | {"dataset_id": bad_id, "portal_url": catalog_url(bad_id)}])
            for n, datasets in enumerate(cases + [payload["datasets"]]):
                spec.write_text(json.dumps(payload | {"datasets": datasets}))
                if n == len(cases):
                    (root / "duplicate.spec.json").write_bytes(spec.read_bytes())
                for mode in modes:
                    with self.subTest(case=n, mode=mode[0]):
                        with self.assertRaises(ValueError):
                            UNIFIED_SPECS.main(common + mode)
                        self.assertEqual(files(), prior)

    def test_manifest_and_embedded_identities_before_write(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = pathlib.Path(tmp)
            manifest, reg, rights = (root / name for name in ("manifest", "registry", "rights"))
            ids = ["15157820"]
            original = _sample_manifest_for_ids(ids)
            manifest.write_text(json.dumps(original))
            reg.write_text(json.dumps(_sample_registry_for_ids(ids)))
            bind_registry(manifest, reg)
            good = snapshot([_make_rights()])
            write_rights(rights, json.dumps(good))
            embedded = UNIFIED_SPECS.compile_data_go_kr(
                manifest, reg, good["generated_at"], source_rights_path=rights
            )
            folder = root / "specs"
            folder.mkdir()
            spec = folder / "sample.spec.json"
            out = root / "out"
            out.mkdir()
            common = ["--registry", str(reg), "--source-rights", str(rights), "--operation-manifest", str(manifest)]
            archive = ["--specs-dir", str(folder), "--archive-dir", str(out / "archives")]
            commands = [(RESOLVERS, ["--output-dir", str(out / "res")]), (UNIFIED_SPECS, archive)]
            for module, args in commands:
                self.assertEqual(module.main(common + args), 0)

            def files():
                return {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

            prior = files()
            for field, value in (("source_id", " "), ("provider", "ecos"), ("display_name", " "),
                                 ("title", " "), ("endpoint", " "), ("protocol", "SOAP"), ("method", "POST")):
                payload = copy.deepcopy(embedded)
                ds = payload["datasets"][0]
                target = payload if field in payload else ds if field in ds else ds["operations"][0]
                target[field] = value
                spec.write_text(json.dumps(payload))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    UNIFIED_SPECS.main(archive + ["--operation-manifest", str(root / "absent")])
                self.assertEqual(files(), prior)
                spec.unlink()
            for field in ("dataset_id", "operation_id"):
                for value in (None, " ", " padded ", "duplicate"):
                    broken = copy.deepcopy(original)
                    op = broken["operations"][0]
                    payload = copy.deepcopy(embedded)
                    ds = payload["datasets"][0]
                    if value == "duplicate":
                        other = copy.deepcopy(op)
                        other["transport"]["endpoint"] += "/other"
                        if field == "operation_id":
                            broken["operations"].append(other)
                            ds["operations"].append(copy.deepcopy(ds["operations"][0]))
                        else:
                            # Distinct operations may legitimately share one manifest dataset.
                            other["operation_id"] = "f" * 64
                            other["provenance"]["upstream_operation_key"] = "other"
                            broken["operations"].append(other)
                            denied = copy.deepcopy(ds)
                            denied["rights"]["commercial_ok"] = False
                            denied["distribution_policy"] = "byo_local_only"
                            denied["operations"][0]["operation_id"] = other["operation_id"]
                            payload["datasets"].append(denied)
                    else:
                        targets = (op["provenance"], ds) if field == "dataset_id" else (op, ds["operations"][0])
                        for target in targets:
                            if value is None:
                                del target[field]
                            else:
                                target[field] = value
                    if field == "dataset_id" and value == "duplicate":
                        broken = complete_manifest(broken)
                    manifest.write_text(json.dumps(broken))
                    bind_registry(manifest, reg)
                    for module, args in commands:
                        with self.subTest(field=field, value=value, module=module.__name__):
                            if field == "dataset_id" and value == "duplicate":
                                if module is RESOLVERS:
                                    _, index = RESOLVERS.build_resolver_payloads(broken)
                                    self.assertEqual(index["operation_count"], 2)
                                else:
                                    with self.assertRaisesRegex(ValueError, "missing registry operation for manifest key"):
                                        UNIFIED_SPECS.compile_data_go_kr(manifest, reg, good["generated_at"])
                                continue
                            with self.assertRaises(ValueError):
                                module.main(common + args)
                            self.assertEqual(files(), prior)
                    spec.write_text(json.dumps(payload))
                    with self.subTest(field=field, value=value, embedded=True):
                        with self.assertRaises(ValueError):
                            UNIFIED_SPECS.main(archive + ["--operation-manifest", str(root / "absent")])
                        with self.assertRaises(ValueError):
                            UNIFIED_SPECS.main(["--specs-dir", str(folder), "--validate"])
                        self.assertEqual(files(), prior)
                    spec.unlink()

    def test_unobserved_byo_round_trip(self):
        import tarfile

        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = pathlib.Path(tmp)
            reg, manifest = root / "registry", root / "manifest"
            reg.write_text(json.dumps(_sample_registry_for_ids(["15157820"])))
            manifest.write_text(json.dumps(_sample_manifest_for_ids(["15157820"])))
            bind_registry(manifest, reg)
            payload = UNIFIED_SPECS.compile_data_go_kr(manifest, reg, FIXED_NOW.isoformat())
            ds = payload["datasets"][0]
            self.assertEqual(ds["distribution_policy"], "byo_local_only")
            spec = root / "data_go_kr.spec.json"
            spec.write_text(json.dumps(payload))
            args = ["--specs-dir", tmp, "--operation-manifest", str(root / "absent"), "--validate"]
            out = root / "archives"
            self.assertEqual(UNIFIED_SPECS.main(args + ["--archive-dir", str(out)]), 0)
            with tarfile.open(out / "data_go_kr.spec.tar.gz") as archive:
                self.assertEqual(json.load(archive.extractfile(spec.name)), payload)
            self.assertEqual(UNIFIED_SPECS.main(args + ["--check-archives", str(out)]), 0)
            hosted = ds | {"distribution_policy": "hosted_pack_ok"}
            spec.write_text(json.dumps(payload | {"datasets": [hosted]}))
            with self.assertRaises(jsonschema.ValidationError) as error:
                UNIFIED_SPECS.main(args)
            self.assertIn("rights", error.exception.path)

            partial = ds | {"rights": ds["rights"] | {"commercial_ok": True}}
            spec.write_text(json.dumps(payload | {"datasets": [partial]}))
            with self.assertRaisesRegex(ValueError, "observed_at"):
                UNIFIED_SPECS.main(args)

    def test_resolver_checks_dataset_expiry_at_join(self):
        key = "15157820"
        doc = snapshot([_make_rights()], FIXED_NOW.isoformat())
        for expiry, expected in (("2026-12-28T13:00:01+09:00", "hosted_pack_ok"),
                                 (FIXED_NOW.isoformat(), "byo_local_only"),
                                 (None, "byo_local_only"), ("invalid", "byo_local_only")):
            manifest = _sample_manifest_for_ids([key])
            rows = _sample_registry_for_ids([key])
            rows[0]["expires_at"] = expiry
            m, r, sr = bound_inputs(self, rows, doc, manifest)
            for source in (r, r.read_bytes()):
                with self.subTest(expiry=expiry, source=type(source)):
                    _, index = RESOLVERS.build_resolver_payloads(m, registry=source, now=FIXED_NOW, rights_snapshot=sr)
                    self.assertEqual(index["datasets"][key]["distribution_policy"], expected)

    def test_resolver_archive_rechecks_earliest_expiry(self):
        key = "15157820"
        past = datetime.now(UTC) - timedelta(hours=2)
        early = (past + timedelta(hours=1)).isoformat()
        late = (past + timedelta(days=1)).isoformat()
        for owner in ("dataset", "snapshot", "observation"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as tmp:
                rows = _sample_registry_for_ids([key])
                rows[0]["expires_at"] = early if owner == "dataset" else late
                doc = snapshot([_make_rights()], past.isoformat())
                doc["expires_at"] = early if owner == "snapshot" else late
                doc["entries"][0]["expires_at"] = early if owner == "observation" else late
                m, r, sr = bound_inputs(self, rows, doc, _sample_manifest_for_ids([key]))
                payloads, index = RESOLVERS.build_resolver_payloads(m, registry=r, now=past, rights_snapshot=sr)
                payload = json.loads(payloads[f"datasets/{key}.json"])
                self.assertEqual(payload["distribution_policy"], "hosted_pack_ok")
                self.assertEqual(payload["rights"]["expires_at"], early)
                root = pathlib.Path(tmp)
                out, archive = root / "out", root / "archive.tar.gz"
                RESOLVERS.write_or_check(out, payloads, index, check_only=False)
                with self.assertRaisesRegex(ValueError, "expired source rights"):
                    RESOLVERS.package_resolver_archive(out, archive)
                with tarfile.open(archive, "w:gz") as tf:
                    for path in ["index.json", *payloads]:
                        tf.add(out / path, arcname=path)
                with self.assertRaisesRegex(ValueError, "expired source rights"):
                    RESOLVERS.check_resolver_archive(archive)

    def test_repackaging_retains_earliest_dataset_or_rights_expiry(self):
        key = "15157820"
        stamp = FIXED_NOW.isoformat()
        early = "2026-12-28T13:00:01+09:00"
        late = "2026-12-28T04:00:02Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest, reg, rights = (root / name for name in ("manifest", "registry", "rights"))
            spec = root / "data_go_kr.spec.json"
            out = root / "archives"
            module = UNIFIED_SPECS

            def repack(now):
                module.build_archives(
                    root, out, spec_validator=module._make_validator(module.DEFAULT_SPEC_SCHEMA),
                    index_validator=module._make_validator(module.DEFAULT_INDEX_SCHEMA), generated_at=stamp,
                    operation_manifest=root / "absent", registry_path=reg, now=now,
                )

            for dataset_expiry, row_expiry in ((early, None), (early, late), (late, early)):
                rows = _sample_registry_for_ids([key])
                rows[0]["expires_at"] = dataset_expiry
                manifest.write_text(json.dumps(_sample_manifest_for_ids([key])))
                reg.write_text(json.dumps(rows))
                bind_registry(manifest, reg)
                doc = snapshot([_make_rights()], stamp)
                if row_expiry is not None:
                    doc["entries"][0]["expires_at"] = row_expiry
                write_rights(rights, json.dumps(doc))
                payload = module.compile_data_go_kr(manifest, reg, stamp, source_rights_path=rights, now=FIXED_NOW)
                spec.write_text(json.dumps(payload))
                repack(FIXED_NOW)
                with tarfile.open(out / "data_go_kr.spec.tar.gz") as tar:
                    archived = json.load(tar.extractfile(spec.name))
                dataset = archived["datasets"][0]
                self.assertEqual(dataset["distribution_policy"], "hosted_pack_ok")
                self.assertEqual(dataset["rights"]["expires_at"], early)
                spec.write_text(json.dumps(archived))
                before = {p: p.read_bytes() for p in out.iterdir()}
                with self.assertRaisesRegex(ValueError, "expired source rights"):
                    repack(FIXED_NOW + timedelta(seconds=1))
                self.assertEqual({p: p.read_bytes() for p in out.iterdir()}, before)

    def test_repackaging_checks_original_snapshot_clock(self):
        module = UNIFIED_SPECS
        key = "15157820"
        stamp = FIXED_NOW.isoformat()
        boundary = FIXED_NOW - timedelta(days=14)
        tick = timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest, reg, rights = (root / name for name in ("manifest", "registry", "rights"))
            manifest.write_text(json.dumps(_sample_manifest_for_ids([key])))
            reg.write_text(json.dumps(_sample_registry_for_ids([key])))
            bind_registry(manifest, reg)
            spec = root / "data_go_kr.spec.json"
            out = root / "archives"
            doc = snapshot([_make_rights()], stamp)

            def compile_at(now):
                write_rights(rights, json.dumps(doc))
                return module.compile_data_go_kr(manifest, reg, now.isoformat(), source_rights_path=rights, now=now)

            def repack(now):
                return module.build_archives(
                    root, out, spec_validator=module._make_validator(module.DEFAULT_SPEC_SCHEMA),
                    index_validator=module._make_validator(module.DEFAULT_INDEX_SCHEMA), generated_at=now.isoformat(),
                    operation_manifest=root / "absent", registry_path=reg, now=now,
                )

            doc["generated_at"] = boundary.isoformat()
            spec.write_text(json.dumps(compile_at(FIXED_NOW)))
            self.assertEqual(repack(FIXED_NOW)["sources"][0]["hosted_pack_ok_count"], 1)
            with tarfile.open(out / "data_go_kr.spec.tar.gz") as tar:
                archived = json.load(tar.extractfile(spec.name))
            before = {p: p.read_bytes() for p in out.iterdir()}
            for operation in (compile_at, repack):
                with self.subTest(operation=operation.__name__), self.assertRaisesRegex(ValueError, "generated_at"):
                    operation(FIXED_NOW + tick)
            self.assertEqual({p: p.read_bytes() for p in out.iterdir()}, before)
            self.assertEqual(archived["rights_snapshot"]["generated_at"], boundary.isoformat())
            for metadata in (None, {}, {"generated_at": "invalid"}, {"generated_at": (FIXED_NOW + tick).isoformat()},
                             {"generated_at": stamp, "expires_at": stamp}):
                candidate = archived.copy()
                if metadata is None:
                    del candidate["rights_snapshot"]
                else:
                    candidate["rights_snapshot"] = metadata
                spec.write_text(json.dumps(candidate))
                with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                    repack(FIXED_NOW)
                self.assertEqual({p: p.read_bytes() for p in out.iterdir()}, before)

    def test_repackaging_cannot_relax_rights(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest, reg, rights = (root / name for name in ("manifest", "registry", "rights"))
            manifest.write_text(json.dumps(_sample_manifest_for_ids(["15157820"])))
            reg.write_text(json.dumps(_sample_registry_for_ids(["15157820"])))
            bind_registry(manifest, reg)
            spec = root / "data_go_kr.spec.json"
            archive = root / "archives" / "data_go_kr.spec.tar.gz"
            for restriction in ({"is_free": False}, {"is_free": None}, {"fetch_status": "error"},
                                {"commercial_ok": False}, {"derivative_ok": False},
                                {"third_party_rights": True}, {"license_code": "kogl_3"}, {}, {"is_free": True}):
                with self.subTest(restriction=restriction):
                    doc = snapshot([_make_rights(**restriction)])
                    doc["expires_at"] = "2998-01-01T00:00:00Z"
                    doc["entries"][0]["expires_at"] = "2999-01-01T00:00:00Z"
                    write_rights(rights, json.dumps(doc))
                    payload = UNIFIED_SPECS.compile_data_go_kr(manifest, reg, doc["generated_at"], source_rights_path=rights)
                    dataset = payload["datasets"][0]
                    if not restriction:
                        dataset["distribution_policy"] = "byo_local_only"  # Explicit ceiling despite free pricing.
                    expected = "hosted_pack_ok" if restriction == {"is_free": True} else "byo_local_only"
                    self.assertEqual(dataset["distribution_policy"], expected)
                    for _ in range(2):
                        spec.write_text(json.dumps(payload))
                        with contextlib.redirect_stdout(io.StringIO()):
                            UNIFIED_SPECS.main(["--specs-dir", str(root), "--archive-dir", str(archive.parent),
                                                "--operation-manifest", str(root / "absent")])
                        with tarfile.open(archive) as tar:
                            payload = json.load(tar.extractfile(spec.name))
                        dataset = payload["datasets"][0]
                        self.assertEqual(dataset["distribution_policy"], expected)
                        self.assertEqual(dataset["rights"]["expires_at"], doc["expires_at"])
                        for field, value in restriction.items():
                            self.assertEqual(dataset["rights"][field], value)

    def test_endpoint_and_parameter_namespaces(self):
        ids = ["15157820"]
        rows = _sample_registry_for_ids(ids)
        op = rows[0]["operations"][0]
        op.update(request_params=[{"name": "item"}, {"name": "apiKey", "auth": True}],
                  response_params=[{"name": "item"}, {"name": "Item"}])
        with tempfile.TemporaryDirectory() as tmp:
            m, r = (pathlib.Path(tmp) / name for name in ("manifest", "registry"))
            for endpoint in ("https://example.org/", "http://example.org:8080/items?q=1"):
                op["endpoint"] = endpoint
                m.write_text(json.dumps(complete_manifest(_sample_manifest_for_ids(ids), rows)))
                r.write_text(json.dumps(rows))
                bind_registry(m, r)
                payload = UNIFIED_SPECS.compile_data_go_kr(m, r, FIXED_NOW.isoformat())
                UNIFIED_SPECS.validate_spec_ids(payload)
                result = payload["datasets"][0]["operations"][0]
                self.assertEqual(result["auth_params"], ["apiKey"])
                self.assertEqual([p["name"] for p in result["request_params"]], ["item"])
                self.assertEqual([p["name"] for p in result["response_fields"]], ["item", "Item"])

    def test_duplicate_parameters_and_invalid_transport_are_isolated(self):
        ids = ["15157820", "15157821"]
        rows = _sample_registry_for_ids(ids)
        rows[0]["operations"][0]["endpoint"] = "https:///missing-host"
        rights = snapshot([_make_rights(spec_id=k) for k in ids], FIXED_NOW.isoformat())
        item = {"name": "item", "type": "integer", "label": "B"}
        params = [item, item, item | {"label": "A"}]
        results = []
        with tempfile.TemporaryDirectory() as tmp:
            m, r = (pathlib.Path(tmp) / name for name in ("manifest", "registry"))
            for ordered in (params, params[::-1], params[1:] + params[:1]):
                rows[1]["operations"][0].update(request_params=ordered, response_params=ordered)
                m.write_text(json.dumps(complete_manifest(_sample_manifest_for_ids(ids), rows)))
                r.write_text(json.dumps(rows))
                bind_registry(m, r)
                original = copy.deepcopy(rows)
                with self.assertLogs("rights_snapshot", level="WARNING") as log:
                    catalog = PUBLIC_INDEX.build_public_catalog_index(
                        r, write_rights(m.with_name("rights"), json.dumps(rights)), operation_manifest_path=m, now=FIXED_NOW,
                        extra_routes_by_spec_id={ids[0]: [{"provider": "gateway"}]})
                self.assertIn("description", " ".join(log.output))
                self.assertEqual(rows, original)
                blocked = next(d for d in catalog["datasets"] if d["id"] == ids[0])
                self.assertEqual(blocked["operation_count"], 1)
                self.assertEqual(blocked["distribution_policy"], "hosted_pack_ok")
                self.assertEqual([route["provider"] for route in blocked["routes"]], ["data.go.kr"])
                self.assertNotIn("endpoint", blocked["routes"][0])
                files, index = RESOLVERS.build_resolver_payloads(json.loads(m.read_bytes()))
                self.assertEqual(index["operation_count"], 1)
                self.assertEqual([json.loads(f)["dataset_id"] for f in files.values()], ids[1:])
                payload = UNIFIED_SPECS.compile_data_go_kr(m, r, FIXED_NOW.isoformat())
                self.assertEqual([d["dataset_id"] for d in payload["datasets"]], ids[1:])
                op = payload["datasets"][0]["operations"][0]
                for field in ("request_params", "response_fields"):
                    self.assertEqual([p["description"] for p in op[field]], ["A"])
                    op[field] += [op[field][0] | {"description": "B"}, op[field][0]]
                UNIFIED_SPECS.validate_spec_ids(payload)
                for field in ("request_params", "response_fields"):
                    self.assertEqual([p["description"] for p in op[field]], ["A"])
                results.append(json.dumps(payload))
        self.assertEqual(len(set(results)), 1)

    def test_duplicate_names_use_distinct_upstream_keys(self):
        ids = ["15157820"]
        manifest = _sample_manifest_for_ids(ids * 2)
        registry = _sample_registry_for_ids(ids)
        operations = [{"name": op["provenance"]["operation_name"],
                       "endpoint": op["transport"]["endpoint"],
                       "source": {"system": "data.go.kr", "url": op["provenance"]["source_url"],
                                  "raw": {"operation_seq": op["provenance"]["upstream_operation_key"]}},
                       "request_params": [{"name": field}]} for op, field in zip(manifest["operations"], ("a", "b"), strict=True)]
        for op, field in zip(manifest["operations"], ("a", "b"), strict=True):
            op["requirements"].update(auth_parameter_names=[], approval_parameter_names=[field])
        manifest = complete_manifest(manifest)
        with tempfile.TemporaryDirectory() as tmp:
            m, r = (pathlib.Path(tmp) / name for name in ("manifest", "registry"))
            m.write_text(json.dumps(manifest))
            def compile_ops(rows):
                registry[0]["operations"] = rows
                r.write_text(json.dumps(registry))
                bind_registry(m, r)
                return UNIFIED_SPECS.compile_data_go_kr(m, r, FIXED_NOW.isoformat())["datasets"][0]["operations"]
            with self.assertRaises(ValueError):
                compile_ops(operations[:1])
            result = compile_ops(operations)
            self.assertEqual(result, compile_ops(operations[::-1]))
            expected = {op["operation_id"]: field for op, field in zip(manifest["operations"], ("a", "b"), strict=True)}
            self.assertEqual({op["operation_id"]: op["request_params"][0]["name"] for op in result}, expected)
            with self.assertRaises(ValueError):
                compile_ops(operations[:1] * 2)
            for field, value in (("endpoint", "https://example.invalid/"), ("protocol", "SOAP"), ("source", {})):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    compile_ops([operations[0] | {field: value}, operations[1]])

    def test_upstream_keys_are_scoped_to_dataset_and_not_portal(self):
        manifest = _sample_manifest_for_ids(["1001", "1002"])
        registry = _sample_registry_for_ids(["1001", "1002"])
        for op, row, system in zip(manifest["operations"], registry, ("data.go.kr", "safetydata.go.kr"), strict=True):
            op["provenance"].update(source_system=system, upstream_operation_key="shared")
            row["source"]["system"] = "data.go.kr"
            raw = {"operation_seq": "shared"}
            url = op["provenance"]["source_url"]
            if system == "safetydata.go.kr":
                raw = {"source_interface_id": "shared", "source_api_type": "REST"}
                url = "https://www.safetydata.go.kr/disaster-data/view?dataSn=100"
            row["operations"][0].update(source={"system": system, "url": url, "raw": raw},
                                        endpoint=op["transport"]["endpoint"], request_params=[{"name": "serviceKey"}])
        manifest = complete_manifest(manifest)

        def resolve(rows):
            m, r, _ = bound_inputs(self, rows, None, manifest)
            return RESOLVERS.build_resolver_payloads(m, registry=r.read_bytes())

        _, index = resolve(registry)
        self.assertEqual(index["operation_count"], 2)
        conflict = copy.deepcopy(registry)
        conflict[1]["operations"][0]["source"]["raw"]["data_sn"] = "101"
        with self.assertRaisesRegex(ValueError, "safetydata operation URL"):
            resolve(conflict)
        for field in ("source", "endpoint"):
            broken = copy.deepcopy(registry)
            del broken[0]["operations"][0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                resolve(broken)

    def test_catalog_registry_sections_are_alternatives(self):
        good = snapshot([_make_rights()])
        key = good["entries"][0]["spec_id"]
        rows = _sample_registry_for_ids([key])
        changed = [rows[0] | {"title": "Changed title"}]
        conflict = [rows[0] | {"provider": "open_assembly"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg, rights, manifest, catalog, seo = (root / n for n in ("reg", "rights", "manifest", "catalog", "seo"))
            write_rights(rights, json.dumps(good))
            manifest.write_text(json.dumps(_sample_manifest_for_ids([key])))

            def build(document):
                reg.write_text(json.dumps(document))
                bind_registry(manifest, reg)
                return PUBLIC_INDEX.main([
                    "--registry", str(reg), "--operation-manifest", str(manifest), "--source-rights", str(rights),
                    "--output", str(catalog), "--top-seo-output", str(seo),
                ])

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(build(rows), 0)
                self.assertEqual(json.loads(catalog.read_bytes())["summary"]["zone_b_hosted_eligible"], 1)
                before = catalog.read_bytes(), seo.read_bytes()
                for name, sibling in (("specs", "services"), ("services", "specs")):
                    self.assertEqual(build({name: rows}), 0)
                    self.assertEqual((catalog.read_bytes(), seo.read_bytes()), before)
                    for case in ({name: changed, sibling: conflict}, {sibling: conflict, name: changed},
                                 {name: changed, sibling: changed}, {name: changed, sibling: []},
                                 {name: changed, sibling: None}, {name: changed, "datasets": conflict},
                                 {name: changed + conflict}):
                        with self.subTest(section=name, keys=list(case)):
                            with self.assertRaises(ValueError):
                                build(case)
                            self.assertEqual((catalog.read_bytes(), seo.read_bytes()), before)

    def test_invalid_inputs_rejected_before_replacing_any_output(self):
        old = "2000-01-01T00:00:00Z"
        good = snapshot([_make_rights()])
        row = good["entries"][0]
        specs = _sample_registry_for_ids([row["spec_id"]])
        denied = row | {"commercial_ok": False}
        other = specs[0] | {"provider": "open_assembly"}
        cases = {
            "schema": (specs, good | {"schema_version": "datapan.source-rights.v0"}),
            "expired": (specs, good | {"expires_at": old}),
            "generated": (specs, good | {"generated_at": old}),
            "observed": (specs, good | {"entries": [row | {"observed_at": old}]}),
            "expired row": (specs, good | {"entries": [row | {"expires_at": old}]}),
            "missing join": ([], good),
            "no id": ([{}], good),
        }
        cases["blank provider"] = (specs, good | {"entries": [row | {"provider": "   "}]})
        for key in ("spec_id", "observed_at", "derivative_ok", "license_code"):
            incomplete = row.copy()
            del incomplete[key]
            cases[key] = (specs, good | {"entries": [incomplete]})
        for n, pair in enumerate(([row, denied], [denied, row], [row, row])):
            cases[f"rights {n}"] = (specs, good | {"entries": pair, "entry_count": 2})
        for n, pair in enumerate((specs + [other], [other] + specs, specs * 2)):
            cases[f"registry {n}"] = (pair, good)
            cases[f"split registry {n}"] = ({"specs": pair[:1], "services": pair[1:]}, good)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            reg, rights, manifest = (root / name for name in ("reg", "rights", "manifest"))
            manifest.write_text(json.dumps(_sample_manifest_for_ids([row["spec_id"]])))
            common = ["--registry", str(reg), "--source-rights", str(rights)]
            ops = ["--operation-manifest", str(manifest)]
            out = root / "outputs"
            out.mkdir()
            commands = [
                (PUBLIC_INDEX, ops + ["--output", str(out / "catalog")]),
                (RESOLVERS, ops + ["--output-dir", str(out / "resolvers")]),
                (UNIFIED_SPECS, ops + ["--specs-dir", str(root / "empty"), "--archive-dir", str(out / "specs")]),
            ]

            def outputs():
                return {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

            reg.write_text(json.dumps(specs))
            bind_registry(manifest, reg)
            write_rights(rights, json.dumps(good))
            with contextlib.redirect_stdout(io.StringIO()):
                for module, args in commands:
                    self.assertEqual(module.main(common + args), 0)
            catalog = json.loads((out / "catalog").read_bytes())
            self.assertEqual(catalog["generated_at"], good["generated_at"])
            self.assertEqual(catalog["summary"]["zone_b_hosted_eligible"], 1)
            previous = outputs()
            embedded = UNIFIED_SPECS.compile_data_go_kr(
                manifest, reg, good["generated_at"], source_rights_path=rights
            )
            dataset = embedded["datasets"][0]
            self.assertEqual(dataset["distribution_policy"], "hosted_pack_ok")
            folder = root / "empty"
            folder.mkdir()
            spec = folder / "data_go_kr.spec.json"
            for stamp in (old, None, "2999-01-01T00:00:00Z"):
                dataset["rights"]["observed_at"] = stamp
                spec.write_text(json.dumps(embedded))
                with self.subTest(observed_at=stamp):
                    with self.assertRaisesRegex(ValueError, "observed_at"):
                        UNIFIED_SPECS.main(["--specs-dir", str(folder), "--archive-dir", str(out / "specs"),
                                            "--operation-manifest", str(root / "absent")])
                    self.assertEqual(outputs(), previous)
            spec.unlink()
            original = manifest.read_bytes()
            # Reproject and bind each mutation: neither an old operation digest nor
            # a stale source_snapshot should be the reason for rejection.
            sample = json.loads(original)
            changes = [{"endpoint": endpoint} for endpoint in (
                "https:///missing-host", "https://:443/path", "ftp://example.org/path",
                "//example.org/path", "/only-path", "https://example.org", "https://example.org?x=1",
                "https://bad..example.org/path", "https://example.org:65536/path",
                "https://@example.org/path", "https://example.org/a b", "https://example.org/a#x",
                "https://example.org/../path", "https://example.org/%2e%2e/path", "https://example.org//x",
            )]
            for field in ("request_params", "response_params"):
                param = {"name": "item", "type": "integer"}
                for other in ({"type": "string"}, {"required": True}, {"format": "date"},
                              {"location": "header"}, {"auth": True}, {"enum_values": ["v"]}):
                    pair = [param, param | other]
                    changes.extend([{field: pair}, {field: pair[::-1]}])
                changes.extend({field: [bad]} for bad in ({}, {"name": " item"}, {"name": " "}, None))
            for change in changes:
                rows = copy.deepcopy(specs)
                rows[0]["operations"][0].update(change)
                projected = complete_manifest(sample, rows)
                reg.write_text(json.dumps(rows))
                manifest.write_text(json.dumps(projected))
                bind_registry(manifest, reg)
                # Format is available only in the original registry.
                pair = change.get("request_params", [])
                if "endpoint" in change or (len(pair) == 2 and not any("format" in p for p in pair)):
                    with self.subTest(change=change, generator="manifest-only"), self.assertRaises(ValueError):
                        RESOLVERS.build_resolver_payloads(json.loads(manifest.read_bytes()), dataset_filter=set())
                for module, args in commands:
                    with self.subTest(change=change, generator=module.__name__):
                        with self.assertRaises(ValueError):
                            module.main(common + args)
                        self.assertEqual(outputs(), previous)
            reg.write_text(json.dumps(specs))
            manifest.write_bytes(original)
            invalid_manifests = {}
            for field, value in (("sha256", "0" * 64), ("bytes", reg.stat().st_size + 1)):
                broken = json.loads(original)
                broken["source_snapshot"][field] = value
                invalid_manifests[field] = broken
            for field in ("operation_name", "provider", "upstream_operation_key", "source_system", "dataset_id", "operation_id"):
                for value in (None, "  ", 42):
                    broken = json.loads(original)
                    op = broken["operations"][0]
                    provenance = op if field == "operation_id" else op["provenance"]
                    if value is None:
                        del provenance[field]
                    else:
                        provenance[field] = value
                    invalid_manifests[f"{field}={value!r}"] = broken
            conflict = json.loads(original)
            second = copy.deepcopy(conflict["operations"][0])
            second["operation_id"] = "f" * 64
            second["provenance"].update(provider="ecos", upstream_operation_key="other")
            second["transport"]["endpoint"] += "/other"
            conflict["operations"].append(second)
            invalid_manifests["conflicting providers"] = conflict
            invalid_manifests["reversed conflict"] = conflict | {"operations": conflict["operations"][::-1]}
            for label, changes in (
                ("duplicate upstream key", {}),
                ("conflicting systems", {"source_system": "safetydata.go.kr", "upstream_operation_key": "other"}),
            ):
                pair = json.loads(original)
                duplicate = copy.deepcopy(pair["operations"][0])
                duplicate["operation_id"] = "f" * 64
                duplicate["provenance"].update(changes)
                duplicate["transport"]["endpoint"] = ""  # Must reject before filtering.
                pair["operations"].append(duplicate)
                invalid_manifests[label] = pair
                invalid_manifests[label + " reversed"] = pair | {"operations": pair["operations"][::-1]}
            # Remove every required member, including nullable transport keys.
            def omissions(node, path=()):
                if isinstance(node, dict):
                    for key, value in node.items():
                        broken = json.loads(original)
                        target = broken
                        for part in path:
                            target = target[part]
                        del target[key]
                        invalid_manifests[str(path + (key,))] = broken
                        omissions(value, path + (key,))
                elif isinstance(node, list) and node:
                    omissions(node[0], path + (0,))

            omissions(json.loads(original))
            for section, key, value in (
                ("provenance", "source_url", " "), ("provenance", "source_url", "https://example.invalid/"),
                ("transport", "endpoint", " "), ("transport", "endpoint", None),
                ("transport", "endpoint", "https://example.invalid/"), ("transport", "method", None),
                ("call_readiness", "reason", " "), ("eligibility", "status", "eligible"),
                (None, "protocol", "SOAP"), (None, "protocol", " "), (None, "operation_id", "e" * 64),
            ):
                broken = json.loads(original)
                op = broken["operations"][0]
                (op[section] if section else op)[key] = value
                invalid_manifests[f"{key}={value!r}"] = broken
            for case, broken in invalid_manifests.items():
                manifest.write_text(json.dumps(broken))
                for module, args in commands:
                    with self.subTest(case=case, generator=module.__name__):
                        with self.assertRaises(ValueError):
                            module.main(common + args)
                        self.assertEqual(outputs(), previous)
            manifest.write_bytes(original)
            pair = [{"name": "same", "request_params": [{"name": field}]} for field in ("a", "b")]
            for i, operations in enumerate((pair, pair[::-1], pair[:1] * 2)):
                cases[f"duplicate registry operation {i}"] = ([specs[0] | {"operations": operations}], good)
            cases["missing registry provider"] = ([{k: v for k, v in specs[0].items() if k != "provider"}], good)
            for field, value in (("provider", "ecos"), ("provider", " "), ("source_id", "ecos"),
                                 ("source_system", "safetydata.go.kr")):
                cases[f"registry {field}={value}"] = ([specs[0] | {field: value}], good)
            cases["operation system conflict"] = ([specs[0] | {
                "operations": [{"name": "op", "source": {"system": "safetydata.go.kr"}}]
            }], good)
            cases["blank registry id"] = ([specs[0] | {"id": " "}], good)
            cases["blank rights id"] = (specs, good | {"entries": [row | {"spec_id": " "}]})
            cases["provider conflict"] = (specs, good | {"entries": [row | {"provider": "ecos"}]})
            for key, value in (("source_id", "ecos"), ("source_id", " "), ("protocol", "SOAP"), ("http_method", "POST"),
                               ("endpoint", " "), ("dataset_id", "other"), ("source_url", "https://example.invalid/")):
                broken = copy.deepcopy(specs)
                broken[0]["operations"][0][key] = value
                cases[f"registry operation {key}={value}"] = (broken, good)
            for value in (" ", "https://www.data.go.kr/catalog/other/openapi.json"):
                cases[f"rights URL {value}"] = (specs, good | {"entries": [row | {"source_url": value}]})
            for field in ("url", "system", "source"):
                broken = copy.deepcopy(specs)
                parent = broken[0] if field == "source" else broken[0]["source"]
                parent.pop(field, None)
                cases[f"missing portal {field}"] = (broken, good)
            for level in ("dataset", "operation"):
                for field, value in (("list_id", "999"), ("meta_url", catalog_url("999")),
                                     ("source_url", catalog_url("999")), ("portal_url", catalog_url("999"))):
                    broken = copy.deepcopy(specs)
                    target = broken[0] if level == "dataset" else broken[0]["operations"][0]
                    target["source"]["raw"][field] = value
                    cases[f"{level} raw {field}"] = (broken, good)
            for field in ("source", "system", "url", "raw", "operation_seq"):
                broken = copy.deepcopy(specs)
                op = broken[0]["operations"][0]
                parent = op if field == "source" else op["source"]
                if field == "operation_seq":
                    parent = parent["raw"]
                del parent[field]
                cases[f"missing operation {field}"] = (broken, good)
            for value in ("", " ", " key-1 ", 1, True, None):
                broken = copy.deepcopy(specs)
                broken[0]["operations"][0]["source"]["raw"]["operation_seq"] = value
                cases[f"invalid operation key {value!r}"] = (broken, good)
            stripped = copy.deepcopy(specs)
            del stripped[0]["source"]
            stripped[0]["operations"] = [{"name": specs[0]["operations"][0]["name"]}]
            cases["name alone without protocol hints"] = (stripped, good)
            cases["missing dataset"] = ([], snapshot([]))
            cases["other dataset"] = (_sample_registry_for_ids(["other"]), snapshot([]))
            incomplete = copy.deepcopy(specs)
            del incomplete[0]["operations"]
            cases["missing operations"] = (incomplete, good)
            for ops in ([], [{"name": "other"}]):
                cases[f"unmatched {ops}"] = ([specs[0] | {"operations": ops}], good)
            encoded = {k: (json.dumps(r), json.dumps(v)) for k, (r, v) in cases.items()}
            pin = rights.with_name(rights.name + ".sha256")
            reg.write_text(json.dumps(specs))
            bind_registry(manifest, reg)
            write_rights(rights, json.dumps(good))
            for bad_pin in ("0" * 64, None):
                if bad_pin is None:
                    pin.unlink()
                else:
                    pin.write_text(bad_pin)
                for module, args in commands:
                    with self.assertRaisesRegex(ValueError, "source-rights digest"):
                        module.main(common + args)
                    self.assertEqual(outputs(), previous)
            # Inject duplicate members before parsing; a dict would lose the first value.
            for index, key in enumerate(("id", "spec_id")):
                inputs = [json.dumps(specs), json.dumps(good)]
                field = f'"{key}":'
                inputs[index] = inputs[index].replace(field, f'{field} "other", {field}', 1)
                encoded[f"duplicate member {key}"] = inputs
            for case, (registry, payload) in encoded.items():
                reg.write_text(registry)
                bind_registry(manifest, reg)
                write_rights(rights, payload)
                for module, args in commands:
                    with self.subTest(case=case, generator=module.__name__):
                        with self.assertRaises(ValueError):
                            module.main(common + args)
                        self.assertEqual(outputs(), previous)


    # ------------------------------------------------------------------
    # Case (1): kogl_3 (synthetic cohort including 15157820)
    # ------------------------------------------------------------------
    def test_case1_kogl3_including_15157820_and_synthetic_entries_across_all_generators(self) -> None:
        # Even if commercial_ok=True, third_party_rights=False, and even if derivative_ok
        # were erroneously True or None, kogl_3 must NEVER be hosted_pack_ok or hosted_verbatim_only.
        for deriv_val in (False, None, True):
            rights = _make_rights(
                spec_id="15157820",
                license_code="kogl_3",
                commercial_ok=True,
                derivative_ok=deriv_val,
                third_party_rights=False,
            )
            decision = CLEARANCE.evaluate_hosted_clearance("data.go.kr", rights, now=FIXED_NOW)
            self.assertEqual(decision.distribution_policy, "byo_local_only")
            self.assertFalse(decision.hosted_eligible)
            self.assertEqual(RESOLVERS.classify_distribution_policy("data.go.kr", rights, now=FIXED_NOW), "byo_local_only")
            self.assertEqual(UNIFIED_SPECS.classify_distribution_policy("data.go.kr", rights, now=FIXED_NOW), "byo_local_only")
            policy, zones = PUBLIC_INDEX.derive_distribution_policy(rights, provider="data.go.kr", now=FIXED_NOW)
            self.assertEqual(policy, "manual_review" if deriv_val is None else "byo_local_only")
            self.assertEqual(zones, ["zone_a_byo"])

        # Also test derivative_ok=False on an otherwise whitelisted kogl_1 -> fail-closed byo_local_only.
        kogl1_no_deriv = _make_rights(
            spec_id="15157820",
            license_code="kogl_1",
            commercial_ok=True,
            derivative_ok=False,
            third_party_rights=False,
        )
        self.assertEqual(RESOLVERS.classify_distribution_policy("data.go.kr", kogl1_no_deriv, now=FIXED_NOW), "byo_local_only")
        self.assertEqual(UNIFIED_SPECS.classify_distribution_policy("data.go.kr", kogl1_no_deriv, now=FIXED_NOW), "byo_local_only")
        self.assertEqual(
            PUBLIC_INDEX.derive_distribution_policy(kogl1_no_deriv, provider="data.go.kr", now=FIXED_NOW),
            ("byo_local_only", ["zone_a_byo"]),
        )

        # Simulate 15157820 + 80 additional kogl_3 entries + 2 valid entries (unrestricted + kogl_1).
        kogl3_ids = ["15157820"] + [f"159000{i:02d}" for i in range(1, 81)]
        self.assertEqual(len(kogl3_ids), 81)
        valid_ids = ["15084084", "15081808"]
        all_ids = kogl3_ids + valid_ids

        entries = [
            _make_rights(
                spec_id=ds_id,
                license_code="kogl_3",
                commercial_ok=True,
                derivative_ok=False,
                third_party_rights=False,
            )
            for ds_id in kogl3_ids
        ] + [
            _make_rights(
                spec_id="15084084",
                license_code="kogl_1",
                commercial_ok=True,
                derivative_ok=True,
                third_party_rights=False,
            ),
            _make_rights(
                spec_id="15081808",
                license_code="unrestricted",
                commercial_ok=True,
                derivative_ok=True,
                third_party_rights=False,
            ),
        ]

        registry = _sample_registry_for_ids(all_ids)
        # 1) Public catalog index generator
        m, r, sr = bound_inputs(self, registry, snapshot(entries, FIXED_NOW.isoformat()))
        idx = PUBLIC_INDEX.build_public_catalog_index(
            r, sr, operation_manifest_path=m,
            generated_at="2026-12-28T04:00:00Z",
            now=FIXED_NOW,
        )
        self.assertEqual(idx["summary"]["total_datasets"], len(all_ids))
        self.assertEqual(idx["summary"]["zone_b_hosted_eligible"], 2)
        self.assertEqual(idx["summary"]["byo_local_only"], len(kogl3_ids))
        self.assertNotIn("hosted_verbatim_only", idx["summary"]["by_distribution_policy"])
        self.assertEqual(idx["summary"]["by_distribution_policy"].get("hosted_pack_ok"), 2)
        by_id_pub = {row["id"]: row for row in idx["datasets"]}
        for ds_id in kogl3_ids:
            self.assertEqual(by_id_pub[ds_id]["distribution_policy"], "byo_local_only")
            self.assertEqual(by_id_pub[ds_id]["available_zones"], ["zone_a_byo"])
        for ds_id in valid_ids:
            self.assertEqual(by_id_pub[ds_id]["distribution_policy"], "hosted_pack_ok")
            self.assertEqual(by_id_pub[ds_id]["available_zones"], ["zone_a_byo", "zone_b_hosted_eligible"])

        # 2) Dataset resolvers generator (including real operation-manifest entry for 15157820)
        manifest = _sample_manifest_for_ids(all_ids)
        m, r, sr = bound_inputs(self, registry, snapshot(entries, FIXED_NOW.isoformat()), manifest)
        ds_bytes, resolver_index = RESOLVERS.build_resolver_payloads(
            m, registry=r, rights_snapshot=sr,
            schema=RESOLVER_SCHEMA,
            now=FIXED_NOW,
        )
        self.assertEqual(resolver_index["dataset_count"], len(all_ids))
        for ds_id in kogl3_ids:
            self.assertEqual(resolver_index["datasets"][ds_id]["distribution_policy"], "byo_local_only")
            payload = json.loads(ds_bytes[f"datasets/{ds_id}.json"].decode("utf-8"))
            self.assertEqual(payload["distribution_policy"], "byo_local_only")
        for ds_id in valid_ids:
            self.assertEqual(resolver_index["datasets"][ds_id]["distribution_policy"], "hosted_pack_ok")

        # Real operation-manifest targeted check for 15157820 with kogl_3 rights
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            rights_file = tmp_path / "rights.json"
            out_dir = tmp_path / "resolvers"
            write_rights(rights_file,
                json.dumps(snapshot([
                    _make_rights(
                        spec_id="15157820",
                        license_code="kogl_3",
                        commercial_ok=True,
                        derivative_ok=False,
                        third_party_rights=False,
                    )
                ])),
                encoding="utf-8",
            )
            registry_file = tmp_path / "registry.json"
            real = [op for op in json.loads(MANIFEST_PATH.read_bytes())["operations"]
                    if op["provenance"]["dataset_id"] == "15157820"]
            subset = tmp_path / "subset.json"
            subset.write_text(json.dumps(complete_manifest({"operations": real})))
            rows = _sample_registry_for_ids(["15157820"])
            rows[0]["operations"] = [r["operations"][0] for r in registry_rows({"operations": real})]
            registry_file.write_text(json.dumps(rows))
            bind_registry(subset, registry_file)
            rc = RESOLVERS.main(
                [
                    "--operation-manifest",
                    str(subset),
                    "--registry", str(registry_file),
                    "--source-rights",
                    str(rights_file),
                    "--output-dir",
                    str(out_dir),
                    "--dataset-id",
                    "15157820",
                    "--validate",
                ]
            )
            self.assertEqual(rc, 0)
            real_15157820 = json.loads((out_dir / "datasets/15157820.json").read_text(encoding="utf-8"))
            self.assertEqual(real_15157820["dataset_id"], "15157820")
            self.assertEqual(real_15157820["distribution_policy"], "byo_local_only")
            self.assertEqual(real_15157820["rights"]["license_code"], "kogl_3")

        # 3) Unified API specs generator
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            m_path = tmp_path / "manifest.json"
            r_path = tmp_path / "registry.json"
            sr_path = tmp_path / "rights.json"
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            r_path.write_text(json.dumps(_sample_registry_for_ids(all_ids)), encoding="utf-8")
            bind_registry(m_path, r_path)
            write_rights(sr_path, json.dumps(snapshot(entries, FIXED_NOW.isoformat())), encoding="utf-8")

            compiled = UNIFIED_SPECS.compile_data_go_kr(
                m_path, r_path, "2026-12-28T04:00:00Z", source_rights_path=sr_path, now=FIXED_NOW
            )
            jsonschema.Draft202012Validator(SPEC_SCHEMA, format_checker=jsonschema.FormatChecker()).validate(compiled)
            by_id_spec = {ds["dataset_id"]: ds for ds in compiled["datasets"]}
            for ds_id in kogl3_ids:
                self.assertEqual(by_id_spec[ds_id]["distribution_policy"], "byo_local_only")
            for ds_id in valid_ids:
                self.assertEqual(by_id_spec[ds_id]["distribution_policy"], "hosted_pack_ok")

    # ------------------------------------------------------------------
    # Case (2): expires_at expired / at-boundary / invalid format -> fail-closed
    # ------------------------------------------------------------------
    def test_case2_expires_at_expired_or_invalid_format_fails_closed(self) -> None:
        valid_rights = _make_rights(spec_id="15084084", license_code="kogl_1")
        bad_expiry_values = [
            None,  # explicit expires_at: null must fail closed
            "2026-12-27T23:59:59Z",  # past
            "2026-12-28T04:00:00Z",  # exact boundary == FIXED_NOW (expired)
            "2026-12-28T13:00:00+09:00",  # exact boundary in +09:00 == FIXED_NOW
            "not-a-timestamp",
            "2027-01-01",  # date-only (missing time & tz)
            "2027-01-01T00:00:00",  # naive timestamp (missing tz)
            "",
            1234567890,
            True,
        ]

        # Test expires_at across all 5 levels: policy root, source entry, tos_evidence,
        # allowed_rights_scope, and dataset rights.
        for bad_val in bad_expiry_values:
            # (a) Policy-level expires_at
            p_root = _base_policy()
            p_root["expires_at"] = bad_val
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_root, now=FIXED_NOW)

            # (b) Source-level expires_at
            p_source = _base_policy()
            p_source["sources"][0]["expires_at"] = bad_val
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_source, now=FIXED_NOW)

            # (c) tos_evidence-level expires_at
            p_tos = _base_policy()
            p_tos["sources"][0]["tos_evidence"]["expires_at"] = bad_val
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_tos, now=FIXED_NOW)

            # (d) allowed_rights_scope-level expires_at
            p_scope = _base_policy()
            p_scope["sources"][0]["allowed_rights_scope"]["expires_at"] = bad_val
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_scope, now=FIXED_NOW)

            # (e) Dataset rights-level expires_at
            r_bad = _make_rights(
                spec_id="15084084",
                license_code="kogl_1",
                include_expires_at=True,
                expires_at=bad_val,
            )
            self._assert_all_generators_deny("data.go.kr", r_bad, clearance_policy=_base_policy(), now=FIXED_NOW)

            # (f) Dataset container-level expires_at via evaluate_hosted_clearance(dataset=...)
            ds_decision = CLEARANCE.evaluate_hosted_clearance(
                "data.go.kr",
                valid_rights,
                clearance_policy=_base_policy(),
                now=FIXED_NOW,
                dataset={"id": "15084084", "expires_at": bad_val},
            )
            self.assertEqual(ds_decision.distribution_policy, "byo_local_only")
            self.assertFalse(ds_decision.hosted_eligible)

        # Strictly future expires_at across all levels must succeed across all 3 generators.
        p_future = _base_policy()
        p_future["expires_at"] = "2026-12-28T04:00:01Z"
        p_future["sources"][0]["expires_at"] = "2027-01-15T00:00:00+09:00"
        p_future["sources"][0]["tos_evidence"]["expires_at"] = "2027-02-01T00:00:00Z"
        p_future["sources"][0]["allowed_rights_scope"]["expires_at"] = "2027-03-01T00:00:00Z"
        r_future = _make_rights(
            spec_id="15084084",
            license_code="kogl_1",
            include_expires_at=True,
            expires_at="2027-04-01T00:00:00Z",
        )
        self.assertEqual(
            RESOLVERS.classify_distribution_policy("data.go.kr", r_future, clearance_policy=p_future, now=FIXED_NOW),
            "hosted_pack_ok",
        )
        self.assertEqual(
            UNIFIED_SPECS.classify_distribution_policy("data.go.kr", r_future, clearance_policy=p_future, now=FIXED_NOW),
            "hosted_pack_ok",
        )
        self.assertEqual(
            PUBLIC_INDEX.derive_distribution_policy(r_future, provider="data.go.kr", clearance_policy=p_future, now=FIXED_NOW),
            ("hosted_pack_ok", ["zone_a_byo", "zone_b_hosted_eligible"]),
        )

    # ------------------------------------------------------------------
    # Case (3): missing clearance file / missing policy_version / missing license_code / missing rights
    # ------------------------------------------------------------------
    def test_case3_missing_clearance_policy_version_license_or_rights_fails_closed(self) -> None:
        valid_rights = _make_rights(spec_id="15084084", license_code="kogl_1")

        # (a) Missing clearance file path & None policy
        with tempfile.TemporaryDirectory() as tmp:
            missing_path = pathlib.Path(tmp) / "does-not-exist.json"
            self.assertEqual(
                RESOLVERS.classify_distribution_policy("data.go.kr", valid_rights, clearance_path=missing_path, now=FIXED_NOW),
                "byo_local_only",
            )
            self.assertEqual(
                UNIFIED_SPECS.classify_distribution_policy("data.go.kr", valid_rights, clearance_path=missing_path, now=FIXED_NOW),
                "byo_local_only",
            )
            self.assertEqual(
                PUBLIC_INDEX.derive_distribution_policy(valid_rights, provider="data.go.kr", clearance_path=missing_path, now=FIXED_NOW),
                ("byo_local_only", ["zone_a_byo"]),
            )

            # Corrupt JSON clearance file
            corrupt_path = pathlib.Path(tmp) / "corrupt.json"
            corrupt_path.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(
                RESOLVERS.classify_distribution_policy("data.go.kr", valid_rights, clearance_path=corrupt_path, now=FIXED_NOW),
                "byo_local_only",
            )
            self.assertEqual(
                UNIFIED_SPECS.classify_distribution_policy("data.go.kr", valid_rights, clearance_path=corrupt_path, now=FIXED_NOW),
                "byo_local_only",
            )
            self.assertEqual(
                PUBLIC_INDEX.derive_distribution_policy(valid_rights, provider="data.go.kr", clearance_path=corrupt_path, now=FIXED_NOW),
                ("byo_local_only", ["zone_a_byo"]),
            )

            # End-to-end generator execution with missing clearance file
            manifest = _sample_manifest_for_ids(["15084084"])
            registry = _sample_registry_for_ids(["15084084"])
            m_path = pathlib.Path(tmp) / "m.json"
            r_path = pathlib.Path(tmp) / "r.json"
            sr_path = pathlib.Path(tmp) / "sr.json"
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            r_path.write_text(json.dumps(registry), encoding="utf-8")
            bind_registry(m_path, r_path)
            write_rights(sr_path, json.dumps(snapshot([valid_rights], FIXED_NOW.isoformat())), encoding="utf-8")

            _, res_idx = RESOLVERS.build_resolver_payloads(
                m_path, registry=r_path, rights_snapshot=sr_path,
                clearance_path=missing_path, now=FIXED_NOW
            )
            self.assertEqual(res_idx["datasets"]["15084084"]["distribution_policy"], "byo_local_only")

            compiled = UNIFIED_SPECS.compile_data_go_kr(
                m_path, r_path, "2026-12-28T04:00:00Z", source_rights_path=sr_path, clearance_path=missing_path, now=FIXED_NOW
            )
            self.assertEqual(compiled["datasets"][0]["distribution_policy"], "byo_local_only")

            pub_idx = PUBLIC_INDEX.build_public_catalog_index(
                r_path, sr_path, operation_manifest_path=m_path,
                clearance_path=missing_path, now=FIXED_NOW
            )
            self.assertEqual(pub_idx["datasets"][0]["distribution_policy"], "byo_local_only")
            self.assertEqual(pub_idx["summary"]["zone_b_hosted_eligible"], 0)

        # (b) Explicit None clearance policy
        self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=None, now=FIXED_NOW)

        # (c) Missing policy_version
        no_ver = _base_policy()
        del no_ver["policy_version"]
        self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=no_ver, now=FIXED_NOW)

        # (d) Missing / empty / "missing" license_code
        for bad_lic in (None, "", "   ", "missing"):
            r_missing_lic = _make_rights(spec_id="15084084", license_code=bad_lic)
            self._assert_all_generators_deny(
                "data.go.kr", r_missing_lic, clearance_policy=_base_policy(), now=FIXED_NOW,
                expected_catalog_policy="manual_review",
            )

        # (e) Missing rights (None)
        self._assert_all_generators_deny(
            "data.go.kr", None, clearance_policy=_base_policy(), now=FIXED_NOW,
            expected_catalog_policy="manual_review",
        )

    # ------------------------------------------------------------------
    # Case (4): policy_version mismatch / unreviewed sources / non-whitelisted licenses
    # ------------------------------------------------------------------
    def test_case4_version_mismatch_unreviewed_sources_and_restricted_licenses_fail_closed(self) -> None:
        valid_rights = _make_rights(spec_id="15084084", license_code="kogl_1")

        # (a) policy_version mismatch
        for bad_version in ("2026.12.22-whitelist", "2026.12.24-whitelist", "", "latest"):
            bad_policy = _base_policy()
            bad_policy["policy_version"] = bad_version
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=bad_policy, now=FIXED_NOW)

        # (b) Unreviewed and unknown sources (even with valid kogl_1 rights)
        for source in (
            "ecos",
            "ecos.bok.or.kr",
            "kosis",
            "kosis.kr",
            "open_assembly",
            "open.assembly.go.kr",
            "seoul_open_data",
            "data.seoul.go.kr",
            "law_go_kr",
            "www.law.go.kr",
            "portal.koreaconnect.kr",
            "unknown_agency",
            "",
        ):
            self._assert_all_generators_deny(source, valid_rights, clearance_policy=_base_policy(), now=FIXED_NOW)

        # (c) Restricted / non-whitelisted licenses on data_go_kr (even if commercial_ok=True, third_party_rights=False)
        for bad_license in ("kogl_2", "kogl_3", "kogl_4", "cc_by_nc_sa", "other", "kogl_0", "cc_by_4_0"):
            r_bad_lic = _make_rights(
                spec_id="15084084",
                license_code=bad_license,
                commercial_ok=True,
                derivative_ok=True,
                third_party_rights=False,
            )
            self._assert_all_generators_deny(
                "data.go.kr", r_bad_lic, clearance_policy=_base_policy(), now=FIXED_NOW,
                expected_catalog_policy="manual_review" if bad_license == "other" else "byo_local_only",
            )

        # (d) Build archives re-enforces clearance even if a checked-in *.spec.json claims hosted_pack_ok for unreviewed source.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            specs_dir = root / "specs"
            specs_dir.mkdir()
            open_asm = json.loads((ROOT / "specs/v1/open_assembly.spec.json").read_text(encoding="utf-8"))
            tampered = copy.deepcopy(open_asm)
            tampered["datasets"][0]["distribution_policy"] = "hosted_pack_ok"
            # Keep rights schema-valid so the unreviewed source itself blocks hosting.
            tampered["datasets"][0]["rights"].update(
                fetch_status="ok", is_free=True, observed_at="2026-01-03T00:00:00Z",
            )
            (specs_dir / "open_assembly.spec.json").write_text(json.dumps(tampered), encoding="utf-8")

            # --validate must reject the drifted spec
            rc = UNIFIED_SPECS.main(["--specs-dir", str(specs_dir), "--validate"])
            self.assertNotEqual(rc, 0)

            # build_archives must fail-closed to 0 hosted_pack_ok_count
            spec_validator = jsonschema.Draft202012Validator(SPEC_SCHEMA, format_checker=jsonschema.FormatChecker())
            index_validator = jsonschema.Draft202012Validator(INDEX_SCHEMA, format_checker=jsonschema.FormatChecker())
            idx = UNIFIED_SPECS.build_archives(
                specs_dir,
                root / "archives",
                spec_validator=spec_validator,
                index_validator=index_validator,
                generated_at="2026-12-28T04:00:00Z",
                operation_manifest=root / "absent-manifest.json",
                registry_path=root / "absent-registry.json",
                now=FIXED_NOW,
            )
            asm_entry = next(s for s in idx["sources"] if s["source_id"] == "open_assembly")
            self.assertEqual(asm_entry["hosted_pack_ok_count"], 0)
            self.assertEqual(asm_entry["byo_local_only_count"], len(tampered["datasets"]))

    # ------------------------------------------------------------------
    # Case (5): valid data_go_kr unrestricted and kogl_1 -> hosted_pack_ok + zone_b_hosted_eligible
    # ------------------------------------------------------------------
    def test_case5_valid_data_go_kr_unrestricted_and_kogl1_admitted_across_all_generators(self) -> None:
        cases = [
            ("15081808", "unrestricted", True),
            ("15084084", "kogl_1", True),
            ("15084085", "kogl_1", None),
            ("15084086", "unrestricted", None),
        ]
        policy_future = _base_policy()
        policy_future["expires_at"] = "2027-06-01T00:00:00Z"

        entries = [
            _make_rights(
                spec_id=ds_id,
                license_code=lic,
                commercial_ok=True,
                derivative_ok=deriv,
                third_party_rights=False,
                fetch_status="ok",
                is_free=True,
            )
            for ds_id, lic, deriv in cases
        ]
        ids = [ds_id for ds_id, _, _ in cases]

        # Direct helper + direct generator classifiers
        for entry in entries:
            for source_ref in ("data_go_kr", "data.go.kr"):
                decision = CLEARANCE.evaluate_hosted_clearance(
                    source_ref, entry, clearance_policy=policy_future, now=FIXED_NOW
                )
                admitted = entry["derivative_ok"] is True
                policy = "hosted_pack_ok" if admitted else "byo_local_only"
                self.assertEqual(decision.distribution_policy, policy)
                self.assertEqual(decision.hosted_eligible, admitted)
                self.assertEqual(
                    RESOLVERS.classify_distribution_policy(source_ref, entry, clearance_policy=policy_future, now=FIXED_NOW),
                    policy,
                )
                self.assertEqual(
                    UNIFIED_SPECS.classify_distribution_policy(source_ref, entry, clearance_policy=policy_future, now=FIXED_NOW),
                    policy,
                )
                # The catalog must not promote a previously manual observation.
                expected = (
                    ("hosted_pack_ok", ["zone_a_byo", "zone_b_hosted_eligible"])
                    if entry["derivative_ok"] is True else ("manual_review", ["zone_a_byo"])
                )
                self.assertEqual(
                    PUBLIC_INDEX.derive_distribution_policy(entry, provider=source_ref, clearance_policy=policy_future, now=FIXED_NOW),
                    expected,
                )

        # End-to-end across all 3 generators
        manifest = _sample_manifest_for_ids(ids)
        registry = _sample_registry_for_ids(ids)

        m, r, sr = bound_inputs(self, registry, snapshot(entries, FIXED_NOW.isoformat()), manifest)
        _, res_idx = RESOLVERS.build_resolver_payloads(
            m, registry=r, rights_snapshot=sr,
            schema=RESOLVER_SCHEMA,
            clearance_policy=policy_future,
            now=FIXED_NOW,
        )
        policies = {key: "hosted_pack_ok" if ok else "byo_local_only" for key, _, ok in cases}
        for ds_id in ids:
            self.assertEqual(res_idx["datasets"][ds_id]["distribution_policy"], policies[ds_id])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            m_path = root / "manifest.json"
            r_path = root / "registry.json"
            sr_path = root / "rights.json"
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            r_path.write_text(json.dumps(registry), encoding="utf-8")
            bind_registry(m_path, r_path)
            write_rights(sr_path, json.dumps(snapshot(entries, FIXED_NOW.isoformat())), encoding="utf-8")

            compiled = UNIFIED_SPECS.compile_data_go_kr(
                m_path,
                r_path,
                "2026-12-28T04:00:00Z",
                source_rights_path=sr_path,
                clearance_policy=policy_future,
                now=FIXED_NOW,
            )
            jsonschema.Draft202012Validator(SPEC_SCHEMA, format_checker=jsonschema.FormatChecker()).validate(compiled)
            self.assertEqual({ds["dataset_id"]: ds["distribution_policy"] for ds in compiled["datasets"]}, policies)

        m, r, sr = bound_inputs(self, registry, snapshot(entries, FIXED_NOW.isoformat()))
        pub_idx = PUBLIC_INDEX.build_public_catalog_index(
            r, sr, operation_manifest_path=m,
            generated_at="2026-12-28T04:00:00Z",
            clearance_policy=policy_future,
            now=FIXED_NOW,
        )
        self.assertEqual(pub_idx["summary"]["zone_b_hosted_eligible"], 2)
        self.assertEqual(pub_idx["summary"]["byo_local_only"], 0)
        for row in pub_idx["datasets"]:
            if row["rights"]["derivative_ok"] is True:
                self.assertEqual(row["distribution_policy"], "hosted_pack_ok")
                self.assertEqual(row["available_zones"], ["zone_a_byo", "zone_b_hosted_eligible"])
            else:
                self.assertEqual(row["distribution_policy"], "manual_review")
                self.assertEqual(row["available_zones"], ["zone_a_byo"])

    def test_catalog_incomplete_permissions_remain_manual(self) -> None:
        for license_code in ("unrestricted", "kogl_1", "kogl_0", "kogl_3"):
            for field in ("commercial_ok", "third_party_rights", "derivative_ok"):
                for missing in (False, True):
                    with self.subTest(license_code=license_code, field=field, missing=missing):
                        rights = _make_rights(spec_id="15084084", license_code=license_code)
                        if missing:
                            del rights[field]
                        else:
                            rights[field] = None
                        self.assertEqual(
                            PUBLIC_INDEX.derive_distribution_policy(rights, now=FIXED_NOW),
                            ("manual_review", ["zone_a_byo"]),
                        )

    def test_invalid_policy_cannot_expand_hosted_eligibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for license_code in ("kogl_0", "kogl_2", "kogl_3", "kogl_1"):
                with self.subTest(license_code=license_code):
                    policy = _base_policy()
                    source = policy["sources"][0]
                    if license_code == "kogl_1":
                        del source["tos_evidence"]
                    else:
                        policy["allowed_hosted_licenses"].append(license_code)
                        source["allowed_rights_scope"]["allowed_licenses"].append(license_code)
                    path = pathlib.Path(tmp) / f"{license_code}.json"
                    path.write_text(json.dumps(policy), encoding="utf-8")
                    rights = _make_rights(license_code=license_code)
                    for module in (RESOLVERS, UNIFIED_SPECS):
                        self.assertEqual(
                            module.classify_distribution_policy("data.go.kr", rights, clearance_path=path, now=FIXED_NOW),
                            "byo_local_only",
                        )
                    self.assertEqual(
                        PUBLIC_INDEX.derive_distribution_policy(rights, clearance_path=path, now=FIXED_NOW),
                        ("byo_local_only", ["zone_a_byo"]),
                    )
                    self._assert_all_generators_deny("data.go.kr", rights, clearance_policy=policy, now=FIXED_NOW)

    def test_additional_fail_closed_invariants_and_cli_clearance_flag(self) -> None:
        valid_rights = _make_rights(spec_id="15084084", license_code="kogl_1")

        # (a) Per-source gate tampering: clearance_status != cleared, missing hosted_derived_layer,
        # require_third_party_rights_clear != True, or license only in source (not global).
        p_unreviewed = _base_policy()
        p_unreviewed["sources"][0]["clearance_status"] = "unreviewed"
        self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_unreviewed, now=FIXED_NOW)

        p_no_hosted = _base_policy()
        p_no_hosted["sources"][0]["allowed_delivery_modes"] = ["byo_local"]
        self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_no_hosted, now=FIXED_NOW)

        p_no_tp_gate = _base_policy()
        p_no_tp_gate["sources"][0]["allowed_rights_scope"]["require_third_party_rights_clear"] = False
        self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_no_tp_gate, now=FIXED_NOW)

        p_source_only_kogl3 = _base_policy()
        p_source_only_kogl3["sources"][0]["allowed_rights_scope"]["allowed_licenses"].append("kogl_3")
        r_kogl3 = _make_rights(spec_id="15157820", license_code="kogl_3", derivative_ok=True)
        self._assert_all_generators_deny("data.go.kr", r_kogl3, clearance_policy=p_source_only_kogl3, now=FIXED_NOW)

        # Non-dict tos_evidence when key is present must fail closed.
        for bad_tos in (None, "https://www.data.go.kr/tos", [], 123):
            p_bad_tos = _base_policy()
            p_bad_tos["sources"][0]["tos_evidence"] = bad_tos
            self._assert_all_generators_deny("data.go.kr", valid_rights, clearance_policy=p_bad_tos, now=FIXED_NOW)

        # Cache immutability: mutating load_source_legal_clearance() return value must not pollute cache.
        loaded_a = CLEARANCE.load_source_legal_clearance(POLICY_PATH)
        assert loaded_a is not None
        loaded_a["policy_version"] = "mutated-by-caller"
        loaded_a["sources"][0]["clearance_status"] = "unreviewed"
        loaded_b = CLEARANCE.load_source_legal_clearance(POLICY_PATH)
        assert loaded_b is not None
        self.assertEqual(loaded_b["policy_version"], CLEARANCE.EXPECTED_POLICY_VERSION)
        self.assertEqual(loaded_b["sources"][0]["clearance_status"], "cleared")
        self.assertEqual(
            CLEARANCE.classify_distribution_policy("data.go.kr", valid_rights, clearance_path=POLICY_PATH, now=FIXED_NOW),
            "hosted_pack_ok",
        )

        # (b) Provider/source spoofing fails closed in both directions, including compile_data_go_kr.
        spoofed_rights = _make_rights(spec_id="15084084", license_code="kogl_1", provider="data.go.kr")
        self._assert_all_generators_deny("ecos", spoofed_rights, clearance_policy=_base_policy(), now=FIXED_NOW)
        spoofed_kc = _make_rights(spec_id="15084084", license_code="kogl_1", provider="portal.koreaconnect.kr")
        self._assert_all_generators_deny("data.go.kr", spoofed_kc, clearance_policy=_base_policy(), now=FIXED_NOW)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            spoof_manifest = {
                "schema_version": "datapan.data-go-kr-operation-manifest.v1",
                "source_snapshot": {"path": "data/data-go-kr.registry.json", "bytes": 1, "sha256": "a" * 64},
                "operations": [
                    {
                        "operation_id": "op-prov-ecos",
                        "protocol": "REST",
                        "provenance": {
                            "provider": "ecos", "dataset_id": "2001",
                            "source_system": "data.go.kr",
                            "upstream_operation_key": "op1", "operation_name": "op1",
                        },
                        "transport": {"endpoint": "https://apis.data.go.kr/test/2001", "method": "GET"},
                        "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": []},
                    },
                    {
                        "operation_id": "op-meta-source-ecos",
                        "protocol": "REST",
                        "provenance": {
                            "provider": "data.go.kr", "dataset_id": "2002",
                            "source_system": "data.go.kr",
                            "upstream_operation_key": "op2", "operation_name": "op2",
                        },
                        "transport": {"endpoint": "https://apis.data.go.kr/test/2002", "method": "GET"},
                        "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": []},
                    },
                    {
                        "operation_id": "op-valid",
                        "protocol": "REST",
                        "provenance": {
                            "provider": "data.go.kr", "dataset_id": "2003",
                            "source_system": "data.go.kr",
                            "upstream_operation_key": "op3", "operation_name": "op3",
                        },
                        "transport": {"endpoint": "https://apis.data.go.kr/test/2003", "method": "GET"},
                        "requirements": {"auth_parameter_names": ["serviceKey"], "approval_parameter_names": []},
                    },
                ],
            }
            spoof_registry = [
                {"id": "2001", "title": "Spoofed op provenance", "provider": "data.go.kr"},
                {"id": "2002", "title": "Spoofed meta source_id", "provider": "data.go.kr", "source_id": "ecos"},
                {"id": "2003", "title": "Valid data.go.kr", "provider": "data.go.kr", "source_id": "data_go_kr"},
            ]
            for row, source in zip(spoof_registry, registry_rows(spoof_manifest), strict=True):
                row.update(source)
            spoof_rights = {
                "schema_version": "datapan.source-rights.v1",
                "entries": [
                    _make_rights(spec_id="2001", license_code="kogl_1"),
                    _make_rights(spec_id="2002", license_code="kogl_1"),
                    _make_rights(spec_id="2003", license_code="kogl_1"),
                ],
            }
            m_path = root / "manifest.json"
            r_path = root / "registry.json"
            sr_path = root / "rights.json"
            m_path.write_text(json.dumps(complete_manifest(spoof_manifest)), encoding="utf-8")
            r_path.write_text(json.dumps(spoof_registry), encoding="utf-8")
            bind_registry(m_path, r_path)
            write_rights(sr_path, json.dumps(snapshot(spoof_rights["entries"], FIXED_NOW.isoformat())), encoding="utf-8")

            def compile_sample():
                return UNIFIED_SPECS.compile_data_go_kr(
                    m_path, r_path, "2026-12-28T04:00:00Z", source_rights_path=sr_path, now=FIXED_NOW
                )

            with self.assertRaises(ValueError):
                compile_sample()
            spoof_registry[1]["source_id"] = "data_go_kr"
            r_path.write_text(json.dumps(spoof_registry))
            bind_registry(m_path, r_path)
            with self.assertRaises(ValueError):
                compile_sample()
            spoof_manifest["operations"][0]["provenance"]["provider"] = "data.go.kr"
            m_path.write_text(json.dumps(complete_manifest(spoof_manifest)))
            bind_registry(m_path, r_path)
            self.assertEqual([ds["distribution_policy"] for ds in compile_sample()["datasets"]],
                             ["hosted_pack_ok"] * 3)

        # (c) Paid or unknown is_free fails closed.
        for bad_free in (False, None):
            r_paid = _make_rights(spec_id="15084084", license_code="kogl_1", is_free=bad_free)
            self._assert_all_generators_deny(
                "data.go.kr", r_paid, clearance_policy=_base_policy(), now=FIXED_NOW,
                expected_catalog_policy="manual_review",
            )

        # (d) import_open_assembly produces 0 hosted_pack_ok even for CCL_NM="출처표시" (kogl_1).
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            asm_dir = root / "asm"
            asm_dir.mkdir()
            (asm_dir / "all_apis.json").write_text(
                json.dumps(
                    {
                        "OPENSRVAPI": [
                            {"head": []},
                            {
                                "row": [
                                    {
                                        "INF_ID": "O01TEST001",
                                        "INF_NM": "테스트 의안정보",
                                        "CCL_NM": "출처표시",
                                        "LOAD_DTTM": "2026-12-23",
                                    }
                                ]
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (asm_dir / "O01TEST001.json").write_text(
                json.dumps(
                    {
                        "endpoint": "TESTBILL",
                        "endpoint_url": "https://open.assembly.go.kr/portal/openapi/TESTBILL",
                        "request_params": [],
                        "response_fields": [],
                    }
                ),
                encoding="utf-8",
            )
            asm_spec = UNIFIED_SPECS.import_open_assembly(asm_dir, "2026-12-28T04:00:00Z", now=FIXED_NOW)
            self.assertEqual(asm_spec["datasets"][0]["rights"]["license_code"], "kogl_1")
            self.assertEqual(asm_spec["datasets"][0]["distribution_policy"], "byo_local_only")

            # (e) CLI --clearance flag across build-public-catalog-index.py and generate-dataset-resolvers.py
            reg_path = root / "registry.json"
            sr_path = root / "source-rights.json"
            m_path = root / "manifest.json"
            out_pub = root / "public-index.json"
            out_res = root / "resolvers"
            missing_clearance = root / "missing-clearance.json"

            reg_path.write_text(json.dumps(_sample_registry_for_ids(["15084084", "15157820"])), encoding="utf-8")
            m_path.write_text(json.dumps(_sample_manifest_for_ids(["15084084", "15157820"])), encoding="utf-8")
            bind_registry(m_path, reg_path)
            write_rights(sr_path,
                json.dumps(snapshot([
                    _make_rights(spec_id="15084084", license_code="kogl_1"),
                    _make_rights(spec_id="15157820", license_code="kogl_3", derivative_ok=False),
                ])),
                encoding="utf-8",
            )

            # With missing clearance file -> both CLI generators fail-closed for all datasets.
            self.assertEqual(
                PUBLIC_INDEX.main(
                    [
                        "--operation-manifest", str(m_path),
                        "--registry", str(reg_path),
                        "--source-rights", str(sr_path),
                        "--clearance", str(missing_clearance),
                        "--output", str(out_pub),
                    ]
                ),
                0,
            )
            pub_missing = json.loads(out_pub.read_text(encoding="utf-8"))
            self.assertEqual(pub_missing["summary"]["zone_b_hosted_eligible"], 0)
            self.assertEqual(pub_missing["summary"]["byo_local_only"], 2)

            self.assertEqual(
                RESOLVERS.main(
                    [
                        "--operation-manifest", str(m_path),
                        "--registry", str(reg_path),
                        "--source-rights", str(sr_path),
                        "--clearance", str(missing_clearance),
                        "--output-dir", str(out_res),
                        "--validate",
                    ]
                ),
                0,
            )
            res_missing_idx = json.loads((out_res / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(res_missing_idx["datasets"]["15084084"]["distribution_policy"], "byo_local_only")
            self.assertEqual(res_missing_idx["datasets"]["15157820"]["distribution_policy"], "byo_local_only")

    def _assert_all_generators_deny(
        self,
        source_or_provider: str,
        rights: dict[str, Any] | None,
        *,
        clearance_policy: dict[str, Any] | None,
        now: datetime,
        expected_catalog_policy: str = "byo_local_only",
    ) -> None:
        decision = CLEARANCE.evaluate_hosted_clearance(
            source_or_provider, rights, clearance_policy=clearance_policy, now=now
        )
        self.assertEqual(decision.distribution_policy, "byo_local_only")
        self.assertFalse(decision.hosted_eligible)
        self.assertEqual(
            RESOLVERS.classify_distribution_policy(
                source_or_provider, rights, clearance_policy=clearance_policy, now=now
            ),
            "byo_local_only",
        )
        self.assertEqual(
            UNIFIED_SPECS.classify_distribution_policy(
                source_or_provider, rights, clearance_policy=clearance_policy, now=now
            ),
            "byo_local_only",
        )
        policy, zones = PUBLIC_INDEX.derive_distribution_policy(
            rights, provider=source_or_provider, clearance_policy=clearance_policy, now=now
        )
        self.assertEqual(policy, expected_catalog_policy)
        self.assertEqual(zones, ["zone_a_byo"])


if __name__ == "__main__":
    unittest.main()
