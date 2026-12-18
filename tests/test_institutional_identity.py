from __future__ import annotations

import errno
import os
import signal
import subprocess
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


MiB = 1024**2


def _probe(*readings, then=MiB):
    """Platform-independent footprint probe: scripted readings, then `then`; exception values are raised."""
    calls = []

    def measure(pid):
        calls.append(pid)
        value = readings[len(calls) - 1] if len(calls) <= len(readings) else then
        if isinstance(value, BaseException):
            raise value
        return value

    measure.calls = calls
    return measure


def _group_gone(pgid, wait=2.0):
    # Killed descendants may linger briefly as zombies until their new parent reaps them.
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        time.sleep(0.02)
    return False


def _spy_killpg(monkeypatch):
    kills = []
    real_killpg = os.killpg
    monkeypatch.setattr(identity.os, "killpg", lambda pgid, sig: kills.append(sig) or real_killpg(pgid, sig))
    return kills


def _supervise(child, payload=b"", **kwargs):
    return identity._supervise([sys.executable, "-I", "-c", child], payload, **kwargs)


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
        expected[resource.RLIMIT_AS] = (512 * MiB, 512 * MiB)
    assert installed == expected


def test_darwin_parses_only_under_supervision(monkeypatch):
    probe = _probe()
    monkeypatch.setattr(identity, "_darwin_footprint", probe)
    monkeypatch.setattr(sys, "platform", "darwin")
    require_identity_capability()
    observed = verify_article(pdf(info_doi=DOI), DOI, TITLE)
    assert observed["doi_source"] == "pdf.info.doi"
    assert len(set(probe.calls)) == 2


def test_linux_keeps_kernel_address_space_limit(monkeypatch):
    monkeypatch.setattr(identity, "_supervise", lambda *a, **k: pytest.fail("Linux must not use the supervisor"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert verify_article(pdf(info_doi=DOI), DOI, TITLE)["doi"] == DOI


def test_unmeasurable_worker_fails_closed_before_input(monkeypatch, tmp_path):
    marker = tmp_path / "received"
    child = f"import sys; data = sys.stdin.buffer.read(); open({str(marker)!r}, 'wb').write(data)"
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        _supervise(child, b"%PDF-payload", measure=_probe(OSError("probe unavailable")))
    assert not marker.exists()

    monkeypatch.setattr(identity, "_darwin_footprint", _probe(then=OSError("probe unavailable")))
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        require_identity_capability()
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        verify_article(pdf(info_doi=DOI), DOI, TITLE)


def test_over_cap_worker_group_is_killed(monkeypatch):
    kills = _spy_killpg(monkeypatch)
    probe = _probe(MiB, MiB, then=513 * MiB)
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        _supervise("import time; time.sleep(30)", measure=probe)
    assert time.monotonic() - started < 5
    assert kills == [signal.SIGKILL]
    assert _group_gone(probe.calls[0])


def test_supervised_worker_wall_timeout():
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        _supervise("import time; time.sleep(30)", measure=_probe(), timeout=0.5)
    assert time.monotonic() - started < 5


def test_supervised_worker_receives_payload_larger_than_pipe_buffer():
    child = "import sys, time; time.sleep(0.3); sys.stdout.write(str(len(sys.stdin.buffer.read())))"
    started = time.monotonic()
    assert _supervise(child, b"x" * (4 << 20), measure=_probe()) == b"4194304"
    assert time.monotonic() - started < 5


def test_live_worker_that_becomes_unmeasurable_is_killed(monkeypatch):
    kills = _spy_killpg(monkeypatch)
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        _supervise("import time; time.sleep(30)", measure=_probe(MiB, MiB, then=OSError("probe lost")))
    assert time.monotonic() - started < 5
    assert kills == [signal.SIGKILL]


def test_measurement_error_while_worker_exits_fails_closed():
    # A wide interval gives the worker time to exit normally after the failed measurement.
    child = "import sys, time; sys.stdin.buffer.read(); time.sleep(0.1); sys.stdout.write('{}')"
    probe = _probe(MiB, then=OSError(errno.EIO, "probe I/O error"))
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        _supervise(child, measure=probe, interval=0.5)


def test_only_a_vanished_worker_may_finish_unmeasured():
    child = "import sys, time; sys.stdin.buffer.read(); time.sleep(0.1); sys.stdout.write('{}')"
    vanished = _probe(MiB, then=ProcessLookupError(errno.ESRCH, "no such process"))
    assert _supervise(child, measure=vanished, interval=0.5) == b"{}"
    with pytest.raises(ArticleIdentityError, match="^CAPABILITY_UNAVAILABLE$"):
        _supervise("import time; time.sleep(30)", measure=_probe(MiB, then=ProcessLookupError()), interval=0.05)


def test_descendant_holding_stdout_is_killed_with_the_group():
    child = "import subprocess, sys; subprocess.Popen(['/bin/sleep', '30']); sys.stdout.write('{}')"
    probe = _probe()
    started = time.monotonic()
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        _supervise(child, measure=probe, timeout=1)
    assert time.monotonic() - started < 3
    assert _group_gone(probe.calls[0])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux procfs probe")
def test_linux_native_resident_size_over_cap_is_killed():
    def resident(pid):
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
        raise ProcessLookupError(errno.ESRCH, "exited")

    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        _supervise("import time; block = b'x' * (256 << 20); time.sleep(30)", measure=resident, cap=64 * MiB)


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS footprint probe")
def test_darwin_footprint_tracks_touched_memory():
    child = "import sys, time; block = b'x' * (256 << 20); print('ok', flush=True); time.sleep(30)"
    process = subprocess.Popen([sys.executable, "-I", "-c", child], stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline() == b"ok\n"
        assert 256 * MiB <= identity._darwin_footprint(process.pid) < 512 * MiB
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
    with pytest.raises(ProcessLookupError):
        identity._darwin_footprint(process.pid)


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS footprint probe")
def test_darwin_native_over_cap_is_killed(monkeypatch):
    kills = _spy_killpg(monkeypatch)
    with pytest.raises(ArticleIdentityError, match="^ARTICLE_PDF_INVALID$"):
        _supervise("import time; block = b'x' * (2 << 30); time.sleep(30)", measure=identity._darwin_footprint)
    assert kills == [signal.SIGKILL]


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS supervisor")
def test_darwin_native_parse_runs_under_supervision(monkeypatch):
    calls = []
    real = identity._supervise
    monkeypatch.setattr(identity, "_supervise", lambda *a, **k: calls.append(k["measure"]) or real(*a, **k))
    require_identity_capability()
    assert verify_article(pdf(info_doi=DOI), DOI, TITLE)["doi_source"] == "pdf.info.doi"
    assert calls == [identity._darwin_footprint] * 2
