#!/usr/bin/env python3
"""Agenoia Memory Writer — production PM email-ingestor (9 stages).

Vendored fork module: live source of truth. Benchmarks and the Dream tool
run THIS version via: python3 -m nanobot.agent.tools.agenoia_writer

    Stage 0  INGEST      history.jsonl -> documents (idempotent)
    Stage 1  CLEAN       strip sigs/quotes/disclaimers; thread grouping
    Stage 2  EXTRACT     LLM -> typed JSON (entities + statements)
    Stage 3  RESOLVE     entity resolution vs memory + live ]po[
    Stage 4  CLASSIFY    epistemic class, volatility, stakes
    Stage 5  RECONCILE   conflict / supersede / merge decisions
    Stage 6  ADMIT       precision gate, budget, review-queue triage
    Stage 7  WRITE       items + rels + evidences (+ embeddings later)
    Stage 8  OPERATE     open loops, metrics, incremental cursor

Design boundaries (the extractor follows these):
  * Raw spans of a source are NEVER items — they become ag_memory_evidences
    (evidence_object_id / evidence_url + contribution_md quoting the span).
  * Claims become statement ag_memory_items: full text in item_md (the text
    is the authority), only queryable / independently-superseddable /
    identity-resolving / multi-hop structure is lifted out: time anchors
    (valid_from), participants (rels), statement type
    (evidence_statement_type_id on the Content evidence), is-about links.
  * Entities are never created inline from a statement; they go through
    RESOLVE (link, create, or review-queue). Merges are same-as rels,
    never deletions.
  * Do not invent structure the text does not warrant; when unsure put it
    in item_md and skip the rel.

Sources
    --source history <path>   ingest a history.jsonl session log (default)
    --source history <path>   benchmark mode: consume a history.jsonl
                              (combine with --bench for wipe+rebuild)

Storage backends:
    psql (default)  via the projop psql wrapper (po52dev, dev-box only)
    rest            intranet-rest over HTTP, selected automatically when
                    PO_BASE_URL is set; needs PO_REST_USER_ID + PO_REST_TOKEN
                    (a provisioned auto-login token). Intended for Nanobot
                    containers without DB access; REST errors are raised with
                    the server message so they show up in docker logs.

Usage:
    python3 agenoia_writer.py --source history ~/bench/ws/memory/history.jsonl --workspace ws
    python3 agenoia_writer.py --source history ~/bench/ws/memory/history.jsonl --bench
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import subprocess
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlencode
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

# psql access is env-driven (portability rule: no instance names, no fixed
# paths). AGENOIA_PROJOP may point at an instance psql wrapper; otherwise a
# plain `psql` on PATH is used with the PG* environment as-is.
_PROJOP_ENV = os.environ.get("AGENOIA_PROJOP", "")


def _psql_cmd():
    if _PROJOP_ENV and os.path.exists(_PROJOP_ENV):
        return ["bash", _PROJOP_ENV]
    psql = shutil.which("psql")
    if not psql:
        raise RuntimeError("no psql access: set AGENOIA_PROJOP or install psql "
                           "with PGHOST/PGUSER/PGDATABASE in the environment")
    return [psql]

# --------------------------------------------------------------------------
# Live-verified category ids (im_categories on po52dev)
# --------------------------------------------------------------------------
MEM_TYPE_DEFAULT = 110100
MEM_STATUS_ACTIVE = 110400

IT_DEFAULT = 110700
IT_PERSON = 111402
IT_ORG = 111404
IT_GROUP = 111406
IT_PROJECT = 111408
IT_DOC = 111412
IT_DELIVERABLE = 111416
IT_TOPIC = 111418
IT_AGREEMENT = 111420
ITEM_STATUS_ACTIVE = 110600
ITEM_STATUS_CANDIDATE = 110606
ITEM_STATUS_SUSPENDED = 110608
ITEM_STATUS_SUPERSEDED = 110610
ITEM_STATUS_REVIEW = 110612
ITEM_STATUS_ARCHIVED = 110604

REL_WORKS_FOR = 111626
REL_MEMBER_OF = 111628
REL_LEADS = 111630
REL_OWNS = 111632
REL_RESPONSIBLE_FOR = 111634
REL_COMMITTED_TO = 111636
REL_ASSIGNED_TO = 111638
REL_DEPENDS_ON = 111640
REL_BLOCKED_BY = 111642
REL_SUPERSEDES = 111644
REL_RESOLVES = 111646
REL_RESPONDS_TO = 111648
REL_WEAKENS = 111650
REL_QUALIFIES = 111652
REL_IS_ABOUT = 111654
REL_ASKS_ABOUT = 111656
REL_PARTICIPATES_IN = 111658
REL_CONTRADICTS = 110814
REL_SAME_AS = 110818  # live-verified 2026-11-07 (110812 is 'precedes')
REL_STATUS_ACTIVE = 110900
REL_STATUS_DELETED = 110902

EV_CHAT_MESSAGE = 111102
EV_REST_FETCHED = 111104
EV_EXTERNAL_DOC = 111106
EV_USER_ASSERTED = 111108
EV_AGENT_DEDUCED = 111112
EV_IMPORTED = 111114
EV_STATUS_ACTIVE = 111200
EV_FIELD_CONTENT = 111300
EV_FIELD_CONFIDENCE = 111302
EV_FIELD_STAKES = 111304

ST_STATEMENT = 111500
ST_COMMITMENT = 111502
ST_EXPECTATION = 111504
ST_DECISION = 111506
ST_ISSUE = 111508
ST_RISK = 111510
ST_QUESTION = 111512
ST_EVENT = 111514
ST_METRIC = 111516
ST_PREFERENCE = 111518
ST_ASSUMPTION = 111520

STATEMENT_TYPES = {
    "statement": ST_STATEMENT, "commitment": ST_COMMITMENT,
    "expectation": ST_EXPECTATION, "decision": ST_DECISION,
    "issue": ST_ISSUE, "risk": ST_RISK, "question": ST_QUESTION,
    "event": ST_EVENT, "metric": ST_METRIC, "preference": ST_PREFERENCE,
    "assumption": ST_ASSUMPTION,
}

ENTITY_TYPES = {
    "person": IT_PERSON, "organization": IT_ORG, "group": IT_GROUP,
    "project": IT_PROJECT, "document": IT_DOC, "deliverable": IT_DELIVERABLE,
    "topic": IT_TOPIC,
}

REL_LABELS = {
    "committed-to": REL_COMMITTED_TO, "assigned-to": REL_ASSIGNED_TO,
    "responsible-for": REL_RESPONSIBLE_FOR, "owns": REL_OWNS,
    "leads": REL_LEADS, "works-for": REL_WORKS_FOR,
    "member-of": REL_MEMBER_OF, "depends-on": REL_DEPENDS_ON,
    "blocked-by": REL_BLOCKED_BY, "participates-in": REL_PARTICIPATES_IN,
    "is-about": REL_IS_ABOUT, "asks-about": REL_ASKS_ABOUT,
}

RELIABILITY_BY_ROLE = {"pm": 0.9, "domain_expert": 0.8, "cross_domain": 0.5, "hearsay": 0.4}

RESOLVE_TOP_SCORE = 0.75
RESOLVE_MARGIN = 0.25

# Notability (Wikipedia-style admission gate): entity items are admitted at
# Active for high-prior types; every other type starts as Candidate (110606)
# and is promoted to Active once NOTABILITY_MIN_COVERAGE independent active
# statements reference it (promote_candidates). Candidate items stay out of
# retrieval; their names remain findable inside the statement texts.
NOTABILITY_MIN_COVERAGE = 2
HIGH_PRIOR_ENTITY_TYPES = {"organization", "group", "project",
                           "document", "deliverable"}
ENTITY_ITEM_TYPES = [IT_DEFAULT, IT_PERSON, IT_ORG, IT_GROUP, IT_PROJECT,
                     IT_DOC, IT_DELIVERABLE, IT_TOPIC, IT_AGREEMENT]

STORE = None  # storage backend, set in main(): SqlStore or RestStore


def q(s):
    """Escape a string literal for SQL."""
    return "'" + str(s).replace("'", "''") + "'"


def qjson(obj):
    """Escape a JSON payload as a psql jsonb literal."""
    return q(json.dumps(obj, ensure_ascii=False)) + "::jsonb"


def run_sql(sql):
    args = _psql_cmd() + ["-X", "-P", "pager=off", "-At", "-c", sql]
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"psql failed ({r.returncode}): {r.stderr.strip()}")
    return r.stdout.strip()


def new_id(fname, sql):
    """Run a constructor and extract the returned integer id."""
    out = run_sql(sql)
    nums = re.findall(r"\b(\d{3,})\b", out)
    if not nums:
        raise RuntimeError(f"{fname} returned no id: {out!r}")
    return int(nums[-1])


def qts(datestr):
    """RFC2822 / ISO date string -> quoted timestamptz literal or null."""
    s = _iso(datestr)
    return q(s) if s else "null"


def _iso(datestr):
    """RFC2822 / ISO date string -> ISO string, or None if unparseable."""
    if not datestr:
        return None
    try:
        return email.utils.parsedate_to_datetime(datestr).isoformat()
    except Exception:
        try:
            return datetime.fromisoformat(datestr).isoformat()
        except Exception:
            return None


# --------------------------------------------------------------------------
# Storage backends
# --------------------------------------------------------------------------
# STORE (module global, set in main()) implements the narrow interface used
# by the pipeline: memory_id_by_name, create_memory, delete_memory,
# known_entities, candidate_items, po_project_id, po_party_id,
# statements_about, coverage, create_item, update_item, create_rel,
# create_evidence, open_loop_count.
#
# SqlStore = direct psql (dev box). RestStore = intranet-rest over HTTP
# (production containers without DB access). Both raise on failure with the
# server message so problems (auth, permissions, schema) end up visibly in
# the writer's output — and, when run inside a Nanobot container, in the
# container's docker logs.

class SqlStore:
    """psql via the projop wrapper (po52dev; dev-box only)."""

    def memory_id_by_name(self, name):
        out = run_sql(f"select memory_id from ag_memories where memory_name = {q(name)}")
        return int(out.strip()) if out.strip().isdigit() else None

    def create_memory(self, name):
        return new_id("ag_memory__new",
            "select ag_memory__new(null,'ag_memory',now(),null,null,null,"
            f"{q(name)},{MEM_TYPE_DEFAULT},{MEM_STATUS_ACTIVE})")

    def delete_memory(self, mid):
        return run_sql(f"select ag_memory__delete({mid})")

    def known_entities(self, memory_id):
        rows = run_sql(
            "select item_id, item_title, coalesce(item_data->>'kind','topic'),"
            " coalesce(item_data->'aliases','[]'::jsonb)::text"
            f" from ag_memory_items where memory_id = {memory_id}"
            f" and item_status_id = {ITEM_STATUS_ACTIVE}"
            " and item_type_id in (" + ",".join(str(t) for t in ENTITY_ITEM_TYPES) + ")")
        out = []
        for line in rows.splitlines():
            if not line.strip():
                continue
            iid, _, rest = line.partition("|")
            title, _, rest2 = rest.partition("|")
            kind, _, aliases_json = rest2.partition("|")
            try:
                aliases = json.loads(aliases_json)
            except Exception:
                aliases = []
            out.append((int(iid), title.strip(), kind, aliases))
        return out

    def candidate_items(self, label, ids):
        conds = [f"item_data->'ids'->>'{k}' = {q(v)}" for k, v in (ids or {}).items() if v]
        conds.append(f"lower(item_title) like lower({q(label)})")
        out = []
        for row in run_sql("select item_id, item_title from ag_memory_items where ("
                           + " or ".join(conds) + ") and item_status_id = "
                           f"{ITEM_STATUS_ACTIVE}").splitlines():
            if row.strip():
                iid, _, title = row.partition("|")
                out.append((int(iid), title.strip()))
        return out

    def po_project_id(self, key, label):
        sql = (f"select project_id from im_projects where project_nr = {q(key)}"
               if key else
               f"select project_id from im_projects where "
               f"lower(project_name) like lower({q(label)}) limit 1")
        out = run_sql(sql).splitlines()
        return int(out[0]) if out and out[0].strip().isdigit() else None

    def po_party_id(self, email_addr):
        out = run_sql(f"select party_id from parties where lower(email) = {q(email_addr.lower())}").splitlines()
        return int(out[0]) if out and out[0].strip().isdigit() else None

    def statements_about(self, ent_ids):
        """Old statement items about the same entities: is-about rels point
        statement(1) -> entity(2), so a predecessor is object_id_one of a rel
        whose object_id_two is one of our entity ids. (ag_rels carries its
        endpoints on acs_rels — see data-model landmine notes.)"""
        about = ",".join(str(i) for i in ent_ids if i) or "0"
        out = []
        for row in run_sql(
                "select ar.object_id_one, i.item_md from ag_rels r "
                "join acs_rels ar on ar.rel_id = r.rel_id "
                "join ag_memory_items i on i.item_id = ar.object_id_one "
                f"where r.rel_type_id = {REL_IS_ABOUT} and ar.object_id_two in ({about}) "
                f"and r.rel_status_id = {REL_STATUS_ACTIVE}").splitlines():
            if row.strip():
                iid, _, md = row.partition("|")
                out.append((int(iid), md))
        return out

    def coverage(self, item_id, rel_type_id):
        out = run_sql(
            "select count(*) from ag_rels r join acs_rels ar on ar.rel_id = r.rel_id "
            f"where r.rel_type_id = {rel_type_id} and ar.object_id_two = {item_id} "
            f"and r.rel_status_id = {REL_STATUS_ACTIVE}")
        try:
            return int(out.splitlines()[-1].split("|")[0])
        except (IndexError, ValueError):
            return 0

    def create_item(self, memory_id, title, type_id, status_id, md):
        return new_id("ag_memory_item__new",
            "select ag_memory_item__new(null,'ag_memory_item',now(),null,null,null,"
            f"{memory_id},{q(title)},{type_id},{status_id},{q(md)})")

    def item_md(self, item_id):
        out = run_sql(f"select coalesce(item_md,'') from ag_memory_items "
                      f"where item_id = {item_id}")
        return out or None

    def update_item(self, item_id, item_data=None, valid_from=None,
                    item_status_id=None, item_md=None):
        sets = []
        if item_data is not None:
            sets.append(f"item_data = {qjson(item_data)}")
        if valid_from is not None:
            sets.append(f"valid_from = coalesce({qts(valid_from)}, now())")
        if item_status_id is not None:
            sets.append(f"item_status_id = {item_status_id}")
        if item_md is not None:
            sets.append(f"item_md = {q(item_md)}")
        if sets:
            run_sql(f"update ag_memory_items set {', '.join(sets)} where item_id = {item_id}")

    def create_rel(self, one, two, rel_type_id, reasoning):
        rid = new_id("ag_rel__new",
            f"select ag_rel__new(null,null,{one},{two},null,null,null,{rel_type_id},{REL_STATUS_ACTIVE})")
        run_sql(f"update ag_rels set reasoning_md = {q(reasoning)} where rel_id = {rid}")
        return rid

    def create_evidence(self, target_id, field_id, evidence_object_id=None,
                        evidence_url=None, extras=None):
        eid = new_id("ag_memory_evidence__new",
            "select ag_memory_evidence__new(null,'ag_memory_evidence',now(),null,null,null,"
            f"{target_id},{field_id},{EV_IMPORTED},{EV_STATUS_ACTIVE},"
            f"{evidence_object_id or 'null'},{q(evidence_url) if evidence_url else 'null'})")
        ex = extras or {}
        sets = []
        if ex.get("statement_type") is not None:
            sets.append(f"evidence_statement_type_id = {ex['statement_type']}")
        if ex.get("reliability") is not None:
            sets.append(f"evidence_reliability = {ex['reliability']}")
        if ex.get("value_num") is not None:
            sets.append(f"evidence_value_num = {ex['value_num']}")
        if ex.get("stated_at"):
            sets.append(f"stated_at = {qts(ex['stated_at'])}")
        if ex.get("quote"):
            sets.append(f"quote_text = {q(ex['quote'][:1000])}")
        if ex.get("raw"):
            sets.append(f"evidence_raw_text = {q(ex['raw'])}")
        if ex.get("locator"):
            sets.append(f"locator = {q(ex['locator'])}")
        if ex.get("contribution"):
            sets.append(f"contribution_md = {q(ex['contribution'])}")
        if ex.get("retrieved_at"):
            sets.append(f"retrieved_at = {qts(ex['retrieved_at'])}")
        if sets:
            run_sql(f"update ag_memory_evidences set {', '.join(sets)} where evidence_id = {eid}")
        return eid

    def open_loop_count(self):
        out = run_sql(
            "select count(*) from ag_memory_items "
            "where item_data->>'kind' = 'statement' and item_title like 'OPEN:%' "
            f"and item_status_id = {ITEM_STATUS_ACTIVE}")
        try:
            return int(out.splitlines()[-1].split("|")[0])
        except (IndexError, ValueError):
            return 0


class RestStore:
    """intranet-rest over HTTP, for containers without DB access.

    Credentials come from the PO_* environment: PO_BASE_URL (e.g.
    http://host.docker.internal:8000), PO_REST_USER_ID + PO_REST_TOKEN (a
    provisioned auto-login token), optional PO_REST_HOST (Host-header
    override, needed behind name-based vhosts). The service account must not
    be a guest; ag_* permission checks only block guests. Every REST failure
    raises with the HTTP status and the server message so that auth /
    permission / schema problems are visible in docker logs instead of being
    swallowed."""

    PAGE = 1000

    def __init__(self, base_url, user_id, token, host=None):
        self.base = (base_url or "").rstrip("/")
        self.uid = str(user_id or "")
        self.token = token or ""
        self.host = host or None
        self._items = []          # item cache for lookups within one run
        self._items_loaded = False

    # -- HTTP ------------------------------------------------------------
    def _req(self, method, otype, oid=None, params=None, payload=None):
        p = {"auto_login_user_id": self.uid, "auto_login": self.token,
             "format": "json"}
        p.update(params or {})
        where = otype + (("/" + str(oid)) if oid is not None else "")
        url = self.base + "/intranet-rest/" + where + "?" + urlencode(p)
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if self.host:
            headers["Host"] = self.host
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                out = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            msg = ""
            try:
                msg = (json.loads(e.read() or b"{}").get("message") or "")[:300]
            except Exception:
                pass
            raise RuntimeError(
                f"REST {method} {where}: HTTP {e.code}: {msg or '(no body)'}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"REST {method} {where}: {e.reason}")
        if not out.get("success"):
            raise RuntimeError(
                f"REST {method} {where}: {(out.get('message') or '(no message)')[:300]}")
        return out

    def _list(self, otype, query=None):
        rows, at = [], 0
        while True:
            params = {"start_at": str(at), "limit": str(self.PAGE)}
            if query:
                params["query"] = query
            data = self._req("GET", otype, params=params).get("data") or []
            rows += data
            if len(data) < self.PAGE:
                break
            at += self.PAGE
        return rows

    @staticmethod
    def _first_id(out):
        data = out.get("data") or []
        if not data:
            raise RuntimeError("REST create returned no data")
        for key in ("id", "rest_oid", "memory_id", "item_id",
                    "evidence_id", "rel_id"):
            v = data[0].get(key)
            if v:
                return int(v)
        raise RuntimeError(f"REST create returned no id in {sorted(data[0])[:8]}")

    # -- item cache ------------------------------------------------------
    def _ensure_items(self):
        if self._items_loaded:
            return
        for row in self._list("ag_memory_item"):
            try:
                self._items.append({
                    "item_id": int(row.get("item_id") or row.get("id") or 0),
                    "memory_id": (int(row["memory_id"])
                                  if row.get("memory_id") else None),
                    "item_title": row.get("item_title") or "",
                    "item_type_id": int(row.get("item_type_id") or 0),
                    "item_status_id": int(row.get("item_status_id") or 0),
                    "item_md": row.get("item_md") or "",
                    "item_data": row.get("item_data") or "",
                })
            except Exception as e:
                raise RuntimeError(f"REST item cache: unparseable row ({e})")
        self._items_loaded = True

    def _cache_add(self, item_id, memory_id, title, type_id, status_id, md):
        self._items.append({"item_id": item_id, "memory_id": memory_id,
                            "item_title": title, "item_type_id": type_id,
                            "item_status_id": status_id, "item_md": md,
                            "item_data": ""})

    # -- interface -------------------------------------------------------
    def memory_id_by_name(self, name):
        data = self._req("GET", "ag_memory",
                         params={"query": f"memory_name={q(name)}"}).get("data") or []
        return int(data[0]["id"]) if data else None

    def create_memory(self, name):
        return self._first_id(self._req("POST", "ag_memory",
                                        payload={"memory_name": name}))

    def delete_memory(self, mid):
        raise RuntimeError("--bench wipe needs the psql store: the REST "
                           "DELETE fallback is not deployed on this server")

    def known_entities(self, memory_id):
        self._ensure_items()
        out = []
        for r in self._items:
            if (r["item_status_id"] == ITEM_STATUS_ACTIVE
                    and r["item_type_id"] in ENTITY_ITEM_TYPES
                    and r["memory_id"] in (memory_id, None)):
                kind, aliases = "topic", []
                try:
                    data = json.loads(r["item_data"]) if r["item_data"] else {}
                    kind = data.get("kind") or kind
                    aliases = data.get("aliases") or []
                except Exception:
                    pass
                out.append((r["item_id"], r["item_title"].strip(), kind, aliases))
        return out

    def candidate_items(self, label, ids):
        self._ensure_items()
        out = []
        for r in self._items:
            if r["item_status_id"] != ITEM_STATUS_ACTIVE:
                continue
            match = r["item_title"].strip().lower() == label.strip().lower()
            if not match:
                try:
                    item_ids = json.loads(r["item_data"]).get("ids") or {} \
                        if r["item_data"] else {}
                except Exception:
                    item_ids = {}
                for k, v in (ids or {}).items():
                    if v and item_ids.get(k) == v:
                        match = True
            if match:
                out.append((r["item_id"], r["item_title"].strip()))
        return out

    def po_project_id(self, key, label):
        # REST query parser rejects ILIKE; use lower()+like (also matches
        # partial names, which is what the caller wants)
        query = (f"project_nr={q(key)}" if key else
                 f"lower(project_name) like lower({q(label)})")
        data = self._req("GET", "im_project",
                         params={"query": query}).get("data") or []
        return int(data[0]["id"]) if data else None

    def po_party_id(self, email_addr):
        # columns= whitelist is mandatory on user selects (exposes password)
        data = self._req("GET", "user",
                         params={"query": f"lower(email)={q(email_addr.lower())}",
                                 "columns": "id"}).get("data") or []
        return int(data[0]["id"]) if data else None

    def statements_about(self, ent_ids):
        out = []
        for ent in sorted({i for i in ent_ids if i}):
            query = (f"rel_type_id={REL_IS_ABOUT} and object_id_two={ent} "
                     f"and rel_status_id={REL_STATUS_ACTIVE}")
            for rel in self._req("GET", "ag_rel",
                                 params={"query": query}).get("data") or []:
                one = int(rel["object_id_one"])
                out.append((one, self.item_md(one)))
        return out

    def coverage(self, item_id, rel_type_id):
        query = (f"rel_type_id={rel_type_id} and object_id_two={item_id} "
                 f"and rel_status_id={REL_STATUS_ACTIVE}")
        return len(self._req("GET", "ag_rel",
                             params={"query": query}).get("data") or [])

    def item_md(self, item_id):
        self._ensure_items()
        for r in self._items:
            if r["item_id"] == item_id:
                return r["item_md"]
        row = (self._req("GET", "ag_memory_item", oid=item_id).get("data") or [{}])[0]
        md = row.get("item_md") or ""
        self._cache_add(item_id,
                        int(row["memory_id"]) if row.get("memory_id") else None,
                        row.get("item_title") or "",
                        int(row.get("item_type_id") or 0),
                        int(row.get("item_status_id") or 0), md)
        return md

    def create_item(self, memory_id, title, type_id, status_id, md):
        out = self._req("POST", "ag_memory_item", payload={
            "memory_id": memory_id, "item_title": title,
            "item_type_id": type_id, "item_status_id": status_id,
            "item_md": md})
        iid = self._first_id(out)
        self._cache_add(iid, memory_id, title, type_id, status_id, md)
        return iid

    def update_item(self, item_id, item_data=None, valid_from=None,
                    item_status_id=None, item_md=None):
        payload = {}
        if item_data is not None:
            # The deployed REST layer cannot serialize nested JSON objects
            # into a jsonb column; passing a JSON *string* works.
            payload["item_data"] = (json.dumps(item_data, ensure_ascii=False)
                                    if isinstance(item_data, (dict, list))
                                    else item_data)
        if valid_from is not None:
            s = _iso(valid_from)
            payload["valid_from"] = s or datetime.now(timezone.utc).isoformat()
        if item_status_id is not None:
            payload["item_status_id"] = item_status_id
        if item_md is not None:
            payload["item_md"] = item_md
        if payload:
            self._req("PUT", "ag_memory_item", oid=item_id, payload=payload)

    def create_rel(self, one, two, rel_type_id, reasoning):
        rid = self._first_id(self._req("POST", "ag_rel", payload={
            "object_id_one": one, "object_id_two": two,
            "rel_type_id": rel_type_id, "rel_status_id": REL_STATUS_ACTIVE}))
        if reasoning:
            self._req("PUT", "ag_rel", oid=rid,
                      payload={"reasoning_md": reasoning})
        return rid

    def create_evidence(self, target_id, field_id, evidence_object_id=None,
                        evidence_url=None, extras=None):
        payload = {"target_id": target_id, "field_id": field_id,
                   "evidence_type_id": EV_IMPORTED,
                   "evidence_status_id": EV_STATUS_ACTIVE}
        if evidence_object_id is not None:
            payload["evidence_object_id"] = evidence_object_id
        if evidence_url is not None:
            payload["evidence_url"] = evidence_url
        eid = self._first_id(self._req("POST", "ag_memory_evidence",
                                       payload=payload))
        ex = extras or {}
        upd = {}
        if ex.get("statement_type") is not None:
            upd["evidence_statement_type_id"] = ex["statement_type"]
        if ex.get("reliability") is not None:
            upd["evidence_reliability"] = ex["reliability"]
        if ex.get("value_num") is not None:
            upd["evidence_value_num"] = ex["value_num"]
        if ex.get("stated_at"):
            s = _iso(ex["stated_at"])
            if s:
                upd["stated_at"] = s
        if ex.get("quote"):
            upd["quote_text"] = ex["quote"][:1000]
        if ex.get("raw"):
            upd["evidence_raw_text"] = ex["raw"]
        if ex.get("locator"):
            upd["locator"] = ex["locator"]
        if ex.get("contribution"):
            upd["contribution_md"] = ex["contribution"]
        if ex.get("retrieved_at"):
            s = _iso(ex["retrieved_at"])
            if s:
                upd["retrieved_at"] = s
        if upd:
            self._req("PUT", "ag_memory_evidence", oid=eid, payload=upd)
        return eid

    def open_loop_count(self):
        self._ensure_items()
        return sum(1 for r in self._items
                   if r["item_status_id"] == ITEM_STATUS_ACTIVE
                   and r["item_title"].startswith("OPEN:"))



# --------------------------------------------------------------------------
# Stage 2a  NER  (separate named-entity pass, runs BEFORE EXTRACT)
# --------------------------------------------------------------------------
NER_PROMPT = """You identify named entities and CONCEPTS in one text for a long-term \
project-management memory. Two jobs:
 a) for each KNOWN entity (list provided), say whether the text refers to it, \
