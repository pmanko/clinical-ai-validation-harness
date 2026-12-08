from __future__ import annotations

from dataclasses import dataclass, field

from clinical_eval_core.metadata import (
    RunManifest,
    append_event,
    copy_target_provenance,
    utc_now_iso,
    write_manifest,
)

__all__ = [
    "MaterializedOutput",
    "OclCollectionVersion",
    "ReviewerSignoff",
    "RunManifest",
    "RunManifest002Extensions",
    "append_event",
    "copy_target_provenance",
    "merge_002_extensions",
    "utc_now_iso",
    "write_manifest",
]


@dataclass
class OclCollectionVersion:
    collection: str
    version: str
    snapshot_path: str
    checksum: str


@dataclass
class ReviewerSignoff:
    document_path: str
    document_checksum: str
    signer: str
    signed_at: str


@dataclass
class MaterializedOutput:
    """One materialized target table — row count + content checksum."""

    table_name: str
    row_count: int
    content_checksum: str
    checksum_method: str = "sha256_of_canonical_dump"


@dataclass
class RunManifest002Extensions:
    """Additional top-level keys appended to ``RunManifest.to_dict()``."""

    conceptmap_path: str
    conceptmap_checksum: str
    sqlmesh_project_path: str
    sqlmesh_project_checksum: str
    concept_translation_seed_checksum: str
    module_table_policy_seed_checksum: str
    ocl_collection_versions: list[OclCollectionVersion]
    openmrs_refapp_image_digest: str
    mariadb_image_digest: str
    fhir_validator_version: str
    sqlmesh_version: str
    python_version: str
    equivalence_labels: list[str] = field(default_factory=list)
    policy_buckets: list[str] = field(default_factory=list)
    reviewer_signoffs: list[ReviewerSignoff] = field(default_factory=list)
    materialized_outputs: list[MaterializedOutput] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "conceptmap_path": self.conceptmap_path,
            "conceptmap_checksum": self.conceptmap_checksum,
            "sqlmesh_project_path": self.sqlmesh_project_path,
            "sqlmesh_project_checksum": self.sqlmesh_project_checksum,
            "concept_translation_seed_checksum": self.concept_translation_seed_checksum,
            "module_table_policy_seed_checksum": self.module_table_policy_seed_checksum,
            "ocl_collection_versions": [
                {
                    "collection": v.collection,
                    "version": v.version,
                    "snapshot_path": v.snapshot_path,
                    "checksum": v.checksum,
                }
                for v in self.ocl_collection_versions
            ],
            "openmrs_refapp_image_digest": self.openmrs_refapp_image_digest,
            "mariadb_image_digest": self.mariadb_image_digest,
            "fhir_validator_version": self.fhir_validator_version,
            "sqlmesh_version": self.sqlmesh_version,
            "python_version": self.python_version,
            "equivalence_labels": list(self.equivalence_labels),
            "policy_buckets": list(self.policy_buckets),
            "reviewer_signoffs": [
                {
                    "document_path": s.document_path,
                    "document_checksum": s.document_checksum,
                    "signer": s.signer,
                    "signed_at": s.signed_at,
                }
                for s in self.reviewer_signoffs
            ],
            "materialized_outputs": [
                {
                    "table_name": o.table_name,
                    "row_count": o.row_count,
                    "content_checksum": o.content_checksum,
                    "checksum_method": o.checksum_method,
                }
                for o in self.materialized_outputs
            ],
        }


def merge_002_extensions(
    manifest: RunManifest, extensions: RunManifest002Extensions
) -> dict[str, object]:
    """Compose the base manifest dict with the 002 extension keys."""
    return {**manifest.to_dict(), **extensions.to_dict()}
