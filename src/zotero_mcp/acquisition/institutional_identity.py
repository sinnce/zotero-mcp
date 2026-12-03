"""Verify article identity from document-level PDF metadata in a bounded local worker."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

MAX_PDF = 10 * 1024 * 1024
_MAX_XML = 256 * 1024
_UNVERIFIED = "ARTICLE_IDENTITY_UNVERIFIED"
_MISMATCH = "ARTICLE_IDENTITY_MISMATCH"
_INVALID = "ARTICLE_PDF_INVALID"
_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_PRISM = {f"{{http://prismstandard.org/namespaces/basic/{v}/}}doi" for v in ("1.2", "2.0", "2.1", "3.0")}
_DOI = re.compile(r"(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.[0-9]{4,9}/[!-~]+)", re.I)


class ArticleIdentityError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _doi(value: str) -> str:
    match = _DOI.fullmatch(value.strip()) if isinstance(value, str) and len(value) <= 512 else None
    if not match:
        raise ArticleIdentityError(_UNVERIFIED)
    return match[1].lower()


def _title(value: str) -> str:
    if not isinstance(value, str) or len(value) > 1024:
        raise ArticleIdentityError(_UNVERIFIED)
    value = " ".join(unicodedata.normalize("NFC", value).split())
    if not value or any(unicodedata.category(c).startswith("C") for c in value):
        raise ArticleIdentityError(_UNVERIFIED)
    return value


def _xmp(document):
    xref = document.xref_xml_metadata()
    if not xref:
        return []
    raw = document.xref_stream_raw(xref)
    if not raw or len(raw) > _MAX_XML:
        raise ArticleIdentityError(_UNVERIFIED)
    kind, name = document.xref_get_key(xref, "Filter")
    if kind == "name" and name == "/FlateDecode" and document.xref_get_key(xref, "DecodeParms")[0] == "null":
        inflater = zlib.decompressobj()
        raw = inflater.decompress(raw, _MAX_XML + 1)
        if len(raw) > _MAX_XML or not inflater.eof or inflater.unused_data:
            raise ArticleIdentityError(_UNVERIFIED)
    elif kind != "null":
        raise ArticleIdentityError(_UNVERIFIED)

    xml = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml or "\x00" in xml:
        raise ArticleIdentityError(_UNVERIFIED)
    tree = ET.fromstring(xml)
    if tree.tag == _RDF + "RDF":
        rdf = tree
    elif tree.tag == "{adobe:ns:meta/}xmpmeta" and len(tree.findall(_RDF + "RDF")) == 1:
        rdf = tree.find(_RDF + "RDF")
    else:
        raise ArticleIdentityError(_UNVERIFIED)
    fields = []
    for desc in rdf.findall(_RDF + "Description"):
        if desc.get(_RDF + "about", "") or _RDF + "nodeID" in desc.attrib or _RDF + "ID" in desc.attrib:
            continue
        for tag, text in desc.attrib.items():
            if tag in _PRISM or tag in {_DC + "identifier", _DC + "title"}:
                fields.append((tag, text))
        for prop in desc:
            if prop.tag not in _PRISM and prop.tag not in {_DC + "identifier", _DC + "title"}:
                continue
            if not len(prop):
                resource = prop.get(_RDF + "resource")
                if resource is not None and (prop.text or "").strip():
                    raise ArticleIdentityError(_UNVERIFIED)
                fields.append((prop.tag, resource if resource is not None else prop.text or ""))
                continue
            if len(prop) != 1 or prop[0].tag not in {_RDF + name for name in ("Alt", "Bag", "Seq")}:
                raise ArticleIdentityError(_UNVERIFIED)
            entries = list(prop[0])
            if not entries or any(li.tag != _RDF + "li" or len(li) for li in entries):
                raise ArticleIdentityError(_UNVERIFIED)
            if prop.tag == _DC + "title" and prop[0].tag == _RDF + "Alt":
                defaults = [li for li in entries if li.get("{http://www.w3.org/XML/1998/namespace}lang") == "x-default"]
                entries = defaults or entries
            fields.extend((prop.tag, li.text or "") for li in entries)
    return fields


def validate_subject_citation(citation: dict) -> None:
    """Check an independently enrolled publication tuple before the one allowed download."""
    if not isinstance(citation, dict) or set(citation) != {"journal", "year", "volume", "issue"}:
        raise ArticleIdentityError("INVALID_REQUEST")
    journal = citation["journal"]
    if (
        not isinstance(journal, str)
        or not 1 <= len(journal) <= 200
        or not journal.isprintable()
        or journal.strip() != journal
        or ";" in journal
        or re.search(r"10\.[0-9]{4,9}/", journal, re.I)
        or type(citation["year"]) is not int
        or not 1000 <= citation["year"] <= 9999
        or any(type(citation[k]) is not int or not 1 <= citation[k] <= 99999 for k in ("volume", "issue"))
    ):
        raise ArticleIdentityError("INVALID_REQUEST")


def _subject_doi(value: str, citation: dict) -> str:
    # The complete Subject must be the enrolled journal/year/volume/issue, followed by
    # one bare DOI. A citation in prose or a DOI in another field is not self-identification.
    fields = value.split(";") if len(value) <= 1024 else []
    if len(fields) != 5 or not re.fullmatch(r"10\.[0-9]{4,9}/[a-zA-Z0-9._():/-]{1,200}", fields[-1]):
        raise ArticleIdentityError(_UNVERIFIED)
    if len(re.findall(r"10\.[0-9]{4,9}/", value, re.I)) != 1:
        raise ArticleIdentityError(_UNVERIFIED)
    if fields[:-1] != [citation["journal"], str(citation["year"]), str(citation["volume"]), str(citation["issue"])]:
        raise ArticleIdentityError(_MISMATCH)
    return fields[-1].lower()


def _inspect(body, expected_doi, expected_title, subject_citation=None):
    try:
        import pymupdf
    except ImportError:
        raise ArticleIdentityError(_UNAVAILABLE) from None

    # MuPDF may print input-controlled parser diagnostics. The worker emits only its own fixed protocol.
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    with pymupdf.open(stream=body, filetype="pdf") as document:
        if not document.is_pdf or document.is_repaired or document.needs_pass or document.page_count < 1:
            raise ArticleIdentityError(_INVALID)
        dois = []
        titles = []
        subject_doi = None
        info_title = None
        for tag, text in _xmp(document):
            if tag in _PRISM:
                dois.append(("xmp.prism.doi", _doi(text)))
            elif tag == _DC + "identifier":
                if _DOI.fullmatch(text.strip()) or text.strip().lower().startswith(("10.", "doi:", "https://doi.org/")):
                    dois.append(("xmp.dc.identifier", _doi(text)))
            else:
                titles.append(("xmp.dc.title", _title(text)))

        info_kind, info_ref = document.xref_get_key(-1, "Info")
        if info_kind not in {"xref", "null"}:
            raise ArticleIdentityError(_UNVERIFIED)
        if info_kind == "xref":
            info = int(info_ref.split()[0])
            if subject_citation is not None:
                kind, value = document.xref_get_key(info, "Subject")
                if kind != "string":
                    raise ArticleIdentityError(_UNVERIFIED)
                subject_doi = _subject_doi(value, subject_citation)
            for key in document.xref_get_keys(info):
                if key.lower() not in {"doi", "title"}:
                    continue
                kind, value = document.xref_get_key(info, key)
                if kind == "null" or (kind == "string" and not value.strip()):
                    continue
                if kind != "string":
                    raise ArticleIdentityError(_UNVERIFIED)
                if key.lower() == "doi":
                    dois.append(("pdf.info.doi", _doi(value)))
                else:
                    title = _title(value)
                    titles.append(("pdf.info.title", title))
                    if key == "Title":
                        info_title = title

    if subject_citation is not None:
        if subject_doi is None or info_title is None:
            raise ArticleIdentityError(_UNVERIFIED)
        if info_title != expected_title:
            raise ArticleIdentityError(_MISMATCH)
        dois.append(("pdf.info.subject.citation", subject_doi))

    if any(v != expected_doi for _, v in dois) or any(v.casefold() != expected_title.casefold() for _, v in titles):
        raise ArticleIdentityError(_MISMATCH)
    if not dois or not titles:
        raise ArticleIdentityError(_UNVERIFIED)
    return {"doi": dois[0][1], "doi_source": dois[0][0], "title": titles[0][1], "title_source": titles[0][0]}


def _worker():
    try:
        import resource

        # Darwin's dyld shared-cache mappings exceed the Linux virtual-address cap.
        memory_limit = resource.RLIMIT_DATA if sys.platform == "darwin" else resource.RLIMIT_AS
        for name, limit in ((memory_limit, 512 * 1024**2), (resource.RLIMIT_CPU, 4), (resource.RLIMIT_CORE, 0)):
            _, hard = resource.getrlimit(name)
            value = min(hard, limit) if hard != resource.RLIM_INFINITY else limit
            resource.setrlimit(name, (value, value))
        if sys.argv[1:] == ["--check-parser"]:
            import pymupdf

            # Exercise document creation, reopening and metadata verification under the same native runtime limits.
            with pymupdf.open() as probe:
                probe.new_page()
                probe.set_metadata({"title": "Local parser check"})
                probe.set_xml_metadata(
                    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                    '<rdf:Description xmlns:p="http://prismstandard.org/namespaces/basic/2.0/" '
                    'p:doi="10.9999/parser-check"/></rdf:RDF>'
                )
                checked = _inspect(probe.tobytes(), "10.9999/parser-check", "Local parser check")
            result = {"available": checked["doi"] == "10.9999/parser-check"}
        else:
            args = json.loads(sys.stdin.buffer.readline(16 * 1024))
            body = sys.stdin.buffer.read(MAX_PDF + 1)
            result = _inspect(body, args["doi"], args["title"], args.get("subject_citation"))
    except ArticleIdentityError as exc:
        result = {"error": exc.code}
    except (ET.ParseError, UnicodeError, zlib.error):
        result = {"error": _UNVERIFIED}
    except Exception:
        result = {"error": _INVALID}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


def _run_worker(payload, *, check_parser=False):
    if os.name != "posix":
        raise ArticleIdentityError(_UNAVAILABLE)
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
    if check_parser:
        argv.append("--check-parser")
    try:
        process = subprocess.run(
            argv,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            timeout=8,
            check=True,
        )
        result = json.loads(process.stdout)
    except OSError:
        raise ArticleIdentityError(_UNAVAILABLE) from None
    except (ValueError, subprocess.SubprocessError):
        raise ArticleIdentityError(_INVALID) from None
    if not isinstance(result, dict):
        raise ArticleIdentityError(_INVALID)
    if "error" in result:
        raise ArticleIdentityError(result["error"])
    return result


def require_identity_capability() -> None:
    """Prove the local PDF reader works before consuming a publisher attempt."""
    try:
        if _run_worker(b"", check_parser=True) == {"available": True}:
            return
    except ArticleIdentityError:
        pass
    raise ArticleIdentityError(_UNAVAILABLE)


def verify_article(body: bytes, doi: str, title: str, *, subject_citation: dict | None = None) -> dict:
    """Require agreeing document-level DOI and title; body text and filenames are never identifier sources."""
    if not isinstance(body, bytes) or len(body) > MAX_PDF or not body.startswith(b"%PDF-"):
        raise ArticleIdentityError(_INVALID)
    arguments = {"doi": _doi(doi), "title": _title(title)}
    if subject_citation is not None:
        validate_subject_citation(subject_citation)
        arguments["subject_citation"] = subject_citation
    header = json.dumps(arguments, ensure_ascii=False).encode("utf-8") + b"\n"
    return _run_worker(header + body)


if __name__ == "__main__":
    _worker()