and via which surface form;
 b) list NEW entities / concepts that appear in the text but are NOT in the \
known list, each with a verbatim quote.

THE NAMING TEST (decides everything): an entity is worth a memory item iff a \
FUTURE QUESTION could name it. Things that appear only INSIDE an answer — XML \
element names, CLI flags, amounts, dates, sample-file instances, namespace URIs — \
are statement content or keywords, NEVER entities.

WRITE an entity when: it is a named standard, organization, software, tool, file \
format, document, database table, business-rule family, or a learned rule/pitfall \
with a nameable subject (e.g. "ApplicableTradeTax element ordering").
DO NOT write: exact command lines (the TECHNIQUE is the entity, e.g. Ghostscript), \
working-file instances, system paths, hostnames, conversation scaffolding nouns, \
single-mention rules that belong inside a rule family (fold into the family), \
the user themself.

ERP-KNOWN ENTITY RULE: business entities that exist in the ERP database \
(companies, projects, contacts) are NOT new entities — the resolver links them. \
EXCEPTION: write when the text adds information NOT derivable from the ERP \
(a specification, requirement, decision). Schema, tables, code and tools are \
ALWAYS memory-worthy.

Return ONLY JSON:

{"known_refs":[{"label":"<exact known entity name>","surface":"<form in text>"}],
 "new":[{"label":"<canonical name>",
         "type":"person|organization|group|project|document|deliverable|topic|standard|software|database table|business rule|technical component|file",
         "quote":"<verbatim span>"}]}

