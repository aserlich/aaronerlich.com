#!/usr/bin/env python3
"""build-resume.py — build the short documents that sit beside the full CV:
the professional résumé, the short CV, and any private audience-specific
variants (international development, …).

Two source layers, as for the CV
--------------------------------
  Facts      _data/cv.yml, _data/lab.yml, Zotero (via cv-tag-proposal.yml).
             Dates, amounts, titles, coauthors, counts. Never retyped here.
  Framing    _data/resume.yml. Only what a résumé adds: the headline, profile
             bullets, rewritten experience bullets, and which cv.yml items each
             variant selects, in which order.

Strings in resume.yml may use {placeholders} that are filled from the facts at
build time, so counts never go stale ({n_peer_reviewed}, {n_phd}, …; the full
list is in facts()). They may also use *italic*, **bold** and [text](url).

Public vs private
-----------------
This repo is public. resume.yml holds only the public variants (they land in
files/ and so on the website). Audience-specific variants live in
_private/resume/*.yml, which is gitignored, use the same schema, and write their
PDFs into _private/resume/. A private file may add `experience:` entries and
`variants:`; it may not redefine a public variant. The script refuses to write
a private variant anywhere under files/ or docs/.

A variant may `extends: <variant>` (one level) to copy another and override
top-level keys, and `insert_sections: [{after: <title>, section: {...}}]` to add
sections to the inherited list without copying it, and
`replace_sections: {<title>: {...} | null}` to swap or drop one.

Usage
-----
  python3 scripts/build-resume.py                 # every variant, public + private
  python3 scripts/build-resume.py --public-only   # what the admin app's Rebuild runs
  python3 scripts/build-resume.py --only intl_dev
  python3 scripts/build-resume.py --keep          # keep the build dir (.tex, .log)
  python3 scripts/build-resume.py --list
"""
from __future__ import annotations

import argparse
import datetime
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
RESUME_YAML = REPO / "_data" / "resume.yml"
PRIVATE_DIR = REPO / "_private" / "resume"
STYLE = REPO / "_templates" / "resume-style.tex"
CV_YAML = REPO / "_data" / "cv.yml"
LAB_YAML = REPO / "_data" / "lab.yml"
PROPOSAL = REPO / "_data" / "cv-tag-proposal.yml"

# Reuse the PDF CV's LaTeX helpers (escaping, author lists, Zotero loading) so
# a publication reads the same way in both documents.
_spec = importlib.util.spec_from_file_location("cvlatex", REPO / "scripts" / "build-cv-latex.py")
cvl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cvl)
en = cvl.en
esc = cvl.tex_escape


class BuildError(Exception):
    pass


# ---------- facts ----------

_YEAR_RE = re.compile(r"(\d{4})")


def facts(cv: dict, lab: dict, proposal: dict) -> dict:
    """Every value a resume.yml string can interpolate. Add new ones here."""
    ment = cv.get("mentorship") or {}
    ma = ment.get("ma") or []
    phd = ment.get("phd") or []
    exp = cv.get("professional_experience") or []
    starts = [int(m.group(1)) for e in exp if (m := _YEAR_RE.search(str(e.get("dates", ""))))]
    countries = {f.get("place") for f in cv.get("field_research") or []}
    for e in exp:
        countries |= {c.strip() for c in str(e.get("locations") or "").split(",") if c.strip()}
    skills = cv.get("skills") or {}
    return {
        "n_peer_reviewed": len((proposal.get("sections") or {}).get("peer-reviewed") or []),
        "n_phd": len(phd),
        "n_ma": len(ma),
        "n_ma_supervised": sum("supervisor" in en(m.get("roles")).lower() for m in ma),
        "n_undergrad": len(ment.get("undergraduate") or []),
        "n_lab_current": len(lab.get("current_grad") or []) + len(lab.get("current_undergrad") or []),
        "n_lab_alumni": len(lab.get("alumni") or []),
        "years_experience": datetime.date.today().year - min(starts) if starts else "",
        "n_countries": len(countries - {None}),
        "languages": en(skills.get("languages")),
    }


