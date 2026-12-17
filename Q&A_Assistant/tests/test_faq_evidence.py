from qa_assistant.answer_quality import default_port_evidence, faq_evidence
from qa_contracts.answers import Citation, SourceEvidence
from qa_contracts.knowledge import Locator


def source(heading, quote):
    citation = Citation(
        citation_id="c", chunk_id="chunk", kb_id="kb", version_id="v", revision_id="r",
        revision_digest="sha256:" + "b" * 64, content_hash="digest", detail_path="/detail",
        locator=Locator(kind="markdown_lines", heading=heading, start_line=4, end_line=4),
        quote=quote,
    )
    return SourceEvidence(evidence_id="e", ref=1, citation=citation)


def test_matching_faq_uses_body_and_keeps_the_original_citation():
    heading = "Q12. 如何领取门票？"
    body = source(heading, "请在服务台出示预约码。")
    found = faq_evidence("如何领取门票?", [source(heading, "### " + heading), body])
    assert found.source == body and found.text == body.citation.quote
    assert faq_evidence("如何退票？", [body]) is None
    assert faq_evidence("如何领取门票？", [body, source(heading, "通过邮寄领取。")]) is None


def test_default_port_requires_matching_subject_explicit_default_and_agreement():
    heading = "如何运行 Alpha 服务？"
    guide = source(heading, "Alpha 服务默认端口为 8312。")
    q = "Alpha 服务的默认端口是多少？"
    assert default_port_evidence(q, [guide]).text == guide.citation.quote
    assert default_port_evidence("Beta 服务的默认端口是多少？", [guide]) is None
    assert default_port_evidence(q, [source(heading, "可指定 9021 端口。")]) is None
    assert default_port_evidence(q, [source(heading, "默认 3 次重试，端口由用户指定。")]) is None
    assert default_port_evidence(q, [guide, source(heading, "默认 9021 端口。")]) is None