Rules:
- Nationalities, adjectives, eras and generic words are NOT entities.
- A different surface form of an entity in the known list is a known_ref, \
not a new entity.
- A span that could refer to two different known entities: put it in "new" \
with type "topic" so it lands in the review queue.
- Never invent entities that are not in the text.
- Never output command fragments, element names or file instances as entities."""


def _norm(s):
    """Name normalization: NFKD, lowercase, strip parentheticals/punct."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _doc_norm(text):
    """Document text normalization: KEEP parentheticals (they hold mentions)."""
    s = unicodedata.normalize("NFKD", text)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _name_variants(title, aliases):
    vs = {_norm(title), _doc_norm(title)}
    vs |= {_norm(a) for a in (aliases or [])}
    out = set(vs)
    for v in list(vs):
        if "-e " in v or "-" in v:
            out.add(v.replace("-e ", " ").replace("-", " "))
    return {v for v in out if v}


def load_known_entities(mem):
    """Known-entity table from the memory: active entity items + aliases."""
    return [{"id": r[0], "title": r[1], "kind": r[2], "aliases": r[3],
             "variants": _name_variants(r[1], r[3])}
            for r in STORE.known_entities(mem["memory_id"])]


def _known_match(text_norm, known):
    """Deterministic known-entity match: hits maps id -> matched variants.
    A variant claimed by several ids is ambiguous (handled by caller)."""
    hits = {}
    by_var = {}
    for k in known:
        for v in k["variants"]:
            if v and v in text_norm:
                hits.setdefault(k["id"], set()).add(v)
            if v:
                by_var.setdefault(v, set()).add(k["id"])
    return hits, by_var