class _Strict(dict):
    def __missing__(self, key):
        raise BuildError(f"unknown placeholder {{{key}}} — see facts() for the list")


# ---------- inline text ----------

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _marks(t: str) -> str:
    t = re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", t)
    return re.sub(r"\*(.+?)\*", r"\\textit{\1}", t)


def _plain(s: str) -> str:
    return _marks(cvl.tex_squotes(esc(s)))


def stop(s: str) -> str:
    """Close a title with a full stop unless it already ends in . ? or !"""
    return s if re.search(r"[.?!]\W*$", s) else s + "."


class Ctx:
    def __init__(self, cv, lab, proposal, zotero, library):
        self.cv, self.lab, self.proposal, self.zotero = cv, lab, proposal, zotero
        self.library = library
        self.facts = _Strict(facts(cv, lab, proposal))

    def text(self, s) -> str:
        """resume.yml prose -> LaTeX: placeholders, then escaping, then marks."""
        s = str(s).format_map(self.facts)
        out, pos = [], 0
        for m in _LINK_RE.finditer(s):
            out.append(_plain(s[pos:m.start()]))
            out.append(f"\\href{{{cvl.macro_url(m.group(2))}}}{{{_plain(m.group(1))}}}")
            pos = m.end()
        out.append(_plain(s[pos:]))
        return "".join(out)


# ---------- selection helpers ----------

def pick(items: list, keys: list, field, what: str) -> list:
    """Select cv.yml items by case-insensitive substring of `field`, in the
    order the keys are given. A key that matches nothing (or more than one
    item) is an error: a silent miss would drop a line from a document that
    gets circulated."""
    out = []
    for k in keys:
        hits = [it for it in items if k.lower() in field(it).lower()]
        if len(hits) != 1:
            names = [field(h)[:60] for h in hits]
            raise BuildError(f"{what}: '{k}' matched {len(hits)} items {names}")
        out.append(hits[0])
    return out


def dates(s) -> str:
    """'2010-2024' -> 2010–2024; open '2023–' -> 2023–present."""
    s = str(s or "").strip()
    s = re.sub(r"(\d{4})\s*[-–]\s*", r"\1–", s)
    if s.endswith("–"):
        s += "present"
    return esc(s)


def short_amount(a: str) -> str:
    """'CAD 2,498,266' -> 'CAD 2.5M'; 'CAD 70,413' -> 'CAD 70K'."""
    m = re.match(r"([A-Z]{3})\s*([\d,]+)", str(a or ""))
    if not m:
        return esc(a or "")
    cur, n = m.group(1), int(m.group(2).replace(",", ""))
    if n >= 1_000_000:
        v = f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{cur} {v}M"
    if n >= 1_000:
        return f"{cur} {round(n / 1000)}K"
    return f"{cur} {n}"


ROLE_NAMES = {"pi": "Principal Investigator", "co-pi": "Co-PI",
              "co-applicant": "Co-applicant", "co-investigator": "Co-investigator"}


# ---------- block renderers ----------
# Each takes (ctx, block-dict) and returns LaTeX. A section is a title plus one
# block (keys inline) or a list of `blocks:`.

def r_bullets(ctx, b):
    items = "\n".join(f"  \\item {ctx.text(x)}" for x in b["items"])
    return f"\\begin{{itemize}}\n{items}\n\\end{{itemize}}"


def r_text(ctx, b):
    return ctx.text(b["text"]) + "\\par"


def r_note(ctx, b):
    return f"\\vspace{{2pt}}\\note{{{ctx.text(b['text'])}}}\\par"


