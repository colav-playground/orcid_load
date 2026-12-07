import os
from collections.abc import Iterable

from kahi_impactu_utils.Utils import get_id_from_url
from pymongo import MongoClient, UpdateOne

DB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
SOURCE_DB_NAME = "orcid"
DESTINATION_DB_NAME = os.getenv("ORCID_DESTINATION_DB", "orcidco")
ORCID_FIELD = "record:record.common:orcid-identifier.common:uri"
BATCH_SIZE = 1_000

dbclient = MongoClient(DB_URI)
orcid_db = dbclient[SOURCE_DB_NAME]
openalexco = dbclient["openalexco"]
scienti_dbs = [
    dbclient["scienti_udea_2024"],
    dbclient["scienti_uec_2024"],
    dbclient["scienti_unaula_2024"],
    dbclient["scienti_univalle_2024"],
]
dam = dbclient["dam"]


def normalize_orcid(raw: object) -> str | None:
    """Normalize an ORCID identifier to its full HTTPS URL."""
    if raw is None:
        return None

    value = str(raw).strip()
    if not value:
        return None
    if "orcid" not in value.lower():
        value = f"https://orcid.org/{value}"
    return get_id_from_url(value)


def get_orcids_from_scienti(dbs) -> set[str]:
    """Extract unique ORCID identifiers from the configured Scienti databases."""
    result = set()
    for db in dbs:
        raw_list = db["product"].distinct(
            "author.COD_ORCID", {"author.COD_ORCID": {"$type": "string"}}
        )
        for raw in raw_list:
            normalized = normalize_orcid(raw)
            if normalized:
                result.add(normalized)
    return result


def get_orcids_from_minciencias() -> set[str]:
    """Extract ORCID identifiers from CVLAC when the source collection exists."""
    if "cvlac_stage" not in dam.list_collection_names():
        print("WARNING: dam.cvlac_stage not found; skipping Minciencias source")
        return set()

    field = "red_identificadores.Open Researcher and Contributor ID (ORCID)"
    raw_list = dam["cvlac_stage"].distinct(field, {field: {"$type": "string"}})
    result = set()
    for raw in raw_list:
        normalized = normalize_orcid(raw)
        if normalized:
            result.add(normalized)
    return result


def get_orcids_from_openalex() -> set[str]:
    """Extract and normalize ORCID identifiers from OpenAlex."""
    result = set()
    documents = openalexco["authors"].find(
        {"ids.orcid": {"$type": "string"}}, {"ids.orcid": 1, "_id": 0}
    )
    for document in documents:
        normalized = normalize_orcid(document["ids"]["orcid"])
        if normalized:
            result.add(normalized)
    return result


def batched(values: Iterable[str], size: int) -> Iterable[list[str]]:
    """Yield lists containing at most ``size`` values."""
    batch = []
    for value in values:
        batch.append(value)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def sync_orcid_records(orcids: set[str]) -> dict[str, int]:
    """Copy matching ORCID records safely and idempotently in batches."""
    dest_col = dbclient[DESTINATION_DB_NAME]["summaries"]
    src_col = orcid_db["summaries"]
    dest_col.create_index(ORCID_FIELD, unique=True)

    stats = {"requested": len(orcids), "found": 0, "inserted": 0, "existing": 0}
    for orcid_batch in batched(orcids, BATCH_SIZE):
        records_by_orcid = {}
        for record in src_col.find({ORCID_FIELD: {"$in": orcid_batch}}):
            orcid_id = (
                record.get("record:record", {})
                .get("common:orcid-identifier", {})
                .get("common:uri")
            )
            if orcid_id:
                record.pop("_id", None)
                records_by_orcid[orcid_id] = record

        stats["found"] += len(records_by_orcid)
        if not records_by_orcid:
            continue

        operations = [
            UpdateOne({ORCID_FIELD: orcid_id}, {"$setOnInsert": record}, upsert=True)
            for orcid_id, record in records_by_orcid.items()
        ]
        result = dest_col.bulk_write(operations, ordered=False)
        stats["inserted"] += result.upserted_count
        stats["existing"] += result.matched_count

    stats["not_found"] = stats["requested"] - stats["found"]
    return stats


def main():
    openalex_orcids = get_orcids_from_openalex()
    scienti_orcids = get_orcids_from_scienti(scienti_dbs)
    minciencias_orcids = get_orcids_from_minciencias()
    orcids = openalex_orcids | scienti_orcids | minciencias_orcids

    print(
        "ORCIDs found by source: "
        f"OpenAlex={len(openalex_orcids)}, "
        f"Scienti={len(scienti_orcids)}, "
        f"Minciencias={len(minciencias_orcids)}, "
        f"unique={len(orcids)}"
    )
    stats = sync_orcid_records(orcids)
    print(
        "Sync completed: "
        f"requested={stats['requested']}, found={stats['found']}, "
        f"inserted={stats['inserted']}, existing={stats['existing']}, "
        f"not_found={stats['not_found']}"
    )


if __name__ == "__main__":
    main()