def _heuristic_new_entities(doc, known):
    """No-API fallback: capitalized multi-word sequences not matching known."""
    known_vars = set()
    for k in known:
        known_vars |= k["variants"]
    found = {}
    for m in re.finditer(
            r"\b([A-Z][a-z]+(?:[ -](?:[A-Z][a-z]+|of|de|II|I))+)",
            doc["subject"] + "\n" + doc["clean_body"]):
        label = m.group(1).strip()
        nv = {_norm(label)}
        if nv & known_vars:
            continue
        found.setdefault(_norm(label), label)
    return [{"label": label, "type": "topic", "quote": label}
            for label in found.values()]


def ner_stage(doc, mem, cfg, known):
    """Stage 2a NER: resolve known mentions deterministically, discover new
    concepts via LLM (heuristic fallback), write new entity items with an
    Imported evidence. Sets doc['entities'] = [{label,type,item_id,action}]."""
    text = doc["subject"] + "\n" + doc["clean_body"]
    tn = _doc_norm(text)
    doc["entities"] = []

    hits, by_var = _known_match(tn, known)
    for kid in sorted(hits):
        surfaces = sorted(hits[kid])
        for k in known:
            if k["id"] == kid:
                doc["entities"].append({"label": k["title"], "type": k["kind"],
                                        "item_id": kid, "action": "linked",
                                        "surface": surfaces[0]})

    # LLM pass for new concepts (heuristic fallback without API key)
    if cfg.api_key:
        names = "\n".join("- " + k["title"] for k in known) or "(none yet)"
        raw = llm(NER_PROMPT + "\n\nKNOWN ENTITIES:\n" + names +
                  "\n\nTEXT:\n" + text[:cfg.max_chars], cfg, max_tokens=1024)
        try:
            data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except Exception:
            log("  ! NER LLM returned unparseable JSON; heuristic fallback")
            data = {"new": _heuristic_new_entities(doc, known)}
        new_ents = data.get("new") or []
        for ref in data.get("known_refs") or []:
            label = (ref.get("label") or "").strip()
            for k in known:
                if _norm(k["title"]) == _norm(label) and \
                        not any(e["item_id"] == k["id"] for e in doc["entities"]):
                    doc["entities"].append({"label": k["title"], "type": k["kind"],
                                            "item_id": k["id"], "action": "linked-llm",
                                            "surface": ref.get("surface", "")})
    else:
        new_ents = _heuristic_new_entities(doc, known)

    for ent in new_ents:
        label = (ent.get("label") or "").strip()
        if not label:
            continue
        nvar = _name_variants(label, [])
        collide = [k for k in known if k["variants"] & nvar]
        if collide:
            if len(collide) > 1:
                mem["review_queue"].append({"kind": "entity", "label": label,
                    "why": "ambiguous known entities: " +
                           ",".join(k["title"] for k in collide)})
            continue
        etype = ent.get("type") or "topic"
        iid = create_entity(label, etype, {}, mem,
                            aliases=[ent.get("quote", "")] if ent.get("quote") else [])
        if iid is None:
            continue
        write_evidence(target=iid, cfg=cfg,
                       contribution=ent.get("quote") or label)
        known.append({"id": iid, "title": label, "kind": etype,
                      "aliases": [], "variants": nvar})
        doc["entities"].append({"label": label, "type": etype,
                                "item_id": iid, "action": "created"})
    log("  NER: linked=%d created=%d queue=%d" % (
        sum(1 for e in doc["entities"] if e["action"] != "created"),
        sum(1 for e in doc["entities"] if e["action"] == "created"),
        len(mem["review_queue"])))
    return doc["entities"]


# --------------------------------------------------------------------------
# Stage 2  EXTRACT  (LLM -> typed JSON)
# --------------------------------------------------------------------------
EXTRACTION_PROMPT = """You extract structured knowledge from one email for a \
project-management memory. Return ONLY JSON:

{"entities":[{"label":"...","type":"person|organization|group|project|document|deliverable|topic",
              "ids":{"email":"...","project_nr":"..."},"mentions":["..."]}],
 "statements":[{"text":"<full paraphrase, keep hedges and conditions>",
                "type":"statement|commitment|expectation|decision|issue|risk|question|event|metric|preference|assumption",
                "quote":"<verbatim span from the email>",
                "when":"<ISO date or null>","due":"<ISO date or null>",
                "participants":[{"label":"...","role":"committed-to|assigned-to|responsible-for|owns|leads|participates-in|works-for|member-of"}],
                "about":["<entity label the statement is about>"],
                "confidence":0.0,"stakes":0.0,"asserts_deadline":false}]}

Boundary rules:
- Only lift structure that is queried/joined on, updated or superseded \
independently, needs identity resolution, or serves multi-hop traversal. \
Everything hedged or contextual stays verbatim in "text".
- Do not invent structure the text does not warrant. When unsure, keep it \
in "text" and omit the rel.
- Raw sentences are evidence, not entities. Never turn a claim into an entity.
- Resolve nothing yourself: use the labels exactly as they appear in the email.

Canonical example. Email sentence: "A, B and C agreed on 15 March to deliver \
X by 22 March." should yield one statement of type commitment with the full \
sentence in "text" and "quote", due=22 March, participants A/B/C with \
role=committed-to, and about=["X"]. NOT three items and NOT nested entities."""


def extract(doc, cfg):
    if cfg.source == "history":
        text = (f"In the {doc['date']} session the user said:"
                f"\n\n{doc['clean_body'][:cfg.max_chars]}")
        raw = llm(EXTRACTION_PROMPT + "\n\nSESSION:\n" + text, cfg)
    else:
        text = (f"Subject: {doc['subject']}\nFrom: {doc['from'].get('addr','')}"
                f"\nDate: {doc['date']}\n\n{doc['clean_body'][:cfg.max_chars]}")
        raw = llm(EXTRACTION_PROMPT + "\n\nEMAIL:\n" + text, cfg)
    try:
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception:
        log("  ! LLM returned unparseable JSON; falling back to heuristics")
        data = heuristic_extract(doc)
    doc["extract"] = data
    return data


def llm(prompt, cfg, max_tokens=8000):
    body = json.dumps({
        "model": cfg.model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "temperature": 0.1,
        # GLM-family reasoning models otherwise burn the whole completion
        # budget on reasoning and return empty content (finish_reason=length).
        "reasoning": {"effort": "low"},
        "response_format": {"type": "json_object"},
    }).encode()
    req = urllib.request.Request(
        cfg.api_base.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg.api_key})
    with urllib.request.urlopen(req, timeout=cfg.timeout) as r:
        resp = json.loads(r.read())
    msg = resp["choices"][0]["message"]
    u = resp.get("usage", {})
    cfg.tokens_used += u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)
    return msg.get("content") or msg.get("reasoning_content") or ""


