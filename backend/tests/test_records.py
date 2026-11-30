"""Editable tables: syncing re-runs, manual edits, evidence and deletions."""

import pytest

from app.services import records, sessions


def org(name, quotes=("q1",), other_names=None, url="https://a.org"):
    return {
        "organization_name": name, "other_names": other_names or [name], "organization_type": "NGO",
        "country_coverage": "Testland", "focus_areas": ["livestock"], "relevance": "direct",
        "activities": ["vaccination"], "contact_details": {"email": None, "phone": None, "website": None},
        "contact_people": [], "sources": [url],
        "evidence": [{"claim": q, "source_url": url, "page": 1, "supporting_text": q} for q in quotes],
        "unmatched_evidence_count": 0, "verification_status": "needs_review",
    }


@pytest.fixture
def session(app_db):
    return sessions.create_session("Testland", "Livestock", ["Organizations"], {})


def rows(session):
    return records.list_records(session["id"], "Organizations")["rows"]


def test_sync_adds_then_updates_without_duplicates(session):
    assert records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid")])["added"] == 1
    again = records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid")])
    assert again == {"added": 0, "updated": 0, "unchanged": 1, "superseded": 0}
    # An alias of the same organization updates the row instead of adding one.
    records.sync_from_pipeline(session["id"], "Organizations",
                               [org("Ministry of Agriculture (MAFF)", other_names=["Ministry of Agriculture (MAFF)"])])
    result = records.sync_from_pipeline(session["id"], "Organizations", [org("MAFF", quotes=("new quote",))])
    assert result["updated"] == 1 and len(rows(session)) == 2


def test_evidence_from_earlier_runs_is_never_lost(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid", quotes=("old",))])
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid", quotes=("new",))])
    quotes = [e["supporting_text"] for e in rows(session)[0]["evidence"]]
    assert quotes == ["new", "old"]


def test_manual_edit_survives_rerun_and_keeps_extracted_value(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid")])
    row_id = rows(session)[0]["id"]
    row = records.update_cell(row_id, "Organization Email", "info@vetaid.org")
    assert row["values"]["Organization Email"] == "info@vetaid.org"
    assert row["edited"] == {"Organization Email": ""}           # the extracted value, shown beside the edit

    changed = org("Vet Aid", quotes=("q1", "q2"))
    changed["contact_details"]["email"] = "other@vetaid.org"
    records.sync_from_pipeline(session["id"], "Organizations", [changed])
    row = rows(session)[0]
    assert row["values"]["Organization Email"] == "info@vetaid.org"  # the user's edit wins
    assert row["edited"]["Organization Email"] == "other@vetaid.org"  # the new extraction is visible
    assert len(row["evidence"]) == 2

    row = records.revert_cell(row_id, "Organization Email")
    assert row["values"]["Organization Email"] == "other@vetaid.org" and row["edited"] == {}
    actions = [e["action"] for e in records.edit_history(row_id)]
    assert actions == ["edit", "revert"]


def test_evidence_columns_are_read_only(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid")])
    row_id = rows(session)[0]["id"]
    for column in ("Sources", "Evidence count", "Quotes not found"):
        with pytest.raises(records.RecordError):
            records.update_cell(row_id, column, "x")
    with pytest.raises(records.RecordError):
        records.update_cell(row_id, "No such column", "x")


def test_deleted_rows_stay_deleted_after_rerun(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid"), org("Farm Co")])
    records.set_deleted(rows(session)[0]["id"], True)
    records.sync_from_pipeline(session["id"], "Organizations", [org("Vet Aid"), org("Farm Co")])
    assert [r["values"]["Organization"] for r in rows(session)] == ["Farm Co"]
    deleted = records.list_records(session["id"], "Organizations", include_deleted=True)["rows"]
    assert len(deleted) == 2


def test_manual_rows_need_a_name_and_sourced_evidence(session):
    with pytest.raises(records.RecordError):
        records.add_record(session["id"], "Organizations", {"Type": "NGO"})
    with pytest.raises(records.RecordError):
        records.add_record(session["id"], "Organizations", {"Organization": "X"}, [{"claim": "no url"}])
    row = records.add_record(session["id"], "Organizations", {"Organization": "Local Coop", "Type": "Association or cooperative"},
                             [{"source_url": "https://coop.kh", "supporting_text": "Local Coop sells feed", "claim": "sells feed"}])
    assert row["origin"] == "manual" and row["values"]["Evidence count"] == 1
    assert row["values"]["Sources"] == "https://coop.kh"
    # A re-run never touches manual rows.
    records.sync_from_pipeline(session["id"], "Organizations", [org("Local Coop")])
    origins = sorted(r["origin"] for r in rows(session))
    assert origins == ["extracted", "manual"]


def test_projects_with_different_ids_stay_separate(app_db):
    s = sessions.create_session("Testland", "Livestock", ["Projects"], {})
    def project(pid):
        return {"project_name": "Livestock Development Project", "other_names": [], "project_ids": [pid],
                "category": [], "relevance": "direct", "status": [], "conflicts": [], "sources": [],
                "evidence": [], "unmatched_evidence_count": 0, "verification_status": "needs_review",
                "approval_date": [], "start_date": [], "end_date": [], "financing": [],
                "funders": [], "implementers": [], "locations": [], "components": [], "digital_elements": []}
    records.sync_from_pipeline(s["id"], "Projects", [project("World Bank P123456")])
    result = records.sync_from_pipeline(s["id"], "Projects", [project("World Bank P999999")])
    assert result["added"] == 1


def test_rows_the_merge_now_joins_are_folded_unless_edited(session):
    records.sync_from_pipeline(session["id"], "Organizations", [org("Ministry of Agriculture"), org("MAFF")])
    joined = org("Ministry of Agriculture (MAFF)", other_names=["Ministry of Agriculture", "MAFF"])
    result = records.sync_from_pipeline(session["id"], "Organizations", [joined])
    assert result["updated"] == 1 and result["superseded"] == 1
    assert len(rows(session)) == 1