def _resolve_role(ctx, spec):
    """A role line in an experience entry: from cv.yml professional_experience
    (matched on role) or written out in full."""
    if "cv_experience" in spec:
        (e,) = pick(ctx.cv.get("professional_experience") or [], [spec["cv_experience"]],
                    lambda x: en(x.get("role")), "experience")
        return {
            "title": spec.get("title") or en(e.get("role")),
            "dates": spec.get("dates") or e.get("dates"),
            "where": spec.get("where", e.get("locations") or ""),
            "bullets": spec.get("bullets", [en(x) for x in e.get("bullets") or []]),
            "employer": en(e.get("employer")),
        }
    return {"title": spec["title"], "dates": spec.get("dates", ""),
            "where": spec.get("where", ""), "bullets": spec.get("bullets", []), "employer": ""}


def r_experience_entry(ctx, spec):
    """One organisation with one or more role lines. Bullets can sit under a
    role or under the organisation as a whole."""
    lines = []
    org = spec.get("org")
    roles = []
    if "cv_appointment" in spec:
        (a,) = pick(ctx.cv.get("academic_appointments") or [], [spec["cv_appointment"]],
                    lambda x: en(x.get("institution")), "appointment")
        org = org or en(a.get("institution"))
        for p in a.get("positions") or []:
            roles.append({"title": en(p.get("role")), "dates": p.get("dates"),
                          "where": "", "bullets": []})
        where = spec.get("where", a.get("location") or "")
    else:
        roles = [_resolve_role(ctx, r) for r in spec.get("roles") or []]
        org = org or (roles[0]["employer"] if roles else "")
        where = spec.get("where", "")
    lines.append(f"\\org{{{ctx.text(org)}}}{{{ctx.text(where)}}}")
    for r in roles:
        title = ctx.text(r["title"])
        if r["where"]:
            title += f"\\,\\,{{\\upshape\\color{{muted}}·\\,\\,{ctx.text(r['where'])}}}"
        lines.append(f"\\role{{{title}}}{{{dates(r['dates'])}}}")
        if r["bullets"]:
            lines.append(r_bullets(ctx, {"items": r["bullets"]}))
    if spec.get("bullets"):
        lines.append(r_bullets(ctx, {"items": spec["bullets"]}))
    return "\n".join(lines)


def _strip_bullets(spec):
    """compact: org and role lines only (the short CV's experience list)."""
    spec = {**spec, "bullets": []}
    if "roles" in spec:
        spec["roles"] = [{**r, "bullets": []} for r in spec["roles"]]
    return spec


def r_experience(ctx, b):
    out = []
    for item in b["items"]:
        if isinstance(item, str):
            item = {"id": item}
        base = ctx.library.get(item["id"])
        if base is None:
            raise BuildError(f"experience id '{item['id']}' not in resume.yml experience:")
        spec = {**base, **{k: v for k, v in item.items() if k != "id"}}
        if b.get("compact"):
            spec = _strip_bullets(spec)
        out.append(r_experience_entry(ctx, spec))
    return "\n".join(out)


def r_evaluations(ctx, b):
    evals = ctx.cv.get("professional_evaluations") or []
    chosen = evals if b.get("select") == "all" else pick(
        evals, b["select"], lambda x: en(x.get("title")), "evaluations")
    items = []
    for e in chosen:
        s = f"\\textit{{{stop(_plain(en(e.get('title'))))}}}"
        tail = [en(e.get("submitted_to")), str(e.get("year") or "")]
        tail = [esc(t) for t in tail if t]
        if tail:
            s += " " + ", ".join(tail) + "."
        if e.get("coauthors"):
            s += f" With {cvl.with_list(e['coauthors'])}."
        if e.get("notes"):
            s += f" {_plain(en(e['notes']))}."
        items.append(f"  \\item {s}")
    env = "itemize" if b.get("bullets") else "hanglist"
    return f"\\begin{{{env}}}\n" + "\n".join(items) + f"\n\\end{{{env}}}"