def heuristic_extract(doc):
    """No-LLM fallback: one statement per promising sentence. Keeps the
    pipeline testable offline."""
    stmts = []
    for m in re.finditer(r"[A-Z][^.!?\n]{20,240}[.!?\n]", doc["clean_body"]):
        s = m.group(0).strip()
        if re.search(r"\b(will|deadline|decided|agree|commit|blocked|issue|due)\b", s, re.I):
            stmts.append({
                "text": s, "type": "statement", "quote": s, "when": None,
                "due": None,
                "participants": [{"label": doc["from"]["name"] or doc["from"]["addr"],
                                  "role": "committed-to"}],
                "about": [], "confidence": 0.4, "stakes": 0.5,
                "asserts_deadline": bool(re.search(r"deadline|due", s, re.I))})
    return {"entities": [], "statements": stmts}


# --------------------------------------------------------------------------
# Concept extraction (port of ~/bench-concept-extraction/extract_concepts.py:
# Stage A extract -> Stage B merge -> Stage C critique; ~80% recall, 0% garbage
# on the ZUGFeRD gold set). History mode writes NOUN-titled concept items;
# statement text never becomes an item title.
# --------------------------------------------------------------------------
CONCEPT_TYPES = ("standard, standard profile, organization, person, software, "
                 "programming language, database table, database function, "
                 "software component, business rule, VAT category, "
                 "exemption reason code, invoice, document, file, file format, "
                 "technical component")

CONCEPT_RUBRIC = """You extract CONCEPTS from a developer's chat history for a long-term memory store.

THE NAMING TEST (the only rule that matters): an entity is written down iff a FUTURE
QUESTION could name it. "Why did veraPDF fail?", "What is the VAT rule for category K?",
"Which file generates the CII XML?" name entities. Things that appear only INSIDE an
answer are statement content or keywords, never entities.

WRITE an entity when:
- it is a named standard, organization, software, file-format, document, business rule
  family, or domain concept that recurs or carries decisions
- it is a learned rule/pitfall with a nameable subject (e.g. "ApplicableTradeTax element
  ordering", "PDF metadata Signatur field is not a signature")
- it is an ERP entity (company, project) ONLY IF the history contains information that is
  NOT derivable from the ERP database itself (a specification, a requirement, a decision).

DO NOT write:
- XML element names, namespace URIs, flags, amounts, dates, IDs (they are keywords)
- exact command lines or shell fragments (the TECHNIQUE is an entity; the invocation is not)
- random-named working files, system paths, hostnames
- conversation scaffolding ("Please", "Check", "Step", "That")
- single-mention rules that only appear inside an error listing (fold them into the
  rule-family entity)
- the user themself.
- raw sentences or events: a statement like "the writer was vendored into the fork"
  is KNOWLEDGE ABOUT a named concept (here: the writer/vendoring), not a concept itself.
  Name the concept; the sentence content lives in keywords.

ERP-KNOWN ENTITY RULE (scope matters): business entities that exist in the ERP database
(companies, projects, contacts) are NOT written as new entities - the resolver links to
them instead. EXCEPTION: write them when the history adds information that is NOT
derivable from the ERP (a specification, a requirement, a decision). This rule covers
business entities ONLY: database schema (tables, columns), code components, files, and
tools are ALWAYS memory-worthy.

Statements must be ATOMIC and are reflected in the keywords, never as entity titles.

FEW-SHOT CALIBRATION:
+ "ApplicableTradeTax element ordering | business rule | CalculatedAmount before TypeCode ..."
+ "VAT categories (S/Z/K/G/AE) | business rule | intra-community K needs both VAT IDs, export G ..."
+ "qpdf | software | --add-attachment, JSON v2, trailer inspection"
- "TypeCode" -> keyword of the ordering rule, NOT an entity
- "gs -dPDFA=3 -dBATCH ..." -> command fragment, technique lives in Ghostscript
- "oacs-EKLnkY.pdf" -> working file instance, skip
- "DE811249798" -> keyword of the company
"""

CONCEPT_SCHEMA = """Output STRICT JSON only:
{"concepts":[{"entity":"...","type":"<one of: %s>","keywords":"comma,separated","cursors":[1,2],"confidence":"high|medium|low","source":"user|assistant","dedup_candidate":false}]}
Rules: cursors = history-entry numbers where the concept occurs; keywords identify the
concept (and carry the atomic facts about it); never output XML elements, command
fragments, file instances, or raw sentences as entities.""" % CONCEPT_TYPES

CONCEPT_MERGE_PROMPT = """You merge candidate concept lists extracted from overlapping batches of the
same chat history. Merge spelling/variant duplicates, fold element-level duplicates
into the rule-family entity when appropriate, keep the best keywords and union the
cursors. Do not invent new concepts. Do not drop concepts.
Output STRICT JSON: {"concepts":[{"entity":"...","type":"...","keywords":"...","cursors":[...],"source":"user|assistant","confidence":"high|medium|low","dedup_candidate":false}]}
"""

CONCEPT_CRITIQUE_PROMPT = """You are the quality gate for a memory-write decision. Apply the NAMING TEST
to every candidate: keep it only if a future question could name it as a standalone
concept. Demote (mark "demote" with reason) anything that is: an XML element/keyword,
a command fragment, a working-file instance, a single-mention rule that belongs to a
rule family, a business entity that exists in the ERP without non-ERP information
(NOTE: this applies to companies/projects/contacts ONLY - database tables, schema,
code components and tools are always memory-worthy), or the user themself. Also demote
raw sentences, conversation events and scaffolding ("the user said ...", "the assistant
created ..."). Additionally mark "merge_into": "<entity>" when a candidate should be
folded into another kept entity instead of standing alone.
Output STRICT JSON: {"verdicts":[{"entity":"...","decision":"keep|demote|merge","reason":"...","merge_into":"..."}]}
"""

# concept type -> ag_memory_items.item_type_id (live im_categories 111400+)
CONCEPT_TYPE_MAP = {
    "standard": 111410, "standard profile": 111410, "file format": 111410,
    "software": 111410, "programming language": 111410,
    "software component": 111410, "technical component": 111410,
    "database table": 111410, "database function": 111410,
    "organization": 111404, "person": 111402, "group": 111406,
    "project": 111408, "invoice": 111412, "document": 111412,
    "file": 111416, "business rule": 111418, "VAT category": 111418,
    "exemption reason code": 111418, "topic": 111418,
}


