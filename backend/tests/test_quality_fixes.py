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


# ─── A shared acronym alone doesn't make two names the same ─────────────────────────────


def _org_groups(names, country="Cambodia"):
    from merge_organizations import merge_organizations
    documents = [{"source_url": f"https://example.org/{i}", "organizations": [
        {"organization_name": n, "relevance": "direct", "evidence": []}]} for i, n in enumerate(names)]
    return sorted(o["organization_name"] for o in merge_organizations(documents, True, country)[0])


def test_different_bodies_with_one_acronym_stay_apart():
    assert len(_org_groups(["Action for Development (AFD)", "Agence Française de Développement (AFD)"])) == 2
    assert len(_org_groups(["Asian Development Bank (ADB)", "African Development Bank (ADB)"])) == 2
    # The bare acronym could be either one, so it joins neither.
    assert len(_org_groups(["Action for Development (AFD)", "Agence Française de Développement (AFD)", "AFD"])) == 3


def test_one_body_under_its_acronym_and_variant_names_still_merges():
    for names in [
        ["Ministry of Agriculture, Forestry and Fisheries (MAFF)", "MAFF"],
        ["Food and Agriculture Organization of the United Nations (FAO)", "FAO Cambodia Country Office", "FAO"],
        ["Cambodian Agricultural Research and Development Institute (CARDI)",
         "Cambodia Agriculture Research and Development Institute (CARDI)", "CARDI"],
        ["Centre for Livestock and Agriculture Development (CelAgrid)", "CelAgrid"],
        ["General Directorate of Animal Health and Production (GDAHP)",
         "Department of Animal Health and Production (GDAHP)", "GDAHP"],
    ]:
        assert len(_org_groups(names)) == 1, names


def test_candidates_sharing_only_an_acronym_are_not_merged():
    import research_organizations
    from web_research import Candidate, merge_candidates
    merged = merge_candidates(research_organizations.SPEC, [
        Candidate("Action for Development (AFD)"), Candidate("Agence Française de Développement (AFD)"),
        Candidate("MAFF"), Candidate("Ministry of Agriculture, Forestry and Fisheries (MAFF)")], "Cambodia")
    assert len(merged) == 3


def test_tools_and_projects_sharing_only_an_acronym_stay_apart():
    tools, _ = merge_tools([_tool("Mongolia Animal Health Information System (MAHIS)"),
                            _tool("Market Access Hub Information Service (MAHIS)")], True, "Mongolia")
    assert len(tools) == 2
    import merge_projects
    groups = merge_projects.group_projects([
        {"project_name": "Livestock Development Project (LDP)"}, {"project_name": "Land Development Programme (LDP)"},
        {"project_name": "Cambodia Inclusive Livestock Value Chain Project (CILVCP)"}, {"project_name": "CILVCP"}],
        "Cambodia")
    assert sorted(len(g) for g in groups) == [1, 1, 2]


def test_project_name_matching_drops_the_researched_country_not_a_fixed_one():
    from merge_projects import name_tokens
    assert "mongolia" not in name_tokens("Mongolia Livestock Commercialization Project", "Mongolia")
    assert "mongolian" not in name_tokens("Mongolian Livestock Commercialization Project", "Mongolia")
    assert "cambodia" in name_tokens("Cambodia Livestock Project", "Mongolia")