def r_testimony(ctx, b):
    items = []
    for t in ctx.cv.get("testimony") or []:
        title = _plain(en(t.get("title")))
        if t.get("url"):
            title = f"\\href{{{cvl.macro_url(t['url'])}}}{{{title}}}"
        lead = ctx.text(b["lead"]) + " " if b.get("lead") else ""
        items.append(f"  \\item {lead}``{title}.'' {_plain(en(t.get('venue')))}, "
                     f"{cvl.fmt_date(t.get('date'))}.")
    return "\\begin{itemize}\n" + "\n".join(items) + "\n\\end{itemize}"


def r_election_observation(ctx, b):
    obs = ((ctx.cv.get("other_service") or {}).get("election_observer")) or []
    body = "; ".join(_plain(en(o)) for o in obs)
    lead = ctx.text(b.get("lead", "International election observer:"))
    return f"\\begin{{itemize}}\n  \\item {lead} {body}.\n\\end{{itemize}}"


def r_field_research(ctx, b):
    fr = ctx.cv.get("field_research") or []
    body = "; ".join(f"{_plain(f.get('place'))} ({dates(f.get('years'))})" for f in fr)
    lead = ctx.text(b.get("lead", "Field research:"))
    return f"\\begin{{itemize}}\n  \\item {lead} {body}.\n\\end{{itemize}}"


def r_funding(ctx, b):
    grants = pick(ctx.cv.get("grants") or [], b["select"],
                  lambda x: en(x.get("title")), "funding")
    rows = []
    for g in grants:
        role = ROLE_NAMES.get(en(g.get("role")).lower(), en(g.get("role")))
        desc = f"\\textit{{{stop(_plain(en(g.get('title'))))}}} {_plain(en(g.get('agency')))}, {dates(g.get('year'))}"
        if role:
            desc += f". {esc(role)}"
        if g.get("notes") and b.get("notes", True):
            desc += f" ({_plain(en(g['notes']))})"
        rows.append(f"\\kvrow{{{short_amount(g.get('amount'))}}}{{{desc}.}}")
    return "\\begin{kvtable}[5.2em]\n" + "\n".join(rows) + "\n\\end{kvtable}"


def r_skills(ctx, b):
    rows = [f"\\kvrow{{{ctx.text(r['label'])}}}{{{ctx.text(r['text'])}}}" for r in b["rows"]]
    width = b.get("label_width", "7.2em")
    return f"\\begin{{kvtable}}[{width}]\n" + "\n".join(rows) + "\n\\end{kvtable}"


def r_publications(ctx, b):
    items = []
    for ck in b["citekeys"]:
        it = ctx.zotero.get(ck)
        if not it:
            raise BuildError(f"publications: citekey '{ck}' not in the Zotero export")
        title = stop(_plain(it.get("title") or ""))
        doi = cvl.normalize_doi(it.get("DOI") or "")
        url = it.get("URL") or (f"https://doi.org/{doi}" if doi else "")
        if url:
            title = f"\\href{{{cvl.macro_url(url)}}}{{{title}}}"
        venue = it.get("container-title") or it.get("collection-title") or ""
        s = f"{title} \\textit{{{esc(venue)}}} {cvl.get_year(it)}."
        co = cvl.fmt_authors_latex(it.get("author") or [])
        if co:
            s += f" With {esc(co)}" + ("" if co.endswith(".") else ".")  # "et al." ends with one
        items.append(f"  \\item {s}")
    out = "\\begin{hanglist}\n" + "\n".join(items) + "\n\\end{hanglist}"
    if b.get("count_line"):
        out += "\n\\nopagebreak\n" + r_note(ctx, {"text": b["count_line"]})
    return out


def r_education(ctx, b):
    excl = [x.lower() for x in b.get("exclude") or []]
    lines = []
    for inst in ctx.cv.get("education") or []:
        for d in inst.get("degrees") or []:
            deg = en(d.get("degree"))
            if any(x in deg.lower() for x in excl):
                continue
            lines.append(f"\\role{{\\upshape\\textbf{{{_plain(deg)}}}, "
                         f"{_plain(en(inst.get('institution')))}}}{{{esc(d.get('year'))}}}")
    return "\\vspace{1pt}\n" + "\n".join(lines)