def _parse_json_loose(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        try:
            return json.loads(m.group(0).replace("\n", " "))
        except json.JSONDecodeError:
            return None


# Raw source spans of history lines, filled by ingest_history:
# cursor -> (content, timestamp). Evidence contribution_md quotes these.
HISTORY_SPAN = {}


def concepts_stage_a(docs, cfg, batch_size=12):
    """Map: batches of history entries -> candidate concepts."""
    cands = []
    batches = [docs[i:i + batch_size] for i in range(0, len(docs), batch_size)]
    for bi, batch in enumerate(batches, 1):
        parts = []
        for d in batch:
            cur = str(d["source_id"]).replace("history-", "")
            parts.append(f"[cursor {cur}] {d['clean_body'][:4000]}")
        prompt = (CONCEPT_RUBRIC + "\n\n" + CONCEPT_SCHEMA +
                  "\n\nHISTORY BATCH:\n" + "\n\n".join(parts))
        try:
            data = _parse_json_loose(llm(prompt, cfg)) or {"concepts": []}
        except Exception as e:
            log(f"  ! Stage A batch {bi} failed: {e}")
            continue
        cons = [c for c in data.get("concepts", [])
                if isinstance(c, dict) and c.get("entity")]
        log(f"  Stage A batch {bi}/{len(batches)}: {len(cons)} candidates")
        cands.extend(cons)
    return cands


def concepts_stage_b(cands, cfg, chunk_size=40, max_rounds=3):
    """Reduce: merge variants across batches. One merge call per CHUNK of
    ~chunk_size candidates (253 in one call exceeded the model's ability to
    rewrite the list and fell back to keep-all). Chunks are re-merged over
    up to max_rounds passes so cross-chunk duplicates get caught too."""
    if len(cands) < 2:
        return cands
    keys = ("entity", "type", "keywords", "cursors", "source",
            "confidence", "dedup_candidate")
    cur = list(cands)
    for rnd in range(1, max_rounds + 1):
        out = []
        chunks = [cur[i:i + chunk_size] for i in range(0, len(cur), chunk_size)]
        for chunk in chunks:
            lines = [json.dumps({k: c.get(k) for k in keys}, ensure_ascii=False)
                     for c in chunk]
            try:
                data = _parse_json_loose(llm(CONCEPT_MERGE_PROMPT +
                                             "\nCANDIDATES:\n" +
                                             "\n".join(lines), cfg)) or {}
                merged = [c for c in data.get("concepts", chunk)
                          if isinstance(c, dict) and c.get("entity")]
            except Exception as e:
                log(f"  ! Stage B chunk failed ({e}); keeping chunk")
                merged = chunk
            out.extend(merged)
        reduced = len(out) < len(cur)
        log(f"  Stage B round {rnd}: {len(cur)} -> {len(out)}")
        cur = out
        if not reduced:
            break  # stable: no further reduction, stop before wasting calls
    log(f"  Stage B: {len(cands)} -> {len(cur)}")
    return cur


def concepts_stage_c(merged, cfg, chunk_size=40):
    """Critique: naming-test quality gate, in chunks of ~chunk_size."""
    if not merged:
        return []
    verdicts = {}
    chunks = [merged[i:i + chunk_size]
              for i in range(0, len(merged), chunk_size)]
    for chunk in chunks:
        lines = [json.dumps({k: c.get(k) for k in ("entity", "type", "keywords")},
                            ensure_ascii=False) for c in chunk]
        try:
            data = _parse_json_loose(llm(CONCEPT_CRITIQUE_PROMPT +
                                         "\n\nCANDIDATES:\n" +
                                         "\n".join(lines), cfg)) or {"verdicts": []}
        except Exception as e:
            log(f"  ! Stage C chunk failed ({e}); keeping chunk")
            continue
        for v in data.get("verdicts", []):
            if isinstance(v, dict) and v.get("entity"):
                verdicts[v["entity"]] = v
    for m in merged:
        v = verdicts.get(m["entity"], {})
        m["decision"] = v.get("decision", "keep")
        m["decision_reason"] = v.get("reason", "")
    kept = sum(1 for m in merged if m.get("decision") == "keep")
    log(f"  Stage C: kept {kept}, demoted/merged {len(merged) - kept}")
    return merged


def concepts_write(final, mem, cfg):
    """Write kept concepts as noun-titled items; an existing title gets an
    evidence row + keyword append instead of a duplicate item."""
    for c in final:
        if c.get("decision") != "keep":
            if c.get("merge_into"):
                mem["review_queue"].append(
                    {"kind": "merge", "why": f"into {c['merge_into']}",
                     "text": str(c["entity"])[:200]})
            continue
        title = re.sub(r"\s+", " ", str(c["entity"])).strip()
        if not title:
            continue
        etype = (c.get("type") or "topic").strip()
        tid = CONCEPT_TYPE_MAP.get(etype, 111418)
        cs = ",".join(str(x) for x in (c.get("cursors") or []))
        cursors = [int(x) for x in re.findall(r"\d+", cs)]
        kw = (c.get("keywords") or "").strip()
        src = (c.get("source") or "assistant").strip()
        locator = f"history:{cs}" if cs else "history:"
        spans = [HISTORY_SPAN[cur] for cur in cursors if cur in HISTORY_SPAN]
        src_text = "\n\n".join(s[0] for s in spans if s[0])
        stated_at = next((s[1] for s in spans if s[1]), None)
        existing = None
        try:
            for iid, t in STORE.candidate_items(title, {}):
                if _norm(t) == _norm(title):
                    existing = int(iid)
                    break
        except Exception as e:
            log(f"  ! candidate lookup failed for '{title[:60]}': {e}")
        add = f"{etype}: {kw} (cursors [{cs}])" if kw else f"{etype} (cursors [{cs}])"
        if existing is not None:
            old = STORE.item_md(existing) or ""
            if add not in old:
                STORE.update_item(existing, item_md=(old.rstrip() + " | " + add))
                log(f"  ~ updated #{existing} {title[:60]}")
            write_evidence(existing, cfg, locator=locator,
                           raw=src_text or None,
                           contribution=f"Establishes '{title}' from this "
                                        f"history line (concept-extraction)",
                           stated_at=stated_at)
            mem["stats"]["concept_updates"] = \
                mem["stats"].get("concept_updates", 0) + 1
            continue
        md = f"{etype}. Keywords: {kw}. (history cursors [{cs}]; source: {src})"
        iid = STORE.create_item(mem["memory_id"], title, tid,
                                ITEM_STATUS_ACTIVE, md)
        write_evidence(iid, cfg, locator=locator,
                       raw=src_text or None,
                       contribution=f"Establishes '{title}' from this "
                                    f"history line (concept-extraction)",
                       stated_at=stated_at)
        mem["items_created"] += 1


# --------------------------------------------------------------------------
# Stage 3  RESOLVE  (entity resolution vs memory + live ]po[)
# --------------------------------------------------------------------------
def resolve(label, etype, ids, mem, cfg):
    """Return (item_id_or_po_ref, action); action in {linked,created,review}.
    Accept when top_score >= 0.75 AND (top-second)/top >= 0.25."""
    cands = candidate_items(label, ids)
    scored = sorted(cands, key=lambda c: -c[1])
    top = scored[0][1] if scored else 0.0
    second = scored[1][1] if len(scored) > 1 else 0.0
    margin = (top - second) / top if top > 0 else 0.0
    if top >= RESOLVE_TOP_SCORE and margin >= RESOLVE_MARGIN:
        return scored[0][0], "linked"
    po = resolve_po(label, etype, ids)
    if po:
        return po, "linked"
    if top >= 0.55:                      # plausible but ambiguous -> review
        mem["review_queue"].append({"kind": "entity", "label": label,
                                    "why": f"ambiguous (top={top:.2f}, margin={margin:.2f})"})
        return None, "review"
    return create_entity(label, etype, ids, mem), "created"


def candidate_items(label, ids):
    """Score existing PM items: exact id-key match, then title similarity."""
    return [(iid, 1.0 if difflib.SequenceMatcher(
                    None, label.lower(), title.lower()).ratio() < 0.5
             else difflib.SequenceMatcher(None, label.lower(), title.lower()).ratio())
            for iid, title in STORE.candidate_items(label, ids)]


def resolve_po(label, etype, ids):
    """Deterministic key lookups into live ]po[ (no vectors needed here)."""
    if etype == "project":
        key = (ids or {}).get("project_nr")
        pid = STORE.po_project_id(key, label)
        if pid:
            return f"po:project:{pid}"
    if etype == "person":
        addr = (ids or {}).get("email")
        if addr:
            pid = STORE.po_party_id(addr)
            if pid:
                return f"po:user:{pid}"
    return None


def _label_ok(label):
    """Filter generic / scaffolding labels before any stub creation."""
    s = (label or "").strip()
    l = s.lower()
    if len(s) < 4:
        return False
    words = re.findall(r"[a-z]{4,}", l)
    if not words:
        return False
    STOP = {"user", "assistant", "the user", "the assistant", "benchmark",
            "dream", "/dream", "/dream-log", "error", "test", "update",
            "run", "check", "step", "that", "please", "info", "writer",
            "the writer", "updated prompt", "gold csv", "file", "email",
            "im_rest_error", "review", "out"}
    if l in STOP or l.rstrip('/') in STOP:
        return False
    if "/" in s or "--" in s or s.startswith("-"):
        return False
    if re.search(r"\.(py|json|csv|md|jsonl|tcl|adp|ps|icc|txt|sh|sql)$", l):
        return False
    return True


def create_entity(label, etype, ids, mem, aliases=None):
    """Create an entity item through the notability gate: high-prior types
    (organization, group, project, document, deliverable) are Active at
    first appearance; everything else starts as Candidate (110606, excluded
    from retrieval) and is promoted to Active by promote_candidates() once
    NOTABILITY_MIN_COVERAGE independent active statements reference it."""
    if not _label_ok(label):
        mem["stats"]["skipped_generic"] = mem["stats"].get("skipped_generic", 0) + 1
        return None
    item_type = ENTITY_TYPES.get(etype, IT_TOPIC)
    prior = etype in HIGH_PRIOR_ENTITY_TYPES
    status = ITEM_STATUS_ACTIVE if prior else ITEM_STATUS_CANDIDATE
    iid = STORE.create_item(mem["memory_id"], label, item_type, status, label)
    STORE.update_item(iid, item_data={"ids": ids or {}, "kind": etype,
                                      "previous_titles": [],
                                      "aliases": aliases or []})
    if not prior:
        mem.setdefault("candidates", []).append(iid)
        mem["stats"]["candidates_created"] += 1
    mem["items_created"] += 1
    return iid


def promote_candidates(mem, cfg):
    """Notability promotion sweep: re-count is-about coverage for every
    Candidate touched by this run and promote to Active once it is named by
    NOTABILITY_MIN_COVERAGE independent statements. Promotion is monotonic —
    never demotes."""
    promoted = 0
    for iid in sorted(set(mem.get("candidates", []))):
        cov = STORE.coverage(iid, REL_IS_ABOUT)
        if cov >= NOTABILITY_MIN_COVERAGE:
            STORE.update_item(iid, item_status_id=ITEM_STATUS_ACTIVE)
            mem["candidates"].remove(iid)
            promoted += 1
    if promoted:
        mem["stats"]["promoted"] += promoted
        log(f"  notability: promoted {promoted} candidate(s) to Active "
            f"(coverage >= {NOTABILITY_MIN_COVERAGE})")


# --------------------------------------------------------------------------
# Stage 4  CLASSIFY
# --------------------------------------------------------------------------
def classify(stmt, doc, cfg):
    """Epistemic class, volatility, stakes. Volatile state ('status is X',
    'currently') is NEVER stored — it is live-queried from ]po[."""
    t = stmt.get("text", "")
    volatile = bool(re.search(r"\b(currently|right now|as of today|status is|progress is)\b", t, re.I))
    role = "pm" if doc["from"]["addr"] == cfg.pm_addr else "domain_expert"
    conf = float(stmt.get("confidence") or 0.5)
    stakes = float(stmt.get("stakes") or (0.9 if stmt["type"] in ("commitment", "decision") else 0.5))
    epistemic = ("commitment" if stmt["type"] == "commitment" else
                 "report" if stmt["type"] in ("event", "metric") else "interpretation")
    return {"volatile": volatile, "role": role, "confidence": conf,
            "stakes": stakes, "epistemic": epistemic}


# --------------------------------------------------------------------------
# Stage 5  RECONCILE
# --------------------------------------------------------------------------
def reconcile(stmt, ent_ids, mem, cfg):
    """Decide create vs supersede vs duplicate. Never overwrites:
    supersession = new item + supersedes rel; contradiction = contradicts rel.
    Returns (action, predecessor_item_id)."""
    if stmt["type"] in ("commitment", "decision", "expectation"):
        for iid, old in STORE.statements_about(ent_ids):
            if old and similar(stmt["text"], old):
                if stmt.get("asserts_deadline") or stmt.get("due"):
                    return ("supersede", int(iid))
                return ("duplicate", int(iid))
    return ("create", None)


def similar(a, b):
    return difflib.SequenceMatcher(None, a.lower()[:300], b.lower()[:300]).ratio() > 0.85


# --------------------------------------------------------------------------
# Stage 6  ADMIT
# --------------------------------------------------------------------------
ADMIT_TYPES = {"commitment", "decision", "issue", "question", "event", "metric"}


def admit(stmt, cls, reconcile_action, mem, cfg):
    """High-precision gate for the PM use-case; rejected-but-interesting
    statements go to the review queue instead of the memory."""
    if cls["volatile"]:
        mem["stats"]["skipped_volatile"] += 1
        return False
    if reconcile_action == "duplicate":
        mem["stats"]["skipped_duplicate"] += 1
        return False
    if stmt["type"] not in ADMIT_TYPES and cls["confidence"] < 0.6:
        mem["review_queue"].append({"kind": "statement", "why": "low confidence",
                                    "text": stmt["text"][:200]})
        return False
    if cfg.max_statements and mem["stats"]["admitted"] >= cfg.max_statements:
        mem["review_queue"].append({"kind": "statement", "why": "budget exhausted",
                                    "text": stmt["text"][:200]})
        return False
    return True


# --------------------------------------------------------------------------
# Stage 7  WRITE
# --------------------------------------------------------------------------
def write_all(docs, mem, cfg):
    for doc in docs:
        if not doc.get("extract"):
            continue
        ent_ids = {}
        for e in doc["extract"].get("entities", []):
            iid, action = resolve(e["label"], e["type"], e.get("ids"), mem, cfg)
            if iid and not str(iid).startswith("po:"):
                ent_ids[e["label"].lower()] = iid
        for s in doc["extract"].get("statements", []):
            cls = classify(s, doc, cfg)
            action, pred = reconcile(s, list(ent_ids.values()), mem, cfg)
            if not admit(s, cls, action, mem, cfg):
                continue
            write_statement(s, doc, ent_ids, cls, mem,
                            supersedes=pred if action == "supersede" else None)
            mem["stats"]["admitted"] += 1
        promote_candidates(mem, cfg)   # notability sweep after each document
        mem["stats"]["docs_written"] += 1


def statement_title(s):
    """Titles are labels, not identifiers; identity lives in item_data.ids."""
    t = re.sub(r"\s+", " ", s["text"]).strip()[:60]
    if s.get("due"):
        t = f"OPEN: {t} (due {s['due']})"
    return t


def write_statement(s, doc, ent_ids, cls, mem, supersedes=None):
    stype = STATEMENT_TYPES.get(s["type"], ST_STATEMENT)
    title = statement_title(s)
    iid = STORE.create_item(
        mem["memory_id"], title,
        IT_AGREEMENT if s["type"] == "agreement" else IT_DEFAULT,
        ITEM_STATUS_ACTIVE, s["text"])
    STORE.update_item(
        iid,
        item_data={"kind": "statement", "statement_type": s["type"],
                   "ids": {"message_id": doc["source_id"]},
                   "previous_titles": []},
        valid_from=s.get("when") or doc["date"] or "now")
    mem["items_created"] += 1

    # Content evidence: the raw span.
    # NOTE: the constructor is deliberately small — everything beyond
    # (target, field, evidence_type, status, evidence_object_id/url) is set
    # by this UPDATE (evidence_statement_type_id, evidence_holder_id,
    # evidence_reliability, stated_at, quote_text, locator, contribution_md).
    write_evidence(target=iid, field=EV_FIELD_CONTENT, cfg=mem["cfg"],
                   evidence_object_id=None,
                   statement_type=stype,
                   reliability=RELIABILITY_BY_ROLE.get(cls["role"], 0.5),
                   stated_at=doc["date"], quote=s.get("quote") or s["text"],
                   locator=f"history:{doc['source_id']}",
                   contribution="asserts this statement",
                   retrieved_at=doc["date"])

    # Confidence / Stakes evidence rows (numeric -> ag_memory_field_stats)
    write_evidence(target=iid, field=EV_FIELD_CONFIDENCE, cfg=mem["cfg"],
                   evidence_object_id=None, value_num=cls["confidence"],
                   stated_at=doc["date"], retrieved_at=doc["date"],
                   contribution="extractor confidence")
    write_evidence(target=iid, field=EV_FIELD_STAKES, cfg=mem["cfg"],
                   evidence_object_id=None, value_num=cls["stakes"],
                   stated_at=doc["date"], retrieved_at=doc["date"],
                   contribution="impact if wrong")

    if supersedes:
        write_rel(REL_SUPERSEDES, iid, supersedes,
                  reasoning="later restatement of the same commitment", mem=mem)
        STORE.update_item(supersedes, item_status_id=ITEM_STATUS_SUPERSEDED)
        mem["stats"]["superseded"] += 1

    for p in s.get("participants", []):
        hit = ent_ids.get((p.get("label") or "").lower())
        if hit:
            write_rel(REL_LABELS.get(p.get("role"), REL_PARTICIPATES_IN),
                      hit, iid, reasoning=(s.get("quote") or "")[:200], mem=mem)
    for about in s.get("about", []):
        hit = ent_ids.get((about or "").lower())
        if hit:
            write_rel(REL_IS_ABOUT, iid, hit,
                      reasoning=(s.get("quote") or "")[:200], mem=mem)


def write_rel(rel_type_id, one, two, reasoning, mem):
    STORE.create_rel(one, two, rel_type_id, reasoning)
    mem["rels_created"] += 1


def write_evidence(target, cfg, field=EV_FIELD_CONTENT, evidence_object_id=None,
                   evidence_url=None, statement_type=None, reliability=None,
                   value_num=None, stated_at=None, quote=None, raw=None,
                   locator=None, contribution=None, retrieved_at=None):
    STORE.create_evidence(
        target, field, evidence_object_id=evidence_object_id,
        evidence_url=evidence_url,
        extras={"statement_type": statement_type, "reliability": reliability,
                "value_num": value_num, "stated_at": stated_at,
                "quote": quote, "raw": raw, "locator": locator,
                "contribution": contribution, "retrieved_at": retrieved_at})


# --------------------------------------------------------------------------
# Stage 8  OPERATE
# --------------------------------------------------------------------------
def operate(mem, cfg):
    """Open loops + metrics + review queue. Open loops are statement items
    titled 'OPEN: ... (due ...)'; resolution = status -> Archived (110604),
    never delete."""
    open_loops = STORE.open_loop_count()
    mem["open_loops"] = int(open_loops or 0)
    if mem["review_queue"]:
        path = Path(cfg.workspace) / "review_queue.md"
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')}\n")
            for r in mem["review_queue"]:
                f.write(f"- [{r['kind']}] {r['why']}: {r.get('text') or r.get('label')}\n")
        log(f"  review queue: {len(mem['review_queue'])} -> {path}")
    log(f"  items={mem['items_created']} rels={mem['rels_created']} "
        f"open_loops={mem['open_loops']} llm_tokens={cfg.tokens_used} "
        f"stats={mem['stats']}")


# --------------------------------------------------------------------------
# history.jsonl source (benchmark compatibility)
# --------------------------------------------------------------------------
def ingest_history(path, state=None, incremental=False, force_from=0,
                   force_to=0):
    """Ingest history.jsonl. With incremental=True and a state dict, skip
    lines already recorded in state["ingested"] (keyed by source_id).
    force_from/force_to=N re-admit numeric cursors in [N, force_to]
    (force_to=0 = unbounded) even when already in state (used to reprocess
    a range with an updated pipeline)."""
    docs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            o = json.loads(line)
            # Deterministic sid: Python's hash() is salted per process, so
            # cursor-less lines got a NEW sid every run and were re-ingested
            # forever. Use a stable content+timestamp digest instead.
            sid = "history-" + (str(o.get("cursor")) if o.get("cursor") is not None
                                else "t" + hashlib.sha1(
                                    (str(o.get("timestamp")) + "|"
                                     + str(o.get("content"))[:200]).encode()
                                     ).hexdigest()[:12])
            cur = o.get("cursor")
            if incremental and state is not None and sid in state["ingested"]:
                admit = (force_from and isinstance(cur, int) and cur >= force_from
                         and (not force_to or cur <= force_to))
                if not admit:
                    continue
            if state is not None:
                state["ingested"][sid] = {"source_id": sid}
            docs.append({"kind": "history", "source_id": sid,
                         "path": "", "from": {"name": "", "addr": ""},
                         "to": [], "subject": o.get("timestamp", ""),
                         "date": o.get("timestamp", ""), "in_reply_to": "",
                         "body": o["content"]})
            # Raw source span index: cursor -> (content, timestamp). Used by
            # concepts_write to store the actual source text (plus stated_at)
            # in the Content evidence row, so items are reconstructable
            # a posteriori (e.g. when contradicting information appears).
            if cur is not None:
                HISTORY_SPAN[int(cur)] = (o.get("content") or "",
                                          o.get("timestamp") or "")
    docs.sort(key=lambda d: d["date"])
    return docs


def bench_write(docs, mem, cfg):
    """Old generous benchmark admission: every '- Subject: fact' history line
    becomes one item with a single Content evidence. IMPORTANT wrappers skipped.
    With Stage 2a NER (--ner), fact items additionally get is-about rels to
    entity items whose name/alias occurs in the fact line."""
    for doc in docs:
        for line in doc["body"].splitlines():
            line = line.strip()
            if not line.startswith("- ") or "IMPORTANT" in line:
                continue
            fact = line[2:]
            head, _, _ = fact.partition(":")
            title = head.strip() if (head.strip() and len(head) < 60
                                     and len(head.split()) <= 8) else fact[:60]
            iid = None
            attempt = title
            for suffix in ("", " (fact)", " (fact 2)"):
                attempt = title + suffix
                try:
                    iid = STORE.create_item(mem["memory_id"], attempt,
                                            IT_DEFAULT, ITEM_STATUS_ACTIVE,
                                            fact)
                    break
                except RuntimeError as e:
                    if "ag_memory_items_memory_title_u_idx" not in str(e) or suffix == " (fact 2)":
                        raise
                    log(f"  ~ title collision with entity item '{title}'; retry as '{attempt}'")
            title = attempt
            write_evidence(target=iid, cfg=cfg, contribution="history line")
            mem["items_created"] += 1
            ftn = _doc_norm(fact)
            for ent in doc.get("entities", []):
                k = {"title": ent["label"], "aliases": [], "variants": _name_variants(ent["label"], [])}
                if any(v and v in ftn for v in k["variants"]):
                    try:
                        write_rel(REL_IS_ABOUT, iid, ent["item_id"],
                                  "entity mentioned in fact line (Stage 2a NER)", mem)
                    except Exception as e:
                        log(f"  ! is-about rel failed ({ent['label']}): {e}")


# --------------------------------------------------------------------------
# plumbing + main
# --------------------------------------------------------------------------
def log(msg):
    print(msg, flush=True)


def ensure_memory(cfg, name):
    mid = STORE.memory_id_by_name(name)
    if mid is not None:
        return mid, False
    return STORE.create_memory(name), True


def main(argv=None):
    ap = argparse.ArgumentParser(description="Agenoia Memory Writer (9-stage PM ingestor)")
    ap.add_argument("--source", choices=["history"], default="history")
    ap.add_argument("path", nargs="?", help="history.jsonl path")
    ap.add_argument("--workspace", default=os.getcwd())
    ap.add_argument("--memory-name", default=None)
    ap.add_argument("--incremental", action="store_true",
                    help="skip already-ingested docs (state file)")
    ap.add_argument("--bench", action="store_true",
                    help="history mode: wipe + full rebuild (old benchmark flow)")
    ap.add_argument("--ner", action="store_true",
                    help="run Stage 2a NER (entity linking + new concepts) "
                         "before EXTRACT / bench write")
    ap.add_argument("--legacy", action="store_true",
                    help="history mode: old statement-extraction path instead "
                         "of the concept pipeline (default: concepts)")
    ap.add_argument("--cursors-from", type=int, default=0,
                    help="force re-ingest of numeric history cursors >= N")
    ap.add_argument("--cursors-to", type=int, default=0,
                    help="with --cursors-from: upper bound (inclusive)")
    ap.add_argument("--dry-run", action="store_true", help="stages 0-6 only, no writes")
    ap.add_argument("--max-statements", type=int, default=0, help="admission budget per run")
    ap.add_argument("--max-chars", type=int, default=6000, help="email chars sent to the LLM")
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", ""))
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    ap.add_argument("--model", default=os.environ.get("AGENOIA_MODEL", "gpt-4o-mini"))
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--pm-addr", default=os.environ.get("AGENOIA_PM_ADDR", ""),
                    help="email address of the PM (evidence_reliability 0.9)")
    ap.add_argument("--store", choices=["auto", "psql", "rest"], default="auto",
                    help="storage backend: auto = rest if PO_BASE_URL set, else psql")
    ap.add_argument("--po-base-url", default=os.environ.get("PO_BASE_URL", ""),
                    help="REST base url, e.g. http://host.docker.internal:8000")
    ap.add_argument("--po-user-id", default=os.environ.get("PO_REST_USER_ID", ""),
                    help="REST auto-login user id (env PO_REST_USER_ID)")
    ap.add_argument("--po-token", default=os.environ.get("PO_REST_TOKEN", ""),
                    help="REST auto-login token (env PO_REST_TOKEN)")
    ap.add_argument("--po-host", default=os.environ.get("PO_REST_HOST", ""),
                    help="optional Host header override (env PO_REST_HOST)")
    cfg = ap.parse_args()
    cfg.tokens_used = 0
    cfg.pm_addr = cfg.pm_addr.lower()
    if cfg.api_base and not cfg.api_base.startswith(("http://", "https://")):
        ap.error("--api-base must be an absolute url "
                 "(e.g. https://openrouter.ai/api/v1)")

    # Storage backend selection (must happen before any STORE access)
    global STORE
    if cfg.store == "auto":
        cfg.store = "rest" if cfg.po_base_url else "psql"
    if cfg.store == "rest":
        missing = [n for n, v in (("--po-base-url", cfg.po_base_url),
                                  ("--po-user-id", cfg.po_user_id),
                                  ("--po-token", cfg.po_token)) if not v]
        if missing:
            ap.error("REST store requires " + ", ".join(missing) +
                     " (env: PO_BASE_URL / PO_REST_USER_ID / PO_REST_TOKEN)")
        log(f"Store: REST {cfg.po_base_url} (user {cfg.po_user_id})")
        STORE = RestStore(cfg.po_base_url, cfg.po_user_id, cfg.po_token,
                          cfg.po_host)
    else:
        log("Store: psql (projop wrapper)")
        STORE = SqlStore()

    name = cfg.memory_name or ("agenoia-ws-" + Path(cfg.workspace).name)

    # Stage 0
    hstate_file = Path(cfg.workspace) / ".agenoia-state.json"
    log("Stage 0 INGEST (history)")
    hstate = json.loads(hstate_file.read_text()) if hstate_file.exists() else {"ingested": {}}
    docs = ingest_history(cfg.path or "ws/memory/history.jsonl", hstate,
                          cfg.incremental, force_from=cfg.cursors_from,
                          force_to=cfg.cursors_to)
    if docs and not cfg.dry_run:
        hstate_file.write_text(json.dumps(hstate))
    log(f"  {len(docs)} new documents")

    # Stage 1
    log("Stage 1 CLEAN")
    for d in docs:
        d["clean_body"] = d["body"]
        d["thread_key"] = "history"

    concept_mode = (cfg.source == "history" and not cfg.legacy)

    if cfg.dry_run and not concept_mode:
        for d in docs:
            log(f"  {d['source_id']} :: {d['subject'][:60]}")
        return

    mem_id, created = ensure_memory(cfg, name)
    if cfg.source == "history" and cfg.bench:
        log("  --bench: wiping memory for full rebuild")
        STORE.delete_memory(mem_id)
        mem_id, _ = ensure_memory(cfg, name)
    mem = {"memory_id": mem_id, "items_created": 0, "rels_created": 0,
           "open_loops": 0, "review_queue": [], "candidates": [],
           "stats": {"docs_written": 0, "admitted": 0,
                     "skipped_volatile": 0, "skipped_duplicate": 0,
                     "candidates_created": 0, "skipped_generic": 0, "promoted": 0,
                     "superseded": 0}}
    mem["cfg"] = cfg
    log(f"  memory {name} id={mem_id} ({'new' if created else 'existing'})")

    known = load_known_entities(mem) if (cfg.ner and not concept_mode) else None
    if known is not None:
        log(f"Stage 2a NER: {len(known)} known entities loaded")
        for i, doc in enumerate(docs):
            log(f"[NER {i+1}/{len(docs)}] {doc['subject'][:60]}")
            try:
                ner_stage(doc, mem, cfg, known)
            except Exception as e:
                log(f"  ! NER FAILED {doc['source_id']}: {e}")

    if cfg.source == "history" and cfg.bench:
        log("Stage 7 WRITE (bench)")
        bench_write(docs, mem, cfg)
        promote_candidates(mem, cfg)
        operate(mem, cfg)
        return

    if concept_mode:
        log("Stage 2 CONCEPTS (bench-concept-extraction: A extract, B merge, C critique)")
        final = concepts_stage_c(concepts_stage_b(concepts_stage_a(docs, cfg), cfg), cfg)
        if cfg.dry_run:
            for c in final:
                mark = (c.get("decision") or "keep")[:6]
                log(f"  [{mark:6s}] {c['entity']} ({c.get('type') or 'topic'}) "
                    f":: {(c.get('keywords') or '')[:70]}")
            return
        concepts_write(final, mem, cfg)
        operate(mem, cfg)
        return

    # Stages 2-8
    for i, doc in enumerate(docs):
        log(f"[{i+1}/{len(docs)}] {doc['subject'][:60]}")
        try:
            if cfg.ner:
                ner_stage(doc, mem, cfg, known)                 # Stage 2a
            extract(doc, cfg)                                   # Stage 2
            write_all([doc], mem, cfg)                          # Stages 3-7
        except Exception as e:
            log(f"  ! FAILED {doc['source_id']}: {e}")
            mem["review_queue"].append({"kind": "error", "why": str(e)[:200],
                                        "text": doc["source_id"]})
    log("Stage 8 OPERATE")
    operate(mem, cfg)


if __name__ == "__main__":
    main()
