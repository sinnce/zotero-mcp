from __future__ import annotations

import os
import signal
import sys
import time
import zlib
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from zotero_mcp.acquisition import institutional_identity as identity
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


def _linux_rss(pid):
    # Stand-in for the macOS footprint probe so the supervised path runs on the Linux test host.
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    raise OSError("no resident size")


@pytest.mark.parametrize("platform,memory", [("darwin", False), ("linux", True)])
def test_worker_memory_limit_by_platform(monkeypatch, platform, memory):
    import resource

    installed = {}
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(resource, "getrlimit", lambda name: (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    monkeypatch.setattr(resource, "setrlimit", lambda name, value: installed.__setitem__(name, value))
    identity._limit_worker()
    expected = {resource.RLIMIT_CPU: (4, 4), resource.RLIMIT_CORE: (0, 0)}
    if memory:
        expected[resource.RLIMIT_AS] = (512 * 1024**2, 512 * 1024**2)
    assert installed == expected


def test_darwin_parses_only_under_supervision(monkeypatch):
    measured = []
    monkeypatch.setattr(identity, "_darwin_footprint", lambda pid: measured.append(pid) or _linux_rss(pid))
    monkeypatch.setattr(sys, "platform", "darwin")
    require_identity_capability()
    observed = verify_article(pdf(info_doi=DOI), DOI, TITLE)
    assert observed["doi_source"] == "pdf.info.doi"
    assert len(set(measured)) == 2


def test_linux_keeps_kernel_address_space_limit(monkeypatch):
    monkeypatch.setattr(identity, "_supervise", lambda *a, **k: pytest.fail("Linux must not use the supervisor"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert verify_article(pdf(info_doi=DOI), DOI, TITLE)["doi"] == DOI


def test_unmeasurable_worker_fails_closed_before_input(monkeypatch, tmp_path):
    def unmeasurable(pid):
        raise OSError("probe unavailable")

    marker = tmp_path / "received"
    child = f"import sys; data = sys.stdin.buffer.read(); open({str(marker)!r}, 'wb').write(data)"
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        identity._supervise([sys.executable, "-I", "-c", child], b"%PDF-payload", measure=unmeasurable)
    assert not marker.exists()

    monkeypatch.setattr(identity, "_darwin_footprint", unmeasurable)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        require_identity_capability()
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        verify_article(pdf(info_doi=DOI), DOI, TITLE)


def test_over_cap_worker_group_is_killed(monkeypatch):
    kills = []
    real_killpg = os.killpg
    monkeypatch.setattr(identity.os, "killpg", lambda pgid, sig: kills.append((pgid, sig)) or real_killpg(pgid, sig))
    child = "import sys, time; sys.stdin.buffer.read(); block = b'x' * (256 << 20); time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        identity._supervise([sys.executable, "-I", "-c", child], b"", measure=_linux_rss, cap=64 * 1024**2)
    assert time.monotonic() - started < 5
    assert len(kills) == 1 and kills[0][1] == signal.SIGKILL
    with pytest.raises(ProcessLookupError):
        os.killpg(kills[0][0], 0)


def test_supervised_worker_wall_timeout():
    child = "import time; time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        identity._supervise([sys.executable, "-I", "-c", child], b"", measure=_linux_rss, timeout=0.5)
    assert time.monotonic() - started < 5


def test_supervised_worker_receives_payload_larger_than_pipe_buffer():
    child = "import sys, time; time.sleep(0.3); sys.stdout.write(str(len(sys.stdin.buffer.read())))"
    started = time.monotonic()
    out = identity._supervise([sys.executable, "-I", "-c", child], b"x" * (4 << 20), measure=_linux_rss)
    assert out == b"4194304"
    assert time.monotonic() - started < 5


def test_live_worker_that_becomes_unmeasurable_is_killed(monkeypatch):
    calls = []

    def flaky(pid):
        calls.append(pid)
        if len(calls) > 2:
            raise OSError("probe lost")
        return _linux_rss(pid)

    kills = []
    real_killpg = os.killpg
    monkeypatch.setattr(identity.os, "killpg", lambda pgid, sig: kills.append(sig) or real_killpg(pgid, sig))
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        identity._supervise([sys.executable, "-I", "-c", "import time; time.sleep(30)"], b"", measure=flaky)
    assert time.monotonic() - started < 5
    assert kills == [signal.SIGKILL]