def r_appointments(ctx, b):
    lines = []
    for a in ctx.cv.get("academic_appointments") or []:
        for p in a.get("positions") or []:
            lines.append(f"\\role{{\\upshape\\textbf{{{_plain(en(p.get('role')))}}}, "
                         f"{_plain(en(a.get('department')))}, {_plain(en(a.get('institution')))}}}"
                         f"{{{dates(p.get('dates'))}}}")
    for f in pick(ctx.cv.get("affiliations") or [], b.get("affiliations") or [],
                  lambda x: en(x.get("org")), "affiliations"):
        lines.append(f"\\role{{\\upshape {_plain(en(f.get('role')))}, {_plain(en(f.get('org')))}}}"
                     f"{{{dates(f.get('dates'))}}}")
    return "\\vspace{1pt}\n" + "\n".join(lines)


def r_teaching(ctx, b):
    inst = b.get("institution", "McGill")
    t = (ctx.cv.get("teaching") or {}).get("instructor") or {}
    rows = []
    for level in ("undergraduate", "graduate"):
        cs = [c for c in t.get(level) or [] if en(c.get("institution")) == inst]
        if cs:
            body = "; ".join(_plain(en(c.get("course"))) for c in cs)
            rows.append(f"\\kvrow{{{level.capitalize()}}}{{{body}}}")
    return "\\begin{kvtable}[7.8em]\n" + "\n".join(rows) + "\n\\end{kvtable}"


def r_software(ctx, b):
    items = []
    for s in ctx.cv.get("software") or []:
        name = f"\\textbf{{{esc(s.get('name'))}}}"
        if s.get("url"):
            name = f"\\href{{{cvl.macro_url(s['url'])}}}{{{name}}}"
        line = f"{name}: {_plain(en(s.get('description')))}"
        if s.get("coauthors"):
            line += f" With {cvl.with_list(s['coauthors'])}."
        items.append(f"  \\item {line}")
    return "\\begin{itemize}\n" + "\n".join(items) + "\n\\end{itemize}"


RENDERERS = {
    "bullets": r_bullets, "text": r_text, "note": r_note,
    "experience": r_experience, "evaluations": r_evaluations,
    "testimony": r_testimony, "election_observation": r_election_observation,
    "field_research": r_field_research, "funding": r_funding, "skills": r_skills,
    "publications": r_publications, "education": r_education,
    "appointments": r_appointments, "teaching": r_teaching, "software": r_software,
}


# ---------- document ----------

def masthead(ctx, variant) -> str:
    cv = ctx.cv
    c = cv.get("contact") or {}
    # resume.yml's top-level contact:, then the variant's own contact: (e.g. a
    # different email) on top. cv.yml supplies anything neither sets.
    contact = {**ctx.facts_contact, **(variant.get("contact") or {})}
    parts = []
    if contact.get("location"):
        parts.append(esc(contact["location"]))
    email = contact.get("email") or c.get("email")
    if email:
        parts.append(f"\\href{{mailto:{email}}}{{{esc(email)}}}")
    # phone: true = cv.yml's office phone, false = none, a string = that number
    phone = contact.get("phone", True)
    if phone is True:
        phone = c.get("phone")
    if phone:
        parts.append(esc(phone))
    web = str(c.get("web") or "").replace("www.", "")
    if web:
        parts.append(f"\\href{{https://{web}}}{{{esc(web)}}}")
    if contact.get("linkedin"):
        li = str(contact["linkedin"]).replace("https://", "").replace("www.", "")
        parts.append(f"\\href{{https://www.{li}}}{{{esc(li)}}}")
    parts = [f"\\mbox{{{x}}}" for x in parts]   # wrap between items, never inside one
    sep = "\\,\\,\\textcolor{accent}{·}\\,\\,"
    return (f"\\masthead{{{esc(en((cv.get('meta') or {}).get('name')))}}}"
            f"{{{ctx.text(variant['headline'])}}}{{{sep.join(parts)}}}")


