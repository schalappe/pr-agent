from copy import deepcopy

from scripts.review_comment import review_comment

HEAD = "a" * 40
REQUEST = dict(repo="example/app", sha=HEAD, scope="full", mode="standard", policy=4)
MARKER = "<!-- babysitpr:v2 job completed receipt -->"


def issue(path="src/Loan.java", line=3, **changes):
    return dict(
        relevant_file=path, start_line=line, end_line=line, issue_header="Missing refund",
        issue_content="The `balance` remains unchanged.", severity="major", trigger="Closed account",
        introduced_by="The new branch returns early.", fix="Credit the account before returning.",
    ) | changes


def render(*items, request=REQUEST, chunks=1, roles=None, **fields):
    report = dict(
        audit=dict(model="test", effort="medium", mode="deep", passes=[dict(role="general"), dict(role="domain")]),
        review=dict(key_issues_to_review=list(items), **fields),
        coverage=dict(total_chunks=chunks),
    )
    if roles:
        report["audit"]["issue_roles"] = roles
    original = deepcopy(report)
    result = review_comment(request, report, MARKER)
    assert report == original
    assert result.endswith("\n\n" + MARKER)
    return result


def test_same_line_shares_permalink_without_combining_diagnoses():
    text = render(issue(), issue(issue_header="Incorrect payment", trigger="Early payment"))
    assert text.startswith("### 2 major findings in 1 file")
    assert text.count(f"https://github.com/example/app/blob/{HEAD}/src/Loan.java#L3") == 1
    assert text.count("Loan.java:3") == 1
    assert text.index("Missing refund") < text.index("Incorrect payment")
    assert text.count("<details><summary>Evidence and suggested fix</summary>") == 2
    assert "Closed account" in text and "Early payment" in text
    assert "The <code>balance</code> remains unchanged." in text
    assert f"/commit/{HEAD}" in text
    assert "Full review · Deep · General, domain · V3 · test · medium" in text


def test_similar_titles_keep_pass_attribution_and_a_complete_summary():
    content = "A long condition " * 15 + "occurs. The receiving office loses income."
    text = render(issue(issue_content=content), issue(issue_header="Missing Refund"),
                  roles=[{"general": "major"}, {"domain": "major"}])
    assert "Missing refund · General" in text
    assert "Missing Refund · Domain" in text
    assert "The receiving office loses income.\n\n<details>" in text
    assert content in text


def test_group_by_full_path_and_link_each_line():
    text = render(issue(), issue("other/Loan.java", severity="critical"), issue(line=9))
    assert "1 critical · 2 major findings in 2 files" in text
    assert "src/Loan.java#L3" in text and "src/Loan.java#L9" in text
    assert "other/Loan.java#L3" in text
    assert text.index(">src/Loan.java<") < text.index(">L9<") < text.index(">other/Loan.java:3<")
    assert "Critical · Missing refund" in text and "Major · Missing refund" in text


def test_multiple_files_fold_proof_and_scope_below_the_index():
    ticket = dict(ticket_url="https://github.com/example/app/issues/5",
                  fully_compliant_requirements=["Checked"], requires_further_human_verification="Verify dates")
    text = render(issue(), issue("src/Rate.java"), request=dict(REQUEST, policy=3), chunks=2,
                  ticket_compliance_check=[ticket], relevant_tests="No", security_concerns="None",
                  **{"estimated_effort_to_review_[1-5]": 4})
    assert text.count("<details><summary><a ") == 2
    assert text.index("Rate.java:3") < text.index("Ticket compliance") < text.index("Review scope")
    assert "#5 needs verification" in text and "Verify dates" in text and "- Checked" in text
    assert "2 chunks" in text and "Review effort 4/5" in text and "No relevant tests" in text
    assert "V3" not in text


def test_escaped_path_and_full_evidence_survive_preview():
    content = "Refunds are skipped. " + "Long example. " * 24 + "Final detail."
    text = render(issue("src/A #?.java", issue_content=content, issue_header="A < B",
                        existing_code="x </details>", improved_code="a && b"))
    assert "src/A%20%23%3F.java#L3" in text
    assert "A &lt; B" in text and "x &lt;/details&gt;" in text and "a &amp;&amp; b" in text
    assert text.count("</details>") == 1
    assert "Refunds are skipped.\n\n<details>" in text
    assert content in text


def test_no_findings_does_not_claim_approval():
    text = render(request=dict(REQUEST, scope="incremental"))
    assert text.startswith("**PR-Agent** · No major or critical findings.")
    assert "Incremental review" in text
    assert "<details>" not in text


def test_large_comment_keeps_summary_and_receipt():
    text = render(issue(issue_content="é" * 33000))
    assert text.startswith("### 1 major finding in 1 file")
    assert "Full report in the signed receipt." in text
    assert len(text.encode()) < 64000
