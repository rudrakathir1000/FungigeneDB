"""
MycoTF — Fungi Transcription Factor Explorer
Backend API Server (Python / Flask)

Wraps the UniProt REST API and provides structured endpoints
for the frontend to consume. Adds caching, CORS, error handling,
and optional BLAST/InterPro integration.

Run:
    pip install flask flask-cors requests
    python app.py

Endpoints:
    GET /api/search?q=GAL4&organism=Saccharomyces+cerevisiae&size=20
    GET /api/protein/<accession>
    GET /api/protein/<accession>/sequence
    GET /api/protein/<accession>/domains
    GET /api/protein/<accession>/go
    GET /api/protein/<accession>/ptm
    GET /api/protein/<accession>/xrefs
    GET /api/organisms          — list of supported fungi
    GET /api/health             — server status
"""

import os
import time
import hashlib
import json
import logging
from functools import wraps
from typing import Optional

import requests
from flask import Flask, jsonify, request, abort
from flask_cors import CORS

# ─────────────────────────────────────────
#  App Setup
# ─────────────────────────────────────────
app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────
#  Configuration
# ─────────────────────────────────────────
UNIPROT_BASE   = "https://rest.uniprot.org/uniprotkb"
INTERPRO_BASE  = "https://www.ebi.ac.uk/interpro/api"
REQUEST_TIMEOUT = 20          # seconds
CACHE_TTL       = 3600        # 1 hour in-memory cache TTL

# Fields requested from UniProt for full protein records
UNIPROT_FULL_FIELDS = ",".join([
    "accession", "reviewed", "id", "protein_name", "gene_names",
    "organism_name", "length", "sequence",
    "go", "cc_function", "cc_subcellular_location", "cc_ptm",
    "ft_domain", "ft_region", "ft_motif", "ft_binding",
    "ft_act_site", "ft_mod_res", "ft_signal", "ft_peptide",
    "ft_helix", "ft_strand", "ft_turn",
    "keyword",
    "xref_pdb", "xref_alphafolddb", "xref_string", "xref_intact",
    "xref_geneontology", "xref_pfam", "xref_interpro",
    "xref_ncbigene", "xref_kegg", "xref_biogrid", "xref_reactome",
    "cc_similarity", "entry_audit",
])

# Lightweight fields for search hit list
UNIPROT_SEARCH_FIELDS = ",".join([
    "accession", "reviewed", "id", "protein_name",
    "gene_names", "organism_name", "length", "keyword",
])

SUPPORTED_FUNGI = [
    {"name": "All Fungi",                       "taxon_id": 4751,   "filter": "taxonomy_id:4751"},
    {"name": "Saccharomyces cerevisiae",        "taxon_id": 559292, "filter": 'organism_name:"Saccharomyces cerevisiae"'},
    {"name": "Aspergillus nidulans",            "taxon_id": 227321, "filter": 'organism_name:"Aspergillus nidulans"'},
    {"name": "Neurospora crassa",               "taxon_id": 367110, "filter": 'organism_name:"Neurospora crassa"'},
    {"name": "Candida albicans",                "taxon_id": 237561, "filter": 'organism_name:"Candida albicans"'},
    {"name": "Schizosaccharomyces pombe",       "taxon_id": 284812, "filter": 'organism_name:"Schizosaccharomyces pombe"'},
    {"name": "Aspergillus fumigatus",           "taxon_id": 746128, "filter": 'organism_name:"Aspergillus fumigatus"'},
    {"name": "Cryptococcus neoformans",         "taxon_id": 235443, "filter": 'organism_name:"Cryptococcus neoformans"'},
    {"name": "Ustilago maydis",                 "taxon_id": 237631, "filter": 'organism_name:"Ustilago maydis"'},
    {"name": "Magnaporthe oryzae",              "taxon_id": 318829, "filter": 'organism_name:"Magnaporthe oryzae"'},
]

# ─────────────────────────────────────────
#  Simple In-Memory Cache
# ─────────────────────────────────────────
_cache: dict = {}