def render_document(ctx, name, variant) -> str:
    body = [masthead(ctx, variant)]
    for sec in variant["sections"]:
        if sec.get("title"):
            body.append(f"\\section{{{ctx.text(sec['title'])}}}")
        blocks = sec.get("blocks") or [sec]
        for b in blocks:
            kind = b.get("type")
            if kind not in RENDERERS:
                raise BuildError(f"{name}: unknown block type '{kind}'")
            body.append(RENDERERS[kind](ctx, b))
    today = datetime.date.today()
    return "\n".join([
        "\\documentclass[10pt]{article}",
        f"\\newcommand{{\\resumename}}{{{esc(en((ctx.cv.get('meta') or {}).get('name')))}}}",
        f"\\newcommand{{\\resumedoclabel}}{{{esc(variant.get('doc_label', 'Résumé'))}}}",
        f"\\newcommand{{\\resumedate}}{{{today.strftime('%B')} {today.year}}}",
        "\\input{resume-style}",
        "\\begin{document}",
        *body,
        "\\end{document}",
        "",
    ])


def compile_pdf(tex: str, out: Path, max_pages: int | None, keep: bool) -> tuple[bool, str]:
    build = Path(tempfile.mkdtemp(prefix="resume-"))
    try:
        shutil.copy(STYLE, build / "resume-style.tex")
        (build / "resume.tex").write_text(tex, encoding="utf-8")
        for _ in (1, 2):                 # lastpage needs the second pass
            subprocess.run(["xelatex", "-interaction=nonstopmode", "-halt-on-error", "resume.tex"],
                           cwd=build, capture_output=True, text=True)
        log = (build / "resume.log").read_text(errors="ignore") if (build / "resume.log").exists() else ""
        errs = [l for l in log.splitlines() if l.startswith("!")]
        pdf = build / "resume.pdf"
        if errs or not pdf.is_file():
            keep = True
            return False, "LaTeX errors:\n  " + "\n  ".join(errs[:8]) + f"\n  build dir: {build}"
        m = re.search(r"Output written on resume\.pdf \((\d+) page", log)
        pages = int(m.group(1)) if m else 0
        overfull = len(re.findall(r"^Overfull \\hbox", log, flags=re.M))
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(pdf, out)
        msg = f"{pages} page(s)"
        if overfull:
            msg += f", {overfull} overfull line(s)"
        if max_pages and pages > max_pages:
            msg += f"  !! over the {max_pages}-page limit — trim resume.yml"
        if keep:
            msg += f"\n    build dir: {build}"
        return True, msg
    finally:
        if not keep:
            shutil.rmtree(build, ignore_errors=True)


# ---------- loading ----------

