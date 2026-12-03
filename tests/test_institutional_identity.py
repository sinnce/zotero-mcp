from __future__ import annotations

import zlib
from xml.sax.saxutils import escape

import pytest

from zotero_mcp.acquisition.institutional_identity import (
    ArticleIdentityError,
    require_identity_capability,
    verify_article,
)

pymupdf = pytest.importorskip("pymupdf")

DOI = "10.9999/demo.abc"
TITLE = "A clock on Mars"
NS = (
    'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"'
)


def xml(fields, attributes="", about=""):
    return (
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF {NS}><rdf:Description rdf:about="{about}" {attributes}>'
        f"{fields}</rdf:Description></rdf:RDF></x:xmpmeta>"
    )


def pdf(*, xmp=None, info_title=TITLE, info_doi=None, compressed=None, subject=None):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), f"References: {TITLE}. doi:{DOI}")
        if info_title or subject:
            doc.set_metadata({"title": info_title or "", "keywords": DOI, "subject": subject or ""})
        if info_doi:
            info = int(doc.xref_get_key(-1, "Info")[1].split()[0])
            doc.xref_set_key(info, "doi", pymupdf.get_pdf_str(info_doi))
        if xmp:
            doc.set_xml_metadata(xmp)
            if compressed is not None:
                xref = doc.xref_xml_metadata()
                doc.update_stream(xref, zlib.compress(compressed), compress=False)
                doc.xref_set_key(xref, "Filter", "/FlateDecode")
        return doc.tobytes()


def test_document_level_xmp_and_info_agree():
    packet = xml(
        '<dc:title><rdf:Alt><rdf:li xml:lang="x-default">A clock on Mars</rdf:li>'
        '<rdf:li xml:lang="es">Un reloj en Marte</rdf:li></rdf:Alt></dc:title>',
        attributes=f'prism:doi="{DOI.upper()}"',
    )
    observed = verify_article(pdf(xmp=packet, info_doi=DOI), "https://doi.org/" + DOI, TITLE)
    assert observed == {"doi": DOI, "doi_source": "xmp.prism.doi", "title": TITLE, "title_source": "xmp.dc.title"}


def test_genuine_pdf_info_doi_and_title_are_sufficient():
    observed = verify_article(pdf(info_doi=DOI.upper(), info_title="A clock  on Mars"), DOI, TITLE)
    assert observed == {"doi": DOI, "doi_source": "pdf.info.doi", "title": TITLE, "title_source": "pdf.info.title"}


def test_compressed_dublin_core_identifier():
    packet = xml(f"<dc:identifier><rdf:Bag><rdf:li>doi:{DOI}</rdf:li></rdf:Bag></dc:identifier>")
    assert verify_article(pdf(xmp=packet, compressed=packet.encode()), DOI, TITLE)["doi_source"] == "xmp.dc.identifier"


@pytest.mark.parametrize(
    "options,code",
    [
        ({}, "ARTICLE_IDENTITY_UNVERIFIED"),
        ({"info_title": None, "xmp": xml(f"<prism:doi>{DOI}</prism:doi>")}, "ARTICLE_IDENTITY_UNVERIFIED"),
        ({"info_doi": "10.9999/wrong"}, "ARTICLE_IDENTITY_MISMATCH"),
        ({"info_doi": DOI, "info_title": "Different title"}, "ARTICLE_IDENTITY_MISMATCH"),
        ({"info_doi": DOI, "xmp": xml("<prism:doi>10.9999/wrong</prism:doi>")}, "ARTICLE_IDENTITY_MISMATCH"),
        ({"xmp": xml(f"<dc:identifier>{DOI}</dc:identifier>", about="urn:cited:other")}, "ARTICLE_IDENTITY_UNVERIFIED"),
        (
            {"xmp": xml(f"<dc:relation><rdf:Description><prism:doi>{DOI}</prism:doi></rdf:Description></dc:relation>")},
            "ARTICLE_IDENTITY_UNVERIFIED",
        ),
        ({"info_doi": DOI, "xmp": "<!DOCTYPE rdf [<!ENTITY k 'Fake'>]>" + xml("")}, "ARTICLE_IDENTITY_UNVERIFIED"),
        ({"info_doi": DOI, "xmp": xml(""), "compressed": b"x" * 300000}, "ARTICLE_IDENTITY_UNVERIFIED"),
        ({"xmp": xml("<prism:doi>" + escape("citation: " + DOI) + "</prism:doi>")}, "ARTICLE_IDENTITY_UNVERIFIED"),
    ],
)
def test_reject_insufficient_or_conflicting_originals(options, code):
    with pytest.raises(ArticleIdentityError) as caught:
        verify_article(pdf(**options), DOI, TITLE)
    assert caught.value.code == code


@pytest.mark.parametrize("body", [b"<html/>", b"%PDF-1.4\nbroken\n%%EOF\n", b"%PDF-" + b"z" * (10 * 1024**2)])
def test_reject_non_pdf_unparseable_or_oversized(body):
    with pytest.raises(ArticleIdentityError) as caught:
        verify_article(body, DOI, TITLE)
    assert caught.value.code == "ARTICLE_PDF_INVALID"


def test_capability_probes_restricted_reader():
    assert require_identity_capability() is None


def test_unavailable_capability_before_publisher_request(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "executable", "/nonexistent/fixture/interpreter")
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        require_identity_capability()


def test_resource_encoded_doi_conflict():
    packet = xml('<dc:identifier rdf:resource="https://doi.org/10.9999/other"/>')
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_IDENTITY_MISMATCH$"):
        verify_article(pdf(info_doi=DOI, xmp=packet), DOI, TITLE)


def test_structured_subject_needs_independent_registration():
    with pytest.raises(ArticleIdentityError) as error:
        verify_article(pdf(subject=f"Fictional Instrument Letters;1998;12;4;{DOI}"), DOI, TITLE)
    assert error.value.code == "ARTICLE_IDENTITY_UNVERIFIED"
