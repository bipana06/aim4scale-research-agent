"""Digital duplicates, generic project mentions, country names and quote matching."""

import merge_digital
from common import paths
from common.paths import Workspace, canonical_country, country_dir
from merge_digital import is_named_tool, merge_tools, tool_keys
from read_document import verify_evidence


def _tool(name, origin="own source", url="https://example.org/a"):
    return {"name": name, "origin": origin, "source_url": url, "relevance": "direct", "evidence": []}


def test_tool_names_that_differ_only_in_form_share_a_key():
    same = [
        ("Laboratory Information Management System", "Laboratory Information Management Systems (LIMS)"),
        ("Early warning, alert and response (EWAR)", "EWAR system"),
        ("Mongolia Animal Health Information System (MAHIS) / MAHIS II", "MAHIS dashboard"),
        ("Integrated animal health information system (MAHIS-2)", "MAHIS II systems"),
        ("Mongolian Animal Health Information System", "Mongolia Animal Health Information System"),
        ("Veterinary Human Resource and Development Management System",
         "Veterinary Human Resources and Development Management System (VHRDMS)"),
        ("herder helpline", "Herder helpline pilot"),
    ]
    for a, b in same:
        assert tool_keys(a, "Mongolia") & tool_keys(b, "Mongolia"), (a, b)
    # Different tools stay apart.
    assert not tool_keys("Livestock Identification System", "Mongolia") & \
        tool_keys("Animal identification and registration system (AIRS)", "Mongolia")


def test_country_words_are_ignored_only_for_that_country():
    assert tool_keys("Cambodian Livestock Portal", "Cambodia") & tool_keys("Livestock Portal", "Cambodia")
    assert not tool_keys("Cambodian Livestock Portal", "Mongolia") & tool_keys("Livestock Portal", "Mongolia")


def test_generic_project_mentions_are_left_out_but_named_ones_kept():
    assert is_named_tool("Meat Factory Operating System (MFoS)") and is_named_tool("MAHIS dashboard")
    assert not is_named_tool("E-commerce platform")
    assert not is_named_tool("Information and Communication Technology (ICT) platforms via SMS")
    entries = [_tool("E-commerce platform", "from project"), _tool("Meat Factory Operating System (MFoS)", "from project"),
               _tool("EWAR system", "from project"), _tool("Early warning, alert and response (EWAR)")]
    names = sorted(t["name"] for t in merge_tools(entries, country="Mongolia")[0])
    assert names == ["Early warning, alert and response (EWAR)", "Meat Factory Operating System (MFoS)"]


def test_digital_merge_uses_the_country_from_the_workspace(data_dir):
    tools, _ = merge_digital.merge_digital(
        [{"source_url": "https://example.org/a", "tools": [{"name": "Mongolian Herd Registry", "relevance": "direct"}]},
         {"source_url": "https://example.org/b", "tools": [{"name": "Mongolia Herd Registry", "relevance": "direct"}]}],
        country="Mongolia")
    assert len(tools) == 1


def test_country_names_have_one_spelling_and_one_folder(data_dir):
    assert canonical_country("mongolia") == canonical_country("MONGOLIA") == "Mongolia"
    assert canonical_country("bosnia and herzegovina") == "Bosnia and Herzegovina"
    assert canonical_country("  Viet  Nam ") == "Viet Nam"        # typed capitals are kept
    (paths.COUNTRIES_DIR / "mongolia").mkdir(parents=True)       # folder from before the fix
    assert country_dir("Mongolia") == paths.COUNTRIES_DIR / "mongolia"
    ws = Workspace.for_session("mongolia", "s1")
    assert ws.country == "Mongolia" and ws.root.parent.parent.name == "mongolia"


def _pages(*texts):
    return [{"page": n, "text": t} for n, t in enumerate(texts, start=1)]


def test_quote_joining_verbatim_passages_with_ellipsis_is_found():
    pages = _pages("Intro.", "The system is implemented by the Food and Agriculture Organization of the United Nations "
                             "on the basis of agreements. Later text: the Livestock Commercialization Project financed by the World Bank.")
    record = {"evidence": [{"supporting_text": "implemented by the Food and Agriculture Organization ... "
                                              "Livestock Commercialization Project financed by the World Bank", "page": 9}]}
    verify_evidence(record, pages, "https://x", ["Livestock Commercialization Project"])
    item = record["evidence"][0]
    assert item["found"] and item["match"] == "pieces" and item["page"] == 2


def test_quote_with_a_changed_word_is_still_not_found():
    pages = _pages("The Veterinary Certification System (VCS) for animal health assurance and traceability.")
    record = {"evidence": [{"supporting_text": "Veterinary Certificate System (VCS) for animal health assurance", "page": 1}]}
    not_found, _ = verify_evidence(record, pages, "https://x", ["VCS"])
    assert not_found == 1 and record["evidence"][0]["found"] is False


def test_quote_across_a_page_break_is_found():
    pages = _pages("The herder helpline gives advice to", "herders on animal health every day.")
    record = {"evidence": [{"supporting_text": "helpline gives advice to herders on animal health", "page": 2}]}
    verify_evidence(record, pages, "https://x", ["herder helpline"])
    assert record["evidence"][0]["found"] and record["evidence"][0]["match"] == "across pages"
    assert record["evidence"][0]["page"] == 1