def load_all(public_only: bool):
    spec = yaml.safe_load(RESUME_YAML.read_text(encoding="utf-8")) or {}
    library = dict(spec.get("experience") or {})
    variants = {k: {**v, "_private": False} for k, v in (spec.get("variants") or {}).items()}
    if not public_only and PRIVATE_DIR.is_dir():
        for f in sorted(PRIVATE_DIR.glob("*.yml")):
            p = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            library.update(p.get("experience") or {})
            for k, v in (p.get("variants") or {}).items():
                if k in variants:
                    raise BuildError(f"{f.name}: variant '{k}' already defined in resume.yml")
                if "output" not in v:
                    raise BuildError(f"{f.name}: variant '{k}' needs its own output:")
                variants[k] = {**v, "_private": True, "_file": f.name}
    # `extends: <variant>` copies that variant and overrides the keys given, so
    # a private copy (e.g. the professional résumé with another email) follows
    # every later edit to the original. One level only.
    for k, v in list(variants.items()):
        base = v.get("extends")
        if not base:
            continue
        if base not in variants or variants[base].get("extends"):
            raise BuildError(f"variant '{k}': cannot extend '{base}'")
        merged = {**variants[base], **v}
        merged.pop("extends")
        variants[k] = merged
    # `insert_sections: [{after: <section title>, section: {...}}]` splices extra
    # sections into the (possibly inherited) list without copying all of it.
    # `replace_sections: {<title>: {...} | null}` swaps (or drops, with null) an
    # inherited section by title.
    for k, v in variants.items():
        inserts = v.pop("insert_sections", None) or []
        replaces = v.pop("replace_sections", None) or {}
        if not inserts and not replaces:
            continue
        sections = list(v.get("sections") or [])
        for title, new in replaces.items():
            titles = [s.get("title") for s in sections]
            if title not in titles:
                raise BuildError(f"variant '{k}': replace_sections '{title}' "
                                 f"matches no section (have: {titles})")
            i = titles.index(title)
            if new is None:
                del sections[i]
            else:
                sections[i] = new
        for ins in inserts:
            titles = [s.get("title") for s in sections]
            if ins.get("after") not in titles:
                raise BuildError(f"variant '{k}': insert_sections after '{ins.get('after')}' "
                                 f"matches no section (have: {titles})")
            sections.insert(titles.index(ins["after"]) + 1, ins["section"])
        v["sections"] = sections
    return spec, library, variants


def out_path(name, v) -> Path:
    if v["_private"]:
        p = (PRIVATE_DIR / v["output"]).resolve()
        for public in (REPO / "files", REPO / "docs"):
            if p.is_relative_to(public.resolve()):
                raise BuildError(f"{name}: private variant may not write into {public.name}/")
        if not p.is_relative_to(PRIVATE_DIR.resolve()):
            raise BuildError(f"{name}: private output must stay inside _private/resume/")
        return p
    p = (REPO / v["output"]).resolve()
    if not p.is_relative_to((REPO / "files").resolve()):
        raise BuildError(f"{name}: public output must be under files/")
    return p


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", action="append", help="build just this variant (repeatable)")
    ap.add_argument("--public-only", action="store_true", help="skip _private/resume/")
    ap.add_argument("--keep", action="store_true", help="keep the LaTeX build dir")
    ap.add_argument("--list", action="store_true", help="list variants and exit")
    a = ap.parse_args()

    if not shutil.which("xelatex"):
        sys.exit("xelatex not found. TinyTeX/MacTeX must be on PATH.")
    try:
        spec, library, variants = load_all(a.public_only)
    except BuildError as e:
        sys.exit(f"resume.yml: {e}")

    if a.list:
        for k, v in variants.items():
            tag = f"private ({v['_file']})" if v["_private"] else "public"
            print(f"  {k:14s} {tag:28s} -> {v['output']}")
        return 0

    cv = yaml.safe_load(CV_YAML.read_text(encoding="utf-8"))
    lab = yaml.safe_load(LAB_YAML.read_text(encoding="utf-8"))
    proposal = yaml.safe_load(PROPOSAL.read_text(encoding="utf-8"))
    ctx = Ctx(cv, lab, proposal, cvl.load_zotero_by_citekey(), library)
    ctx.facts_contact = spec.get("contact") or {}

    names = a.only or list(variants)
    failed = 0
    for name in names:
        if name not in variants:
            print(f"  {name}: no such variant (try --list)")
            failed += 1
            continue
        v = variants[name]
        try:
            out = out_path(name, v)
            tex = render_document(ctx, name, v)
        except BuildError as e:
            print(f"  {name:14s} FAILED  {e}")
            failed += 1
            continue
        ok, msg = compile_pdf(tex, out, v.get("max_pages"), a.keep)
        shown = out.relative_to(REPO)
        print(f"  {name:14s} {'ok    ' if ok else 'FAILED'}  {shown}  {msg}")
        failed += not ok
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
