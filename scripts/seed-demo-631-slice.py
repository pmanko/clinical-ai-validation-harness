#!/usr/bin/env python3
"""Deterministic extractor & fast seeder for the curated OpenMRS PR #631 demo slice.

Avoids the 10+ hour QueryStore full-corpus bootstrap caused by loading all 5,945 patients
(935,433 observations) from `demo-data-5945-2026-11-26`. Instead:
  1. `--extract`: exports ONLY the 5 curated #631 clinical-breadth patients (plus 1 linked
     newborn infant for mother-child relationship integrity) and their referenced `#631` drug
     formulations into `datasets/validation/demo_631_slice.json.gz`.
  2. `--apply` (default): loads that compact slice into an OpenMRS MariaDB container without
     touching the 3 canonical HIV research patients (`Aloice Mukangu`, `Zabella Halambe`,
     `Ellcky Minayo`), evicts OpenMRS's Hibernate L2 cache, and triggers synchronous
     per-patient QueryStore re-projection (`POST /ws/rest/v1/querystore/reindex` with
     `{"patient": "<uuid>"}`) in seconds.
  3. `--capture-charts`: refreshes committed judge chart fixtures (`datasets/validation/charts/`)
     for the slice patients through `med-agent-hub`'s `server.querystore_export`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
import time
from base64 import b64encode
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "datasets" / "validation" / "demo_631_slice.json.gz"
CHARTS_DIR = ROOT / "datasets" / "validation" / "charts"

UPSTREAM_RELEASE_TAG = "demo-data-5945-2026-11-26"
UPSTREAM_RELEASE_URL = (
    "https://github.com/openmrs/openmrs-module-chartsearchai/releases/tag/demo-data-5945-2026-11-26"
)
UPSTREAM_DUMP_SHA256 = "3d4e1e5b2b01c110251d93ccaef285aa5555de4fb216769cc34b192f7c7cb42d"

# Canonical HIV cohort — NEVER modified or overwritten by this slice seeder.
PROTECTED_CANONICAL_PATIENTS: dict[int, str] = {
    39: "dd5558ed-1691-11df-97a5-7038c432aabf",    # Aloice Mukangu
    2417: "dd75c020-1691-11df-97a5-7038c432aabf",  # Zabella Halambe
    5289: "dd8b9076-1691-11df-97a5-7038c432aabf",  # Ellcky Minayo
}
PROTECTED_CANONICAL_UUIDS = frozenset(PROTECTED_CANONICAL_PATIENTS.values())

SLICE_PATIENTS: list[dict[str, Any]] = [
    {
        "patient_id": 10688,
        "uuid": "ae9ad92d-2df1-566b-83c3-4ef4219fe347",
        "slug": "adhiambo-simiyu",
        "name": "Adhiambo Simiyu",
        "canvas_role": "antenatal care through term delivery (40+2w), anaemia in pregnancy, IPTp-SP, postnatal week-6 follow-up, linked infant",
    },
    {
        "patient_id": 10689,
        "uuid": "8ee8e008-430d-568d-a4e1-3f44b53a633e",
        "slug": "hassan-simiyu",
        "name": "Hassan Simiyu",
        "canvas_role": "linked newborn infant of Adhiambo Simiyu (born 2026-08-12), exclusive breastfeeding, WHO EPI immunizations & growth",
        "capture_chart": False,
    },
    {
        "patient_id": 5393,
        "uuid": "dd8c2a6e-1691-11df-97a5-7038c432aabf",
        "slug": "edda-kesho",
        "name": "Edda Kesho",
        "canvas_role": "cardiometabolic multimorbidity (HTN + T2DM + CKD + HIV), renal TDF-to-TAF switch, metformin/amlodipine/HCTZ, HbA1c & creatinine series",
    },
    {
        "patient_id": 2128,
        "uuid": "dd74bff5-1691-11df-97a5-7038c432aabf",
        "slug": "nevele-ngososei",
        "name": "Nevele Ngososei",
        "canvas_role": "HIV + active pulmonary TB co-infection, RHZE intensive-to-RH continuation transition, rifampicin-dolutegravir DDI supplemental DTG 50mg",
    },
    {
        "patient_id": 3719,
        "uuid": "dd808ed9-1691-11df-97a5-7038c432aabf",
        "slug": "jecynter-otwane",
        "name": "Jecynter Otwane",
        "canvas_role": "depression on fluoxetine, peripheral neuropathy, HTN, sulfonamide drug allergy, resolved allergic dermatitis, stopped cotrimoxazole & TPT, PHQ-9 series",
    },
    {
        "patient_id": 683,
        "uuid": "dd661f3d-1691-11df-97a5-7038c432aabf",
        "slug": "godwil-kogo",
        "name": "Godwil Kogo",
        "canvas_role": "chronic asthma on salbutamol inhaler + HIV on TLD, five resolved acute illnesses (INACTIVE), 35 stopped historical orders, low-level viremia blip",
    },
]

SLICE_IDS = tuple(p["patient_id"] for p in SLICE_PATIENTS)
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

USER_AUDIT_COLS = ("creator", "changed_by", "voided_by", "retired_by")


def _assert_canonical_untouched(patient_ids: tuple[int, ...], uuids: list[str]) -> None:
    overlap_ids = set(patient_ids) & set(PROTECTED_CANONICAL_PATIENTS)
    overlap_uuids = set(uuids) & PROTECTED_CANONICAL_UUIDS
    if overlap_ids or overlap_uuids:
        raise RuntimeError(
            f"Refusing to touch protected canonical HIV patients: ids={overlap_ids}, uuids={overlap_uuids}"
        )


def _mariadb_json_rows(container: str, db: str, table: str, where_sql: str, order_by: str) -> list[dict[str, Any]]:
    py_inside = (
        "import subprocess, sys, json\n"
        "cols_out = subprocess.check_output([\n"
        "  'mariadb', '-uroot', f'-p{sys.argv[1]}', '-N', '-B', '-e',\n"
        f"  \"SELECT column_name, data_type FROM information_schema.columns WHERE table_schema='{db}' AND table_name='{table}' ORDER BY ordinal_position\"\n"
        "], text=True)\n"
        "cols = [line.split('\\t') for line in cols_out.strip().splitlines() if line.strip()]\n"
        "exprs = [f'HEX(`{c}`) AS `{c}`' if dt in ('bit',) else f'`{c}`' for c, dt in cols]\n"
        f"q = 'SELECT ' + ', '.join(exprs) + ' FROM `{table}` WHERE {where_sql} ORDER BY {order_by}'\n"
    )
    # Simpler: query via mariadb --batch --raw with JSON_OBJECT! MariaDB 10.11 supports JSON_OBJECT natively!
    col_out = subprocess.check_output(
        [
            "docker",
            "exec",
            container,
            "sh",
            "-c",
            f'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD" -N -B -e '
            f'"SELECT column_name, data_type FROM information_schema.columns '
            f"WHERE table_schema='{db}' AND table_name='{table}' ORDER BY ordinal_position;\"",
        ],
        text=True,
    )
    cols = [line.split("\t") for line in col_out.strip().splitlines() if line.strip()]
    kv_parts: list[str] = []
    bool_cols: set[str] = set()
    int_cols: set[str] = set()
    float_cols: set[str] = set()
    for cname, dtype in cols:
        dt = dtype.lower()
        if dt in ("bit",):
            kv_parts.append(f"'{cname}', CAST(`{cname}` AS UNSIGNED)")
            bool_cols.add(cname)
        elif dt in ("tinyint", "smallint", "mediumint", "int", "bigint"):
            kv_parts.append(f"'{cname}', `{cname}`")
            int_cols.add(cname)
        elif dt in ("double", "float", "decimal"):
            kv_parts.append(f"'{cname}', `{cname}`")
            float_cols.add(cname)
        else:
            kv_parts.append(f"'{cname}', `{cname}`")
    sql = f"SELECT JSON_OBJECT({', '.join(kv_parts)}) FROM `{table}` WHERE {where_sql} ORDER BY {order_by};"
    raw = subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            container,
            "sh",
            "-c",
            f'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4 -N -B "{db}"',
        ],
        input=sql,
        text=True,
    )
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        for c in bool_cols:
            if obj.get(c) is not None:
                obj[c] = int(obj[c])
        for c in int_cols:
            if obj.get(c) is not None:
                obj[c] = int(obj[c])
        for c in float_cols:
            if obj.get(c) is not None:
                obj[c] = float(obj[c])
        rows.append(obj)
    return rows


def extract_slice(container: str, source_db: str, output_path: Path) -> dict[str, Any]:
    pids_csv = ",".join(str(x) for x in SLICE_IDS)
    _assert_canonical_untouched(SLICE_IDS, [p["uuid"] for p in SLICE_PATIENTS])

    tables: dict[str, list[dict[str, Any]]] = {
        "person": _mariadb_json_rows(container, source_db, "person", f"person_id IN ({pids_csv})", "person_id"),
        "person_name": _mariadb_json_rows(container, source_db, "person_name", f"person_id IN ({pids_csv})", "person_name_id"),
        "person_address": _mariadb_json_rows(container, source_db, "person_address", f"person_id IN ({pids_csv})", "person_address_id"),
        "patient": _mariadb_json_rows(container, source_db, "patient", f"patient_id IN ({pids_csv})", "patient_id"),
        "patient_identifier": _mariadb_json_rows(container, source_db, "patient_identifier", f"patient_id IN ({pids_csv})", "patient_identifier_id"),
        "relationship": _mariadb_json_rows(
            container,
            source_db,
            "relationship",
            f"person_a IN ({pids_csv}) AND person_b IN ({pids_csv})",
            "relationship_id",
        ),
        "visit": _mariadb_json_rows(container, source_db, "visit", f"patient_id IN ({pids_csv})", "visit_id"),
        "encounter": _mariadb_json_rows(container, source_db, "encounter", f"patient_id IN ({pids_csv})", "encounter_id"),
        "encounter_provider": _mariadb_json_rows(
            container,
            source_db,
            "encounter_provider",
            f"encounter_id IN (SELECT encounter_id FROM encounter WHERE patient_id IN ({pids_csv}))",
            "encounter_provider_id",
        ),
        "obs": _mariadb_json_rows(container, source_db, "obs", f"person_id IN ({pids_csv})", "obs_id"),
        "orders": _mariadb_json_rows(container, source_db, "orders", f"patient_id IN ({pids_csv})", "order_id"),
        "drug_order": _mariadb_json_rows(
            container,
            source_db,
            "drug_order",
            f"order_id IN (SELECT order_id FROM orders WHERE patient_id IN ({pids_csv}))",
            "order_id",
        ),
        "test_order": _mariadb_json_rows(
            container,
            source_db,
            "test_order",
            f"order_id IN (SELECT order_id FROM orders WHERE patient_id IN ({pids_csv}))",
            "order_id",
        ),
        "conditions": _mariadb_json_rows(container, source_db, "conditions", f"patient_id IN ({pids_csv})", "condition_id"),
        "allergy": _mariadb_json_rows(container, source_db, "allergy", f"patient_id IN ({pids_csv})", "allergy_id"),
        "patient_program": _mariadb_json_rows(container, source_db, "patient_program", f"patient_id IN ({pids_csv})", "patient_program_id"),
    }

    referenced_drug_ids = sorted(
        {
            int(r["drug_inventory_id"])
            for r in tables["drug_order"]
            if r.get("drug_inventory_id") is not None
        }
        | {
            int(r["value_drug"])
            for r in tables["obs"]
            if r.get("value_drug") is not None
        }
    )
    drug_where = (
        f"drug_id >= 306000 OR drug_id IN ({','.join(str(d) for d in referenced_drug_ids)})"
        if referenced_drug_ids
        else "drug_id >= 306000"
    )
    drugs = _mariadb_json_rows(container, source_db, "drug", drug_where, "drug_id")
    programs = _mariadb_json_rows(container, source_db, "program", "1=1", "program_id")
    providers = _mariadb_json_rows(container, source_db, "provider", "1=1", "provider_id")

    payload = {
        "schema_version": "openmrs_demo_631_slice.v1",
        "upstream_release_tag": UPSTREAM_RELEASE_TAG,
        "upstream_release_url": UPSTREAM_RELEASE_URL,
        "upstream_dump_sha256": UPSTREAM_DUMP_SHA256,
        "reference_date": "2026-11-26",
        "patients": SLICE_PATIENTS,
        "metadata": {
            "drugs": drugs,
            "programs": [
                {
                    "program_id": p["program_id"],
                    "uuid": p["uuid"],
                    "concept_id": p["concept_id"],
                    "name": p["name"],
                }
                for p in programs
            ],
            "providers": [
                {
                    "provider_id": p["provider_id"],
                    "uuid": p["uuid"],
                    "identifier": p.get("identifier"),
                    "name": p.get("name"),
                }
                for p in providers
            ],
        },
        "tables": tables,
        "row_counts": {k: len(v) for k, v in tables.items()},
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(output_path, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return payload


def load_slice_fixture(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("schema_version") != "openmrs_demo_631_slice.v1":
        raise ValueError(f"Unsupported slice schema in {path}: {data.get('schema_version')!r}")
    patients = data.get("patients") or []
    _assert_canonical_untouched(
        tuple(int(p["patient_id"]) for p in patients),
        [str(p["uuid"]) for p in patients],
    )
    return data


def _sql_lit(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    text = str(val)
    escaped = (
        text.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\0", "")
    )
    return f"'{escaped}'"


def _insert_sql(table: str, rows: list[dict[str, Any]], *, ignore: bool = False) -> str:
    if not rows:
        return ""
    cols = list(rows[0].keys())
    col_sql = ", ".join(f"`{c}`" for c in cols)
    verb = "INSERT IGNORE INTO" if ignore else "INSERT INTO"
    values_lines = [
        "(" + ", ".join(_sql_lit(r.get(c)) for c in cols) + ")"
        for r in rows
    ]
    return f"{verb} `{table}` ({col_sql}) VALUES\n  " + ",\n  ".join(values_lines) + ";\n"


def _normalize_audit_users(row: dict[str, Any], valid_user_ids: set[int]) -> dict[str, Any]:
    out = dict(row)
    if out.get("creator") is not None and int(out["creator"]) not in valid_user_ids:
        out["creator"] = 1
    for col in ("changed_by", "voided_by", "retired_by"):
        if col in out and out.get(col) is not None and int(out[col]) not in valid_user_ids:
            out[col] = 1
    return out


def _query_target_state(container: str, db: str) -> dict[str, Any]:
    sql = """
    SELECT JSON_OBJECT(
      'users', (SELECT JSON_ARRAYAGG(user_id) FROM users),
      'programs', (SELECT JSON_ARRAYAGG(JSON_OBJECT('program_id', program_id, 'uuid', uuid, 'concept_id', concept_id)) FROM program),
      'providers', (SELECT JSON_ARRAYAGG(JSON_OBJECT('provider_id', provider_id, 'uuid', uuid, 'identifier', identifier)) FROM provider),
      'drugs', (SELECT JSON_ARRAYAGG(JSON_OBJECT('drug_id', drug_id, 'uuid', uuid)) FROM drug WHERE drug_id >= 306000),
      'max_ids', JSON_OBJECT(
        'person_name', COALESCE((SELECT MAX(person_name_id) FROM person_name), 0),
        'person_address', COALESCE((SELECT MAX(person_address_id) FROM person_address), 0),
        'patient_identifier', COALESCE((SELECT MAX(patient_identifier_id) FROM patient_identifier), 0),
        'relationship', COALESCE((SELECT MAX(relationship_id) FROM relationship), 0),
        'visit', COALESCE((SELECT MAX(visit_id) FROM visit), 0),
        'encounter', COALESCE((SELECT MAX(encounter_id) FROM encounter), 0),
        'encounter_provider', COALESCE((SELECT MAX(encounter_provider_id) FROM encounter_provider), 0),
        'obs', COALESCE((SELECT MAX(obs_id) FROM obs), 0),
        'orders', COALESCE((SELECT MAX(order_id) FROM orders), 0),
        'conditions', COALESCE((SELECT MAX(condition_id) FROM conditions), 0),
        'allergy', COALESCE((SELECT MAX(allergy_id) FROM allergy), 0),
        'patient_program', COALESCE((SELECT MAX(patient_program_id) FROM patient_program), 0)
      ),
      'canonical_check', (SELECT JSON_ARRAYAGG(JSON_OBJECT('person_id', person_id, 'uuid', uuid)) FROM person WHERE person_id IN (39, 2417, 5289))
    );
    """
    out = subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            container,
            "sh",
            "-c",
            f'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4 -N -B "{db}"',
        ],
        input=sql,
        text=True,
    ).strip()
    return json.loads(out)


def apply_slice_to_db(data: dict[str, Any], *, container: str, db: str) -> dict[str, int]:
    patients = data["patients"]
    pids = tuple(int(p["patient_id"]) for p in patients)
    _assert_canonical_untouched(pids, [str(p["uuid"]) for p in patients])

    target = _query_target_state(container, db)
    valid_users = {int(u) for u in (target.get("users") or [1])}
    prog_by_uuid = {p["uuid"]: int(p["program_id"]) for p in (target.get("programs") or []) if p.get("uuid")}
    prog_by_concept = {int(p["concept_id"]): int(p["program_id"]) for p in (target.get("programs") or []) if p.get("concept_id") is not None}
    src_prog_map: dict[int, int] = {}
    for sp in data["metadata"]["programs"]:
        sid = int(sp["program_id"])
        if sp["uuid"] in prog_by_uuid:
            src_prog_map[sid] = prog_by_uuid[sp["uuid"]]
        elif int(sp["concept_id"]) in prog_by_concept:
            src_prog_map[sid] = prog_by_concept[int(sp["concept_id"])]

    prov_by_uuid = {p["uuid"]: int(p["provider_id"]) for p in (target.get("providers") or []) if p.get("uuid")}
    fallback_provider_id = 6 if any(int(p["provider_id"]) == 6 for p in (target.get("providers") or [])) else 1
    src_prov_map: dict[int, int] = {}
    for sp in data["metadata"]["providers"]:
        sid = int(sp["provider_id"])
        src_prov_map[sid] = prov_by_uuid.get(sp["uuid"], fallback_provider_id)

    max_ids: dict[str, int] = {k: int(v) + 1000 for k, v in target["max_ids"].items()}
    tables = data["tables"]

    # Build remapped rows with collision-free surrogate PKs while keeping every UUID & person_id exact.
    drugs = [_normalize_audit_users(r, valid_users) for r in data["metadata"]["drugs"]]
    person_rows = [_normalize_audit_users(r, valid_users) for r in tables["person"]]
    patient_rows = [_normalize_audit_users(r, valid_users) for r in tables["patient"]]

    person_name_rows = []
    for idx, r in enumerate(tables["person_name"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["person_name_id"] = max_ids["person_name"] + idx
        person_name_rows.append(nr)

    person_address_rows = []
    for idx, r in enumerate(tables["person_address"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["person_address_id"] = max_ids["person_address"] + idx
        person_address_rows.append(nr)

    patient_id_rows = []
    for idx, r in enumerate(tables["patient_identifier"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["patient_identifier_id"] = max_ids["patient_identifier"] + idx
        patient_id_rows.append(nr)

    rel_rows = []
    for idx, r in enumerate(tables["relationship"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["relationship_id"] = max_ids["relationship"] + idx
        rel_rows.append(nr)

    visit_map: dict[int, int] = {}
    visit_rows = []
    for idx, r in enumerate(tables["visit"], start=1):
        old_id = int(r["visit_id"])
        new_id = max_ids["visit"] + idx
        visit_map[old_id] = new_id
        nr = _normalize_audit_users(r, valid_users)
        nr["visit_id"] = new_id
        visit_rows.append(nr)

    enc_map: dict[int, int] = {}
    enc_rows = []
    for idx, r in enumerate(tables["encounter"], start=1):
        old_id = int(r["encounter_id"])
        new_id = max_ids["encounter"] + idx
        enc_map[old_id] = new_id
        nr = _normalize_audit_users(r, valid_users)
        nr["encounter_id"] = new_id
        if nr.get("visit_id") is not None:
            nr["visit_id"] = visit_map[int(nr["visit_id"])]
        enc_rows.append(nr)

    enc_prov_rows = []
    for idx, r in enumerate(tables["encounter_provider"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["encounter_provider_id"] = max_ids["encounter_provider"] + idx
        nr["encounter_id"] = enc_map[int(nr["encounter_id"])]
        nr["provider_id"] = src_prov_map.get(int(nr["provider_id"]), fallback_provider_id)
        enc_prov_rows.append(nr)

    order_map: dict[int, int] = {}
    order_rows = []
    for idx, r in enumerate(tables["orders"], start=1):
        old_id = int(r["order_id"])
        new_id = max_ids["orders"] + idx
        order_map[old_id] = new_id
        nr = _normalize_audit_users(r, valid_users)
        nr["order_id"] = new_id
        nr["encounter_id"] = enc_map[int(nr["encounter_id"])]
        nr["orderer"] = src_prov_map.get(int(nr["orderer"]), fallback_provider_id)
        if nr.get("previous_order_id") is not None:
            nr["previous_order_id"] = order_map.get(int(nr["previous_order_id"]))
        order_rows.append(nr)

    drug_order_rows = []
    for r in tables["drug_order"]:
        nr = dict(r)
        nr["order_id"] = order_map[int(nr["order_id"])]
        drug_order_rows.append(nr)

    test_order_rows = []
    for r in tables["test_order"]:
        nr = dict(r)
        nr["order_id"] = order_map[int(nr["order_id"])]
        test_order_rows.append(nr)

    # Order obs so group parents precede children, then remap obs_group_id and encounter_id.
    obs_sorted = sorted(tables["obs"], key=lambda r: (r.get("obs_group_id") is not None, int(r["obs_id"])))
    obs_map: dict[int, int] = {}
    obs_rows = []
    for idx, r in enumerate(obs_sorted, start=1):
        old_id = int(r["obs_id"])
        new_id = max_ids["obs"] + idx
        obs_map[old_id] = new_id
        nr = _normalize_audit_users(r, valid_users)
        nr["obs_id"] = new_id
        if nr.get("encounter_id") is not None:
            nr["encounter_id"] = enc_map[int(nr["encounter_id"])]
        if nr.get("order_id") is not None:
            nr["order_id"] = order_map.get(int(nr["order_id"]))
        if nr.get("obs_group_id") is not None:
            nr["obs_group_id"] = obs_map[int(nr["obs_group_id"])]
        obs_rows.append(nr)

    cond_rows = []
    for idx, r in enumerate(tables["conditions"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["condition_id"] = max_ids["conditions"] + idx
        if nr.get("encounter_id") is not None:
            nr["encounter_id"] = enc_map.get(int(nr["encounter_id"]))
        cond_rows.append(nr)

    allergy_rows = []
    for idx, r in enumerate(tables["allergy"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["allergy_id"] = max_ids["allergy"] + idx
        if nr.get("encounter_id") is not None:
            nr["encounter_id"] = enc_map.get(int(nr["encounter_id"]))
        allergy_rows.append(nr)

    pp_rows = []
    for idx, r in enumerate(tables["patient_program"], start=1):
        nr = _normalize_audit_users(r, valid_users)
        nr["patient_program_id"] = max_ids["patient_program"] + idx
        nr["program_id"] = src_prog_map[int(nr["program_id"])]
        pp_rows.append(nr)

    pids_csv = ",".join(str(p) for p in pids)
    sql_parts = [
        "SET FOREIGN_KEY_CHECKS = 0;\n",
        "START TRANSACTION;\n",
        _insert_sql("drug", drugs, ignore=True),
        # Cleanly remove any prior records ONLY for the 6 slice patient IDs
        f"DELETE ar FROM allergy_reaction ar JOIN allergy a ON ar.allergy_id = a.allergy_id WHERE a.patient_id IN ({pids_csv});\n",
        f"DELETE FROM allergy WHERE patient_id IN ({pids_csv});\n",
        f"DELETE ps FROM patient_state ps JOIN patient_program pp ON ps.patient_program_id = pp.patient_program_id WHERE pp.patient_id IN ({pids_csv});\n",
        f"DELETE FROM patient_program WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM medication_dispense WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM encounter_diagnosis WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM conditions WHERE patient_id IN ({pids_csv});\n",
        f"DELETE d FROM drug_order d JOIN orders o ON d.order_id = o.order_id WHERE o.patient_id IN ({pids_csv});\n",
        f"DELETE t FROM test_order t JOIN orders o ON t.order_id = o.order_id WHERE o.patient_id IN ({pids_csv});\n",
        f"DELETE r FROM referral_order r JOIN orders o ON r.order_id = o.order_id WHERE o.patient_id IN ({pids_csv});\n",
        f"DELETE FROM orders WHERE patient_id IN ({pids_csv});\n",
        f"UPDATE obs SET obs_group_id = NULL WHERE person_id IN ({pids_csv});\n",
        f"DELETE FROM obs WHERE person_id IN ({pids_csv});\n",
        f"DELETE ep FROM encounter_provider ep JOIN encounter e ON ep.encounter_id = e.encounter_id WHERE e.patient_id IN ({pids_csv});\n",
        f"DELETE FROM encounter WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM visit WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM relationship WHERE person_a IN ({pids_csv}) OR person_b IN ({pids_csv});\n",
        f"DELETE FROM patient_identifier WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM patient WHERE patient_id IN ({pids_csv});\n",
        f"DELETE FROM person_attribute WHERE person_id IN ({pids_csv});\n",
        f"DELETE FROM person_address WHERE person_id IN ({pids_csv});\n",
        f"DELETE FROM person_name WHERE person_id IN ({pids_csv});\n",
        f"DELETE FROM person WHERE person_id IN ({pids_csv});\n",
        # Insert the #631 slice rows
        _insert_sql("person", person_rows),
        _insert_sql("person_name", person_name_rows),
        _insert_sql("person_address", person_address_rows),
        _insert_sql("patient", patient_rows),
        _insert_sql("patient_identifier", patient_id_rows),
        _insert_sql("relationship", rel_rows),
        _insert_sql("visit", visit_rows),
        _insert_sql("encounter", enc_rows),
        _insert_sql("encounter_provider", enc_prov_rows),
        _insert_sql("orders", order_rows),
        _insert_sql("drug_order", drug_order_rows),
        _insert_sql("test_order", test_order_rows),
        _insert_sql("obs", obs_rows),
        _insert_sql("conditions", cond_rows),
        _insert_sql("allergy", allergy_rows),
        _insert_sql("patient_program", pp_rows),
        "COMMIT;\n",
        "SET FOREIGN_KEY_CHECKS = 1;\n",
    ]
    full_sql = "".join(sql_parts)
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container,
            "sh",
            "-c",
            f'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4 "{db}"',
        ],
        input=full_sql,
        text=True,
        check=True,
    )

    after = _query_target_state(container, db)
    if after.get("canonical_check") != target.get("canonical_check"):
        raise RuntimeError("Canonical HIV patient person records unexpectedly changed!")

    return {
        "patients": len(patient_rows),
        "encounters": len(enc_rows),
        "obs": len(obs_rows),
        "orders": len(order_rows),
        "conditions": len(cond_rows),
    }


def _openmrs_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    user: str,
    password: str,
    timeout: float = 120.0,
) -> tuple[int, dict[str, Any]]:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    auth = "Basic " + b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    headers = {"Authorization": auth}
    raw_data = None
    if body is not None:
        raw_data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw_data, method=method, headers=headers)
    try:
        with NO_PROXY.open(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text.strip() else {})
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"{method} {url} failed [{exc.code}]: {err_body}") from None


def _parse_audit_epoch_ms(val: Any) -> int | None:
    if not val:
        return None
    text = str(val).strip().replace(" ", "T")
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _expected_slice_versions_ms(data: dict[str, Any]) -> dict[str, int]:
    versions: dict[str, int] = {}
    for table_name in (
        "person",
        "visit",
        "encounter",
        "obs",
        "orders",
        "conditions",
        "allergy",
        "patient_program",
    ):
        for row in data["tables"].get(table_name, []):
            uuid = row.get("uuid")
            if not uuid:
                continue
            ts = _parse_audit_epoch_ms(row.get("date_changed") or row.get("date_created"))
            if ts is not None:
                versions[str(uuid)] = ts
    return versions


def _expunge_es_patient_tombstones(
    es_container: str | None,
    patient_uuids: list[str],
    expected_versions: dict[str, int],
) -> None:
    """Clean only orphan or higher-version pre-#631 ES docs for `patient_uuids`.

    Once the #631 slice is projected, every document's stored ES `_version` equals its
    deterministic #631 `last_modified` epoch-ms, so QueryStore's `version_type=external_gte`
    upserts (`version >= stored_version`) succeed idempotently with zero deletes.
    Only when migrating off an older dump (e.g. `5284` stamped `2026-06-01`) or cleaning
    orphan UUIDs do we delete stale docs and prune ES tombstones under `gc_deletes=0s`.
    """
    if not es_container:
        return
    check = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", es_container],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0 or check.stdout.strip() != "true":
        return

    search_body = json.dumps(
        {
            "size": 10000,
            "version": True,
            "_source": False,
            "query": {"terms": {"patient_uuid": patient_uuids}},
        }
    )
    proc = subprocess.run(
        [
            "docker",
            "exec",
            es_container,
            "curl",
            "-fsS",
            "-H",
            "Content-Type: application/json",
            "-X",
            "POST",
            "http://localhost:9200/querystore_*/_search",
            "-d",
            search_body,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return
    hits = (json.loads(proc.stdout).get("hits") or {}).get("hits") or []
    stale_by_index: dict[str, list[str]] = {}
    for hit in hits:
        doc_id = str(hit.get("_id") or "")
        idx = str(hit.get("_index") or "")
        ver = hit.get("_version")
        exp_ver = expected_versions.get(doc_id)
        if exp_ver is None or (isinstance(ver, int) and ver > exp_ver + 86_400_000):
            stale_by_index.setdefault(idx, []).append(doc_id)

    if not stale_by_index:
        return

    indices_csv = ",".join(sorted(stale_by_index))
    subprocess.run(
        [
            "docker",
            "exec",
            es_container,
            "curl",
            "-fsS",
            "-H",
            "Content-Type: application/json",
            "-X",
            "PUT",
            f"http://localhost:9200/{indices_csv}/_settings",
            "-d",
            '{"index":{"gc_deletes":"0s"}}',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        for idx, ids in sorted(stale_by_index.items()):
            del_q = json.dumps({"query": {"ids": {"values": ids}}})
            subprocess.run(
                [
                    "docker",
                    "exec",
                    es_container,
                    "curl",
                    "-fsS",
                    "-H",
                    "Content-Type: application/json",
                    "-X",
                    "POST",
                    f"http://localhost:9200/{idx}/_delete_by_query?refresh=true&conflicts=proceed",
                    "-d",
                    del_q,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        time.sleep(0.3)
        subprocess.run(
            [
                "docker",
                "exec",
                es_container,
                "curl",
                "-fsS",
                "-X",
                "POST",
                f"http://localhost:9200/{indices_csv}/_refresh",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        small_indices = [i for i in sorted(stale_by_index) if i != "querystore_obs"]
        if small_indices:
            small_csv = ",".join(small_indices)
            subprocess.run(
                [
                    "docker",
                    "exec",
                    es_container,
                    "curl",
                    "-fsS",
                    "-H",
                    "Content-Type: application/json",
                    "-X",
                    "PUT",
                    f"http://localhost:9200/{small_csv}/_settings",
                    "-d",
                    '{"index":{"merge.policy.expunge_deletes_allowed":0.0}}',
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                [
                    "docker",
                    "exec",
                    es_container,
                    "curl",
                    "-fsS",
                    "-X",
                    "POST",
                    f"http://localhost:9200/{small_csv}/_forcemerge?only_expunge_deletes=true",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
    finally:
        subprocess.run(
            [
                "docker",
                "exec",
                es_container,
                "curl",
                "-fsS",
                "-H",
                "Content-Type: application/json",
                "-X",
                "PUT",
                f"http://localhost:9200/{indices_csv}/_settings",
                "-d",
                '{"index":{"gc_deletes":"60s","merge.policy.expunge_deletes_allowed":10.0}}',
            ],
            capture_output=True,
            text=True,
            check=False,
        )


def reindex_slice_patients(
    data: dict[str, Any],
    *,
    openmrs_url: str,
    user: str,
    password: str,
    es_container: str | None = None,
) -> dict[str, int]:
    # Evict OpenMRS Hibernate L2 cache so newly seeded MariaDB rows are visible immediately.
    _openmrs_request(
        openmrs_url,
        "ws/rest/v1/cleardbcache",
        method="POST",
        user=user,
        password=password,
    )
    _expunge_es_patient_tombstones(
        es_container,
        [str(p["uuid"]) for p in data["patients"]],
        _expected_slice_versions_ms(data),
    )
    indexed: dict[str, int] = {}
    for p in data["patients"]:
        uuid = p["uuid"]
        status, resp = _openmrs_request(
            openmrs_url,
            "ws/rest/v1/querystore/reindex",
            method="POST",
            body={"patient": uuid},
            user=user,
            password=password,
            timeout=180.0,
        )
        if status != 200:
            raise RuntimeError(f"Per-patient reindex returned HTTP {status} for {uuid}: {resp}")
        indexed[uuid] = int(resp.get("documentsIndexed") or 0)
    return indexed


def capture_slice_charts(
    data: dict[str, Any],
    *,
    hub_container: str,
    charts_dir: Path = CHARTS_DIR,
) -> list[Path]:
    target_patients = [p for p in data["patients"] if p.get("capture_chart", True)]
    cmd = ["docker", "exec", hub_container, "python", "-m", "server.querystore_export"]
    for p in target_patients:
        cmd += ["--patient", p["uuid"]]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    ledgers = {
        row["patient"]: row
        for line in proc.stdout.splitlines()
        if line.strip()
        for row in [json.loads(line)]
    }

    person_by_id = {int(r["person_id"]): r for r in data["tables"]["person"]}
    id_by_pid = {int(r["patient_id"]): r["identifier"] for r in data["tables"]["patient_identifier"]}
    captured_at = datetime.now(timezone.utc).isoformat()
    written: list[Path] = []
    charts_dir.mkdir(parents=True, exist_ok=True)
    for p in target_patients:
        pid = int(p["patient_id"])
        uuid = p["uuid"]
        ledger = ledgers.get(uuid)
        if not ledger or not ledger.get("mappings"):
            raise RuntimeError(f"No QueryStore records exported from {hub_container} for {uuid}")
        mappings = ledger["mappings"]
        valid_uuids = sorted({m["resourceUuid"] for m in mappings if m.get("resourceUuid")})
        pr = person_by_id[pid]
        fixture = {
            "patient": {
                "slug": p["slug"],
                "patient_id": pid,
                "uuid": uuid,
                "name": p["name"],
                "gender": pr.get("gender"),
                "birthdate": str(pr.get("birthdate") or "")[:10],
                "identifier": id_by_pid.get(pid, ""),
                "cohort": "demo-data-5945-2026-11-26",
                "canvas_role": p["canvas_role"],
            },
            "provenance": {
                "source": "Querystore patientrecord read and rendered by med-agent-hub server.querystore_export",
                "captured_at": captured_at,
                "med_agent_hub_commit": ledger.get("hub_revision") or "",
                "querystore_snapshot_id": ledger.get("snapshot_id") or "",
                "upstream_release_tag": UPSTREAM_RELEASE_TAG,
                "upstream_dump_sha256": UPSTREAM_DUMP_SHA256,
                "resource_types": dict(
                    sorted(Counter(m["resourceType"] for m in mappings).items())
                ),
                "note": (
                    "Closed-context scoring fixture for the curated PR #631 demo slice, captured "
                    "through med-agent-hub's own QueryStore client and chart serializer."
                ),
            },
            "n_records": len(mappings),
            "n_valid_uuids": len(valid_uuids),
            "chart_snapshot": ledger["chart_snapshot"],
            "mappings": mappings,
            "valid_uuids": valid_uuids,
        }
        out_path = charts_dir / f"{p['slug']}.json"
        out_path.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")
        written.append(out_path)
    return written


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE, help="Path to demo_631_slice.json.gz")
    p.add_argument("--extract", action="store_true", help="Extract the slice fixture from --source-db")
    p.add_argument("--source-db", default="demo_5945_scratch", help="Scratch schema holding the #631 dump")
    p.add_argument("--apply", action="store_true", help="Seed the slice into --db-container/--db-name")
    p.add_argument("--db-container", default=os.environ.get("DB_CONTAINER", "emr-3-ai-hub-db-1"))
    p.add_argument("--db-name", default=os.environ.get("OMRS_DB_NAME", "openmrs"))
    p.add_argument(
        "--es-container",
        default=os.environ.get("QUERYSTORE_ES_CONTAINER"),
        help="Optional Elasticsearch container to expunge delete tombstones before reindex",
    )
    p.add_argument(
        "--openmrs-url",
        default=os.environ.get("CHARTSEARCH_BASE_URL", "http://localhost:8889/openmrs"),
    )
    p.add_argument("--user", default=os.environ.get("CHARTSEARCH_ADMIN_USER", "admin"))
    p.add_argument("--password", default=os.environ.get("CHARTSEARCH_ADMIN_PASSWORD", "Admin123"))
    p.add_argument("--skip-reindex", action="store_true", help="Seed MariaDB only without calling OpenMRS REST")
    p.add_argument("--capture-charts", action="store_true", help="Refresh charts/*.json via --hub-container")
    p.add_argument(
        "--hub-container",
        default=os.environ.get("MED_AGENT_HUB_CONTAINER", "emr-3-ai-hub-med-agent-hub-1"),
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    t0 = time.monotonic()
    if args.extract:
        data = extract_slice(args.db_container, args.source_db, args.fixture)
        size_kb = args.fixture.stat().st_size / 1024.0
        print(
            f"Extracted {len(data['patients'])} #631 slice patients -> {args.fixture} "
            f"({size_kb:.1f} KiB, {sum(data['row_counts'].values())} total rows)"
        )
        if not args.apply and not args.capture_charts:
            return 0

    data = load_slice_fixture(args.fixture)
    if args.apply or (not args.extract and not args.capture_charts):
        counts = apply_slice_to_db(data, container=args.db_container, db=args.db_name)
        print(
            f"Seeded #631 slice into {args.db_container}:{args.db_name}: "
            + ", ".join(f"{k}={v}" for k, v in counts.items())
        )
        if not args.skip_reindex:
            es_container = args.es_container or (
                "emr-3-ai-hub-elasticsearch-1"
                if "emr-3-ai-hub" in args.db_container
                else "harness-querystore-es"
            )
            indexed = reindex_slice_patients(
                data,
                openmrs_url=args.openmrs_url,
                user=args.user,
                password=args.password,
                es_container=es_container,
            )
            for p in data["patients"]:
                print(f"  reindexed {p['name']} ({p['uuid']}): {indexed[p['uuid']]} QueryStore docs")

    if args.capture_charts:
        written = capture_slice_charts(data, hub_container=args.hub_container)
        for path in written:
            print(f"  captured chart fixture -> {path}")

    print(f"Completed in {time.monotonic() - t0:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