def cache_key(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.md5(raw.encode()).hexdigest()

def cache_get(key: str):
    entry = _cache.get(key)
    if entry and (time.time() - entry["ts"]) < CACHE_TTL:
        log.debug("Cache HIT  %s", key[:12])
        return entry["data"]
    return None

def cache_set(key: str, data):
    _cache[key] = {"ts": time.time(), "data": data}
    log.debug("Cache SET  %s", key[:12])

# ─────────────────────────────────────────
#  HTTP Helper
# ─────────────────────────────────────────
def uniprot_get(path: str, params: dict = None) -> dict:
    """GET request to UniProt REST API with retries."""
    url = f"{UNIPROT_BASE}{path}"
    headers = {"Accept": "application/json"}
    for attempt in range(3):
        try:
            resp = requests.get(url, params=params, headers=headers,
                                timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.Timeout:
            log.warning("UniProt timeout attempt %d for %s", attempt + 1, url)
            if attempt == 2:
                abort(504, description="UniProt API timed out")
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response else 500
            abort(status, description=f"UniProt returned {status}")
        except requests.exceptions.RequestException as e:
            log.error("UniProt request error: %s", e)
            abort(502, description="Failed to reach UniProt API")

def interpro_get(path: str, params: dict = None) -> dict:
    """GET request to InterPro REST API."""
    url = f"{INTERPRO_BASE}{path}"
    headers = {"Accept": "application/json"}
    try:
        resp = requests.get(url, params=params, headers=headers,
                            timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        log.warning("InterPro error: %s", e)
        return {}

# ─────────────────────────────────────────
#  Query Builder
# ─────────────────────────────────────────
def build_uniprot_query(q: str, organism: str) -> str:
    """
    Construct a UniProt query string scoped to fungi.
    Searches protein name AND gene name so common gene symbols work.
    """
    parts = []

    # Organism scope
    if organism:
        # Find matching filter
        match = next(
            (f["filter"] for f in SUPPORTED_FUNGI if f["name"] == organism),
            f'organism_name:"{organism}"'
        )
        parts.append(f"({match})")
    else:
        parts.append("(taxonomy_id:4751)")

    # Free-text across protein name and gene
    escaped = q.replace('"', '\\"')
    parts.append(
        f'(protein_name:"{escaped}" OR gene:"{escaped}" OR ({escaped}))'
    )

    return " AND ".join(parts)

# ─────────────────────────────────────────
#  Error Handlers
# ─────────────────────────────────────────
@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(502)
@app.errorhandler(504)
def handle_error(e):
    return jsonify({"error": True, "message": str(e.description),
                    "code": e.code}), e.code

# ─────────────────────────────────────────
#  Routes
# ─────────────────────────────────────────

@app.route("/api/health")
def health():
    """Server and upstream connectivity check."""
    try:
        resp = requests.get(f"{UNIPROT_BASE}/search",
                            params={"query": "GAL4 taxonomy_id:4751",
                                    "format": "json", "size": 1},
                            timeout=5)
        uniprot_ok = resp.status_code == 200
    except Exception:
        uniprot_ok = False

    return jsonify({
        "status": "ok",
        "timestamp": time.time(),
        "cache_entries": len(_cache),
        "upstream": {"uniprot": uniprot_ok}
    })


@app.route("/api/organisms")
def organisms():
    """Return supported fungi organisms list."""
    return jsonify({"organisms": SUPPORTED_FUNGI})


@app.route("/api/search")
def search():
    """
    Search fungi transcription factors via UniProt.

    Query params:
        q        — search term (gene name, protein, accession)
        organism — optional organism name filter
        size     — max results (default 20, max 50)
        reviewed — if 'true', restrict to Swiss-Prot (reviewed) only
        page     — cursor for pagination (UniProt link header)
    """
    q        = request.args.get("q", "").strip()
    organism = request.args.get("organism", "").strip()
    size     = min(int(request.args.get("size", 20)), 50)
    reviewed = request.args.get("reviewed", "false").lower() == "true"

    if not q:
        abort(400, description="Query parameter 'q' is required")

    # Build query
    query = build_uniprot_query(q, organism)
    if reviewed:
        query += " AND (reviewed:true)"

    ck = cache_key("search", query, size)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    log.info("SEARCH  q=%r  org=%r  size=%d", q, organism, size)

    data = uniprot_get("/search", params={
        "query":  query,
        "format": "json",
        "size":   size,
        "fields": UNIPROT_SEARCH_FIELDS,
    })

    results = data.get("results", [])

    # Shape results for frontend
    hits = []
    for entry in results:
        hits.append(_shape_hit(entry))

    payload = {
        "total":    len(hits),
        "query":    q,
        "organism": organism or "All Fungi",
        "hits":     hits,
    }

    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>")
def protein_detail(accession: str):
    """
    Full protein record for a given UniProt accession.
    Returns all available bioinformatics data.
    """
    accession = accession.strip().upper()
    ck = cache_key("protein", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    log.info("PROTEIN  %s", accession)
    data = uniprot_get(f"/{accession}", params={"format": "json",
                                                 "fields": UNIPROT_FULL_FIELDS})

    payload = _shape_full_protein(data)
    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>/sequence")
def protein_sequence(accession: str):
    """Return FASTA sequence and amino-acid composition."""
    accession = accession.strip().upper()
    ck = cache_key("seq", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    data = uniprot_get(f"/{accession}", params={"format": "json",
                                                 "fields": "accession,sequence,protein_name"})
    seq   = data.get("sequence", {}).get("value", "")
    name  = (data.get("proteinDescription", {})
                 .get("recommendedName", {})
                 .get("fullName", {})
                 .get("value", accession))

    composition = {}
    for aa in seq:
        composition[aa] = composition.get(aa, 0) + 1

    fasta = f">{accession} | {name}\n" + "\n".join(
        seq[i:i+60] for i in range(0, len(seq), 60)
    )

    payload = {
        "accession":   accession,
        "name":        name,
        "length":      len(seq),
        "sequence":    seq,
        "fasta":       fasta,
        "mol_weight":  data.get("sequence", {}).get("molWeight"),
        "crc64":       data.get("sequence", {}).get("crc64"),
        "composition": composition,
    }

    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>/domains")
def protein_domains(accession: str):
    """Return domain architecture and all structural features."""
    accession = accession.strip().upper()
    ck = cache_key("domains", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    data = uniprot_get(f"/{accession}", params={
        "format": "json",
        "fields": "accession,sequence,ft_domain,ft_region,ft_motif,ft_binding,"
                  "ft_act_site,ft_helix,ft_strand,ft_turn,ft_signal,ft_peptide",
    })

    features  = data.get("features", [])
    seq_len   = data.get("sequence", {}).get("length", 1)

    domain_types = {
        "domains":   ["Domain"],
        "regions":   ["Region"],
        "motifs":    ["Motif"],
        "binding":   ["Binding site"],
        "act_sites": ["Active site"],
        "helices":   ["Helix"],
        "strands":   ["Beta strand"],
        "turns":     ["Turn"],
        "signals":   ["Signal peptide", "Transit peptide", "Propeptide"],
    }

    grouped = {k: [] for k in domain_types}
    for feat in features:
        for group, types in domain_types.items():
            if feat.get("type") in types:
                grouped[group].append(_shape_feature(feat))

    payload = {
        "accession":  accession,
        "seq_length": seq_len,
        "features":   grouped,
        "all_features": [_shape_feature(f) for f in features],
    }

    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>/go")
def protein_go(accession: str):
    """Return Gene Ontology annotations grouped by namespace."""
    accession = accession.strip().upper()
    ck = cache_key("go", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    data = uniprot_get(f"/{accession}", params={"format": "json",
                                                 "fields": "accession,go,xref_geneontology"})

    refs = [r for r in data.get("uniProtKBCrossReferences", [])
            if r.get("database") == "GO"]

    def parse_go(refs_list):
        out = []
        for r in refs_list:
            props   = {p["key"]: p["value"] for p in r.get("properties", [])}
            go_term = props.get("GoTerm", "")
            ns_char = go_term[0] if go_term else ""
            ns_map  = {"P": "biological_process",
                       "F": "molecular_function",
                       "C": "cellular_component"}
            out.append({
                "id":        r["id"],
                "term":      go_term[2:] if len(go_term) > 2 else go_term,
                "namespace": ns_map.get(ns_char, "unknown"),
                "evidence":  props.get("GoEvidenceType", ""),
                "url":       f"https://www.ebi.ac.uk/QuickGO/term/{r['id']}",
            })
        return out

    go_terms = parse_go(refs)

    payload = {
        "accession": accession,
        "total":     len(go_terms),
        "molecular_function": [t for t in go_terms if t["namespace"] == "molecular_function"],
        "biological_process": [t for t in go_terms if t["namespace"] == "biological_process"],
        "cellular_component": [t for t in go_terms if t["namespace"] == "cellular_component"],
    }

    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>/ptm")
def protein_ptm(accession: str):
    """Return post-translational modification and processing features."""
    accession = accession.strip().upper()
    ck = cache_key("ptm", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    data = uniprot_get(f"/{accession}", params={
        "format": "json",
        "fields": "accession,ft_mod_res,ft_signal,ft_peptide,cc_ptm",
    })

    PTM_TYPES = [
        "Modified residue", "Glycosylation", "Lipidation",
        "Disulfide bond", "Cross-link", "Propeptide",
        "Signal peptide", "Transit peptide", "Chain", "Peptide",
    ]

    ptm_feats  = [f for f in data.get("features", []) if f.get("type") in PTM_TYPES]
    ptm_notes  = [
        " ".join(t["value"] for t in c.get("texts", []))
        for c in data.get("comments", [])
        if c.get("commentType") == "PTM"
    ]

    payload = {
        "accession":   accession,
        "notes":       " ".join(ptm_notes),
        "total":       len(ptm_feats),
        "modifications": [_shape_feature(f) for f in ptm_feats],
    }

    cache_set(ck, payload)
    return jsonify(payload)


@app.route("/api/protein/<accession>/xrefs")
def protein_xrefs(accession: str):
    """Return cross-references grouped by database category."""
    accession = accession.strip().upper()
    ck = cache_key("xrefs", accession)
    cached = cache_get(ck)
    if cached:
        return jsonify(cached)

    data = uniprot_get(f"/{accession}", params={
        "format": "json",
        "fields": "accession,xref_pdb,xref_alphafolddb,xref_string,xref_intact,"
                  "xref_geneontology,xref_pfam,xref_interpro,xref_ncbigene,"
                  "xref_kegg,xref_biogrid,xref_reactome",
    })

    DB_CATEGORIES = {
        "structure":    ["PDB", "AlphaFoldDB"],
        "interaction":  ["STRING", "IntAct", "BioGRID", "MINT"],
        "pathway":      ["KEGG", "Reactome", "UniPathway"],
        "gene":         ["NCBI Gene", "EnsemblFungi", "RefSeq"],
        "family_domain":["Pfam", "InterPro", "SUPFAM", "Gene3D", "PANTHER"],
        "ontology":     ["GO"],
    }

    DB_URLS = {
        "PDB":           lambda i: f"https://www.rcsb.org/structure/{i}",
        "AlphaFoldDB":   lambda i: f"https://alphafold.ebi.ac.uk/entry/{i}",
        "STRING":        lambda i: f"https://string-db.org/network/{i}",
        "IntAct":        lambda i: f"https://www.ebi.ac.uk/intact/query/{i}",
        "KEGG":          lambda i: f"https://www.genome.jp/entry/{i}",
        "Reactome":      lambda i: f"https://reactome.org/PathwayBrowser/#{i}",
        "NCBI Gene":     lambda i: f"https://www.ncbi.nlm.nih.gov/gene/{i}",
        "EnsemblFungi":  lambda i: f"https://fungi.ensembl.org/id/{i}",
        "Pfam":          lambda i: f"https://www.ebi.ac.uk/interpro/entry/pfam/{i}",
        "InterPro":      lambda i: f"https://www.ebi.ac.uk/interpro/entry/InterPro/{i}",
        "GO":            lambda i: f"https://www.ebi.ac.uk/QuickGO/term/{i}",
    }

    grouped = {cat: [] for cat in DB_CATEGORIES}
    other   = []

    categorised_dbs = {db for dbs in DB_CATEGORIES.values() for db in dbs}

    for ref in data.get("uniProtKBCrossReferences", []):
        db = ref.get("database", "")
        url_fn = DB_URLS.get(db)
        item = {
            "database": db,
            "id":       ref.get("id", ""),
            "url":      url_fn(ref.get("id", "")) if url_fn else None,
            "properties": {p["key"]: p["value"]
                           for p in ref.get("properties", [])},
        }
        placed = False
        for cat, dbs in DB_CATEGORIES.items():
            if db in dbs:
                grouped[cat].append(item)
                placed = True
                break
        if not placed:
            other.append(item)

    payload = {"accession": accession, "categories": grouped, "other": other}
    cache_set(ck, payload)
    return jsonify(payload)


# ─────────────────────────────────────────
#  Shape Helpers
# ─────────────────────────────────────────
def _shape_hit(entry: dict) -> dict:
    """Lightweight summary for search hit list."""
    p_desc = entry.get("proteinDescription", {})
    rec    = p_desc.get("recommendedName", {})
    sub    = p_desc.get("submittedName", [{}])
    pname  = (rec.get("fullName", {}).get("value")
              or (sub[0].get("fullName", {}).get("value") if sub else None)
              or "Unknown protein")

    genes    = entry.get("genes", [])
    gene_sym = [g["geneName"]["value"] for g in genes if "geneName" in g]

    kws   = [k["name"].lower() for k in entry.get("keywords", [])]
    is_tf = any("transcription" in k for k in kws) or "transcription" in pname.lower()

    return {
        "accession":  entry.get("primaryAccession", ""),
        "entry_id":   entry.get("uniProtkbId", ""),
        "protein":    pname,
        "genes":      gene_sym,
        "organism":   entry.get("organism", {}).get("scientificName", ""),
        "taxon_id":   entry.get("organism", {}).get("taxonId"),
        "length":     entry.get("sequence", {}).get("length"),
        "reviewed":   entry.get("entryType", "") == "UniProtKB reviewed (Swiss-Prot)",
        "is_tf":      is_tf,
        "keywords":   [k["name"] for k in entry.get("keywords", [])][:8],
    }


def _shape_full_protein(entry: dict) -> dict:
    """Full structured protein record."""
    hit = _shape_hit(entry)

    # Function comments
    funcs   = [c for c in entry.get("comments", []) if c.get("commentType") == "FUNCTION"]
    func_tx = " ".join(t["value"] for c in funcs for t in c.get("texts", []))

    # Subcellular location
    sub_locs = [c for c in entry.get("comments", [])
                if c.get("commentType") == "SUBCELLULAR LOCATION"]
    locations = [s["location"]["value"]
                 for c in sub_locs
                 for s in c.get("subcellularLocations", [])
                 if "location" in s]

    # PTM comments
    ptm_cs   = [c for c in entry.get("comments", []) if c.get("commentType") == "PTM"]
    ptm_note = " ".join(t["value"] for c in ptm_cs for t in c.get("texts", []))

    # Similarity comments
    sim_cs   = [c for c in entry.get("comments", []) if c.get("commentType") == "SIMILARITY"]
    sim_note = " ".join(t["value"] for c in sim_cs for t in c.get("texts", []))

    audit = entry.get("entryAudit", {})
    seq   = entry.get("sequence", {})

    return {
        **hit,
        "function":          func_tx,
        "subcellular_loc":   locations,
        "ptm_note":          ptm_note,
        "similarity":        sim_note,
        "lineage":           entry.get("organism", {}).get("lineage", []),
        "created":           audit.get("firstPublicDate"),
        "last_modified":     audit.get("lastAnnotationUpdateDate"),
        "sequence": {
            "value":      seq.get("value", ""),
            "length":     seq.get("length"),
            "mol_weight": seq.get("molWeight"),
            "crc64":      seq.get("crc64"),
        },
        "features": [_shape_feature(f) for f in entry.get("features", [])],
        "keywords": [{"id": k.get("id"), "name": k["name"]}
                     for k in entry.get("keywords", [])],
        "xrefs":    entry.get("uniProtKBCrossReferences", []),
        "go_count": sum(1 for r in entry.get("uniProtKBCrossReferences", [])
                        if r.get("database") == "GO"),
    }


def _shape_feature(feat: dict) -> dict:
    """Normalise a UniProt feature annotation."""
    loc   = feat.get("location", {})
    start = loc.get("start", {}).get("value")
    end   = loc.get("end",   {}).get("value")
    evs   = [e.get("evidenceCode", "") for e in feat.get("evidences", [])]
    return {
        "type":        feat.get("type", ""),
        "description": feat.get("description", ""),
        "start":       start,
        "end":         end,
        "length":      (end - start + 1) if (start and end) else None,
        "evidences":   evs,
    }


# ─────────────────────────────────────────
#  Cache Admin (dev only)
# ─────────────────────────────────────────
@app.route("/api/cache/clear", methods=["POST"])
def clear_cache():
    count = len(_cache)
    _cache.clear()
    return jsonify({"cleared": count})

@app.route("/api/cache/stats")
def cache_stats():
    return jsonify({"entries": len(_cache),
                    "keys": list(_cache.keys())[:20]})

# ─────────────────────────────────────────
#  Entry Point
# ─────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("DEBUG", "true").lower() == "true"
    log.info("MycoTF backend starting on port %d  debug=%s", port, debug)
    app.run(host="0.0.0.0", port=port, debug=debug)
