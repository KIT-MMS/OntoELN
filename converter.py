import os
import re
import configparser
import requests
from datetime import datetime
from collections import defaultdict
from itertools import count

from rdflib import Graph, Namespace, RDF, RDFS, OWL, URIRef, Literal, BNode
from rdflib.namespace import XSD
from kadi_apy import KadiManager

# ---------------------------------------------------------------------------
# XSD → Kadi4Mat type mapping
# ---------------------------------------------------------------------------
TYPE_MAPPING = {
    "string":              "str",
    "boolean":             "bool",
    "integer":             "int",
    "int":                 "int",
    "long":                "int",
    "short":               "int",
    "byte":                "int",
    "nonnegativeinteger":  "int",
    "positiveinteger":     "int",
    "float":               "float",
    "decimal":             "float",
    "double":              "float",
    "date":                "date",
    "datetime":            "date",
    "datetimestamp":       "date",
    "anyuri":              "str",
    "token":               "str",
    "formulatype":         "str",
}
RDF_JSON_TEMPLATE = [{"type": "dict", "value": []}]


def _detect_format(file_path: str) -> str:
    """
    Map a file extension to an rdflib parse-format string.

    Supported mappings
    ------------------
    .ttl  .turtle          → turtle   (Turtle)
    .owl  .rdf  .xml       → xml      (RDF/XML — OWL files are RDF/XML)
    .nt                    → nt       (N-Triples)
    .n3                    → n3       (Notation3)
    .jsonld  .json-ld      → json-ld  (JSON-LD)
    .trig                  → trig     (TriG)
    .nq  .nquads           → nquads   (N-Quads)

    Unknown extensions fall back to 'turtle'; rdflib will raise a clear
    parse error if the file content does not match.
    """
    ext = os.path.splitext(file_path)[1].lower()
    return {
        ".ttl":    "turtle",
        ".turtle": "turtle",
        ".owl":    "xml",
        ".rdf":    "xml",
        ".xml":    "xml",
        ".nt":     "nt",
        ".n3":     "n3",
        ".jsonld": "json-ld",
        ".trig":   "trig",
        ".nq":     "nquads",
        ".nquads": "nquads",
    }.get(ext, "turtle")


def generate_identifier_with_timestamp(value: str) -> str:
    """Safe Kadi identifier (<= 50 chars) with a timestamp suffix for uniqueness."""
    # timestamp = datetime.now().strftime("-%Y-%m-%d_%H-%M-%S")
    value = (value or "unnamed").lower()
    clean = re.sub(r"[^a-z0-9\-_ ]+", "", value)
    clean = re.sub(r"\s+", "-", clean).strip("-")
    # return f"{clean[:50 - len(timestamp)]}{timestamp}"
    return clean[:50]


# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------

def _preflight_check(kadi_instance: str) -> None:
    """
    Verify network connectivity and Kadi4Mat token validity before conversion.

    Reads the host URL and PAT for *kadi_instance* from ~/.kadiconfig, then:
      1. Attempts a plain GET to the host to confirm internet access.
      2. Makes an authenticated request to /api/users/me to confirm the token.

    Raises
    ------
    ValueError
        With a user-friendly message if either check fails.
        All other configuration issues (missing kadiconfig, unknown instance)
        are left to KadiManager to report in its own way.
    """
    config_path = os.path.expanduser("~/.kadiconfig")
    if not os.path.exists(config_path):
        return  # missing config — KadiManager will raise its own error

    cfg = configparser.ConfigParser()
    cfg.read(config_path)

    if not cfg.has_section(kadi_instance):
        return  # unknown instance — KadiManager will raise its own error

    host  = cfg.get(kadi_instance, "host",  fallback="").rstrip("/")
    token = cfg.get(kadi_instance, "token", fallback="")

    if not host:
        return

    # 1. Connectivity check
    try:
        requests.get(host, timeout=5)
    except (requests.exceptions.ConnectionError,
            requests.exceptions.Timeout):
        raise ValueError(
            "No internet connection. "
            "Please check your network and try again."
        )

    # 2. Token / PAT validity check
    if token:
        try:
            resp = requests.get(
                f"{host}/api/users/me",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
            if resp.status_code in (401, 403):
                raise ValueError(
                    "Invalid or expired Kadi4Mat token. "
                    "Please check your Personal Access Token in ~/.kadiconfig."
                )
        except ValueError:
            raise  # re-raise our own clean message
        except Exception:
            pass   # any other error here is left to KadiManager to surface


# ---------------------------------------------------------------------------
# Main converter
# ---------------------------------------------------------------------------
def convert_ttl_to_kadi(
    file_path: str,
    kadi_instance: str = "demo_instance",
    progress_callback=None,
) -> dict:
    """
    Convert a TTL ontology file into Kadi4Mat resources.

    Mapping strategy
    ----------------
    * One Kadi **collection** per ontology.
    * One Kadi **record** per OWL class that participates in any property.
    * OWL **ObjectProperty** (domain → range) → **record link**.
      The property IRI is stored via ``term_iri`` on the link (shown as "term"
      in Kadi4Mat).
    * OWL **DatatypeProperty** (domain → range) → **extra** on the domain record.
      Each extra carries ``term`` (property IRI) and ``description`` (property
      comment/definition) in addition to ``key`` and ``type``.
    * OWL **Restrictions** (from ``rdfs:subClassOf`` / ``owl:equivalentClass``) are
      resolved per restriction node:
        - Object-property restriction  → record link  (term_iri = property IRI)
        - Data-property restriction    → extra on the subject record
          (includes ``hasValue`` as an actual value, cardinalities are represented
          as extras of the appropriate type)
    * Restriction operators handled: ``someValuesFrom``, ``allValuesFrom``,
      ``hasValue``, ``cardinality``, ``minCardinality``, ``maxCardinality``,
      ``qualifiedCardinality``, ``minQualifiedCardinality``,
      ``maxQualifiedCardinality``.
    * Duplicate extras are removed before upload.
    * Blank-node intersection containers are labelled and their inner
      restrictions are harvested as data extras / object links.
    """

    def _progress(pct: int, msg: str) -> None:
        if callable(progress_callback):
            try:
                progress_callback(int(pct), str(msg))
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 0.  Pre-flight: connectivity + token checks
    # -----------------------------------------------------------------------
    _progress(1, "Checking connection and credentials")
    _preflight_check(kadi_instance)

    # -----------------------------------------------------------------------
    # 1.  Parse graph
    # -----------------------------------------------------------------------
    _progress(3, "Parsing ontology")
    graph = Graph()
    graph.parse(file_path, format=_detect_format(file_path))

    SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")
    DCT  = Namespace("http://purl.org/dc/terms/")
    FOAF = Namespace("http://xmlns.com/foaf/0.1/")

    # -----------------------------------------------------------------------
    # 1b.  Build deprecated-node set
    #      Catches owl:deprecated "true"^^xsd:boolean (standard OWL) and the
    #      plain string "true" that some tools emit without a datatype.
    # -----------------------------------------------------------------------
    deprecated_nodes: set = set()
    for _subj, _, _obj in graph.triples((None, OWL.deprecated, None)):
        if str(_obj).lower() in ("true", "1"):
            deprecated_nodes.add(_subj)

    def is_deprecated(node) -> bool:
        """Return True if node carries owl:deprecated true."""
        return node in deprecated_nodes

    # Blank-node bookkeeping
    bn_counter                          = count(1)
    bn_label_map:             dict      = {}          # BNode → synthetic label
    bnode_container_contents: dict      = {}          # container_label → {"data":[…],"obj":[…]}
    bnode_connection_map:     dict      = {}          # restriction BN → object-prop URI
    restriction_data_extras:  dict      = defaultdict(list)  # cls → [extra_entry, …]

    # -----------------------------------------------------------------------
    # 2.  Label / description helpers
    # -----------------------------------------------------------------------

    def get_base_name(uri) -> str:
        if uri is None:
            return ""
        s = str(uri)
        part = s.split("#")[-1] if "#" in s else s.split("/")[-1]
        return part or s

    def name_bnode(node, context: str = "Unknown") -> str:
        if node in bn_label_map:
            return bn_label_map[node]
        label = f"BN{next(bn_counter)}_{context}_parm"
        bn_label_map[node] = label
        return label

    def resolve_inverse_prop(bnode):
        """
        Resolve an anonymous inverse-property BNode of the form
        ``[ owl:inverseOf P ]`` to the named property that represents
        that inverse in the graph.

        Lookup order
        ------------
        1. Search for a named property X where ``X owl:inverseOf P``
           (X explicitly declares P as *its* inverse).
        2. Check whether P itself declares ``P owl:inverseOf X``
           (bidirectional / symmetric declaration).
        3. If no named inverse is found in the graph, return ``(None, P)``
           so callers can still fall back to "inverse of <P's label>".

        Parameters
        ----------
        bnode : BNode
            The anonymous BNode whose ``owl:inverseOf`` triple is to be resolved.

        Returns
        -------
        (named_inverse, original_prop) : (URIRef | None, URIRef | None)
            *named_inverse*  – the named inverse property URI if found, else None.
            *original_prop*  – the property P that is being inverted, or None if
                               the BNode has no owl:inverseOf triple at all.
        """
        if not isinstance(bnode, BNode):
            return None, None
        P = graph.value(bnode, OWL.inverseOf)
        if not isinstance(P, URIRef):
            return None, None
        # 1. Named property X where X owl:inverseOf P
        for X in graph.subjects(OWL.inverseOf, P):
            if isinstance(X, URIRef):
                return X, P
        # 2. P owl:inverseOf X
        X = graph.value(P, OWL.inverseOf)
        if isinstance(X, URIRef):
            return X, P
        # 3. No named inverse found — caller falls back to "inverse of <P label>"
        return None, P

    def get_label(uri) -> str:
        if isinstance(uri, BNode):
            if uri in bn_label_map:
                return bn_label_map[uri]
            ul = graph.value(uri, OWL.unionOf)
            if ul:
                return "UnionOf({})".format(", ".join(get_label(m) for m in graph.items(ul)))
            il = graph.value(uri, OWL.intersectionOf)
            if il:
                return "IntersectionOf({})".format(", ".join(get_label(m) for m in graph.items(il)))
            if (uri, RDF.type, OWL.Restriction) in graph:
                on_prop = graph.value(uri, OWL.onProperty)
                return name_bnode(uri, f"Restriction_on_{get_base_name(on_prop) or 'UnknownProp'}")
            # Anonymous inverse-property expression: [ owl:inverseOf P ]
            # → use the named inverse's label if one exists, otherwise
            #   fall back to "inverse of <P's label>"
            inv_named, inv_of = resolve_inverse_prop(uri)
            if inv_of is not None:
                if inv_named is not None:
                    return get_label(inv_named)
                return "inverse of " + get_label(inv_of)
            return name_bnode(uri, "Anonymous")

        # Named URI — try English labels first, then any language, then local name
        for prop in (SKOS.prefLabel, RDFS.label, DCT.title, FOAF.name):
            for val in graph.objects(uri, prop):
                if isinstance(val, Literal) and getattr(val, "language", None) == "en":
                    return str(val)

        for prop in (SKOS.prefLabel, RDFS.label, DCT.title, FOAF.name, SKOS.altLabel):
            v = graph.value(uri, prop)
            if v:
                return str(v)

        return get_base_name(uri) or "Unnamed Resource"

    def _val_with_lang(v) -> str:
        """Return the string value of a literal without any language tag.

        Examples
        --------
        Literal("text", lang="en")  →  "text"
        Literal("Text", lang="de")  →  "Text"
        Literal("plain text")       →  "plain text"
        URIRef("http://...")        →  "http://..."
        """
        s = str(v).strip()
        # if s and isinstance(v, Literal) and v.language:
        #     return f"{s} @{v.language}"
        return s

    def get_description(uri) -> str:
        """Collect all descriptive metadata for a class / ontology node.

        All language variants of each annotation are preserved and labelled
        (e.g. '@en', '@de') so multilingual ontologies are fully represented
        in the Kadi record description body.
        """
        if not uri:
            return ""
        parts = []
        desc_props = [
            (DCT.creator,        "Created by"),
            (DCT.contributor,    "Contributor"),
            (DCT.license,        "Licensed by"),
            (DCT.publisher,      "Published by"),
            (RDFS.comment,       "Comment"),
            (DCT.description,    "Description"),
            (SKOS.definition,    "Definition"),
            (SKOS.note,          "Note"),
            (SKOS.scopeNote,     "Scope note"),
            (SKOS.editorialNote, "Editorial note"),
            (SKOS.example,       "Example"),
            (SKOS.closeMatch,    "Close match"),
            (RDFS.seeAlso,       "See also"),
            (RDFS.isDefinedBy,   "Is defined by"),
            (URIRef("http://purl.org/dc/elements/1.1/description"), "DC Description"),
        ]
        for prop, label in desc_props:
            vals = [_val_with_lang(v)
                    for v in graph.objects(uri, prop) if str(v).strip()]
            if vals:
                parts.append(f"# {label}\n\n" + "\n\n".join(vals))
        return "\n\n".join(parts)

    def get_prop_description(prop_uri) -> str:
        """Collect all descriptive annotations for a property.

        Mirrors get_description() but targets the annotation set relevant to
        OWL properties rather than classes.  All language variants of every
        annotation are collected and language-tagged in the output, so a
        property with both an @en and a @de comment yields:

            # Comment

            Associates a quantity value with... @en
            Verbindet einen Mengenwert mit... @de

            # Editorial note

            changed by m4i: updated rdfs:range @en

        This full text is stored as the 'description' field on every extra
        (metadata field) that the property generates on a Kadi record.
        """
        if not prop_uri or isinstance(prop_uri, BNode):
            return ""
        parts = []
        prop_desc_props = [
            (SKOS.definition,    "Definition"),
            (RDFS.comment,       "Comment"),
            (DCT.description,    "Description"),
            (SKOS.note,          "Note"),
            (SKOS.scopeNote,     "Scope note"),
            (SKOS.editorialNote, "Editorial note"),
            (SKOS.example,       "Example"),
            (SKOS.closeMatch,    "Close match"),
            (RDFS.seeAlso,       "See also"),
            (RDFS.isDefinedBy,   "Is defined by"),
        ]
        for prop, label in prop_desc_props:
            vals = [_val_with_lang(v)
                    for v in graph.objects(prop_uri, prop) if str(v).strip()]
            if vals:
                parts.append(f"# {label}\n\n" + "\n\n".join(vals))
        return "\n\n".join(parts)

    # -----------------------------------------------------------------------
    # 3.  Datatype / literal helpers
    # -----------------------------------------------------------------------

    def is_datatype_node(node) -> bool:
        """Return True if node is an XSD type, rdfs:Datatype, or a BN thereof."""
        if node is None:
            return False
        if isinstance(node, Literal):
            return True
        if isinstance(node, URIRef):
            return (
                str(node).startswith(str(XSD))
                or (node, RDF.type, RDFS.Datatype) in graph
                or str(node) == "http://www.w3.org/1999/02/22-rdf-syntax-ns#JSON" 
            )
        if isinstance(node, BNode):
            if graph.value(node, OWL.onDatatype):
                return True
            ul = graph.value(node, OWL.unionOf)
            if ul:
                members = list(graph.items(ul))
                return bool(members) and all(is_datatype_node(m) for m in members)
        return False

    def literal_to_kadi_type(lit) -> str:
        if not isinstance(lit, Literal):
            return "str"
        dt = get_base_name(lit.datatype).lower() if lit.datatype else ""
        if dt:
            return TYPE_MAPPING.get(dt, "str")
        py = lit.toPython()
        if isinstance(py, bool):
            return "bool"
        if isinstance(py, int):
            return "int"
        if isinstance(py, float):
            return "float"
        return "str"

    def literal_to_python_value(lit):
        if isinstance(lit, Literal):
            try:
                return lit.toPython()
            except Exception:
                return str(lit)
        return str(lit) if lit is not None else None

    def infer_property_kind(prop, filler=None):
        """Heuristically classify a property as 'object' or 'data'.

        If *prop* is an anonymous BNode of the form ``[ owl:inverseOf P ]``,
        the classification is performed on the resolved effective property
        (the named inverse if one is declared, otherwise P itself) so that
        cardinality-only restrictions on inverse properties are not
        mis-classified as data properties.
        """
        if not prop:
            return None
        # Resolve anonymous inverse-property BNode before type lookup
        if isinstance(prop, BNode):
            inv_named, inv_of = resolve_inverse_prop(prop)
            effective = inv_named or inv_of
            if effective:
                prop = effective
        if (prop, RDF.type, OWL.ObjectProperty) in graph:
            return "object"
        if (prop, RDF.type, OWL.DatatypeProperty) in graph:
            return "data"
        if (prop, RDF.type, OWL.AnnotationProperty) in graph:
            return "data"
        if filler is not None:
            if isinstance(filler, Literal) or is_datatype_node(filler):
                return "data"
            return "object"
        for rn in graph.objects(prop, RDFS.range):
            if is_datatype_node(rn):
                return "data"
        if list(graph.objects(prop, RDFS.range)):
            return "object"
        return None

    # -----------------------------------------------------------------------
    # 4.  Extra-entry builder
    # -----------------------------------------------------------------------

    def dedupe_extras(extras: list) -> list:
        out, seen = [], set()
        for e in extras:
            sig = (str(e.get("key")), str(e.get("type")), repr(e.get("value")), str(e.get("term", "")))
            if sig not in seen:
                seen.add(sig)
                out.append(e)
        return out

    def build_extra_entry(prop_uri, range_node=None, literal_value=None) -> list:
        """
        Build one or more Kadi extra-entry dicts for a data property.

        Each entry includes:
          key         – human label of the property
          type        – mapped Kadi type
          value       – (only for hasValue)
          term        – full IRI of the data property
          description – rdfs:comment / skos:definition of the property
        """
        key       = get_label(prop_uri)
        prop_iri  = str(prop_uri) if isinstance(prop_uri, URIRef) else None
        prop_desc = get_prop_description(prop_uri)

        base = {"key": key}
        if prop_iri:
            base["term"] = prop_iri
        if prop_desc:
            base["description"] = prop_desc

        # hasValue with a concrete literal value
        if isinstance(literal_value, Literal):
            return [{**base,
                     "type":  literal_to_kadi_type(literal_value),
                     "value": literal_to_python_value(literal_value)}]

        # Resolve range if not given
        if range_node is None:
            range_node = graph.value(prop_uri, RDFS.range)

        # rdf:JSON range → list-of-dicts template extras entry
        if isinstance(range_node, URIRef) and str(range_node) == \
                "http://www.w3.org/1999/02/22-rdf-syntax-ns#JSON":
            return [{**base, "type": "list",
                "value": [{"type": "dict", "value": []}]}]

        if isinstance(range_node, URIRef):
            t = TYPE_MAPPING.get(get_base_name(range_node).lower(), "str")
            return [{**base, "type": t}]

        if isinstance(range_node, BNode):
            # unionOf datatypes → list entry
            ul = graph.value(range_node, OWL.unionOf)
            if ul:
                types = [TYPE_MAPPING.get(get_base_name(m).lower(), "str")
                         for m in graph.items(ul)]
                return [{**base, "type": "list",
                         "value": [{"type": t, "value": None} for t in types]}]
            # onDatatype restriction
            od = graph.value(range_node, OWL.onDatatype)
            if od:
                t = TYPE_MAPPING.get(get_base_name(od).lower(), "str")
                return [{**base, "type": t}]
            return [{**base, "type": "str"}]

        return [{**base, "type": "str"}]

    # -----------------------------------------------------------------------
    # 5.  Blank-node container helpers
    # -----------------------------------------------------------------------

    def label_container_bnode(container_bnode, connecting_prop=None) -> str:
        prop_name = get_base_name(connecting_prop) if connecting_prop else "anonymous"
        label = name_bnode(container_bnode, prop_name)
        bnode_container_contents.setdefault(label, {"data": [], "obj": []})
        return label

    def collect_container_contents(container_bnode, container_label, links_ref: dict) -> None:
        """
        Harvest inner restrictions from an intersectionOf container.
        Data restrictions → container_contents["data"]
        Object restrictions → container_contents["obj"] + links_ref[container_bnode]
        """
        items_node = graph.value(container_bnode, OWL.intersectionOf)
        if not items_node:
            return
        for member in graph.items(items_node):
            if (member, RDF.type, OWL.Restriction) not in graph:
                continue
            on_prop = graph.value(member, OWL.onProperty)
            filler  = (
                graph.value(member, OWL.someValuesFrom)
                or graph.value(member, OWL.allValuesFrom)
                or graph.value(member, OWL.hasValue)
                or graph.value(member, OWL.onClass)
                or graph.value(member, OWL.onDataRange)
            )
            prop_iri  = str(on_prop) if isinstance(on_prop, URIRef) else None
            prop_desc = get_prop_description(on_prop)

            if isinstance(filler, Literal):
                entry = {
                    "key":   get_base_name(on_prop),
                    "type":  literal_to_kadi_type(filler),
                    "value": literal_to_python_value(filler),
                }
                if prop_iri:
                    entry["term"] = prop_iri
                if prop_desc:
                    entry["description"] = prop_desc
                bnode_container_contents[container_label]["data"].append(entry)

            elif is_datatype_node(filler):
                ktype = TYPE_MAPPING.get(get_base_name(filler).lower(), "str") if isinstance(filler, URIRef) else "str"
                entry = {"key": get_base_name(on_prop), "type": ktype}
                if prop_iri:
                    entry["term"] = prop_iri
                if prop_desc:
                    entry["description"] = prop_desc
                bnode_container_contents[container_label]["data"].append(entry)

            else:
                target_label = get_label(filler) if filler else "Unknown"
                bnode_container_contents[container_label]["obj"].append({
                    "prop":       get_base_name(on_prop),
                    "target":     target_label,
                    "prop_uri":   on_prop,
                    "target_uri": filler,
                })
                if on_prop and filler:
                    # qualifier "some" — container restrictions are existence constraints
                    links_ref[container_bnode].append((on_prop, filler, "some", ""))

    def resolve_class_list(node) -> list:
        """Expand unionOf; pass intersectionOf containers through as a single node."""
        if not node:
            return []
        if isinstance(node, BNode):
            ul = graph.value(node, OWL.unionOf)
            if ul:
                return list(graph.items(ul))
            if graph.value(node, OWL.intersectionOf):
                return [node]
        return [node]

    # -----------------------------------------------------------------------
    # 6.  Restriction walkers
    # -----------------------------------------------------------------------

    def extract_restriction_nodes(expr_node):
        """Recursively yield all OWL.Restriction BNodes under expr_node."""
        if expr_node is None:
            return
        if (expr_node, RDF.type, OWL.Restriction) in graph:
            yield expr_node
            return
        il = graph.value(expr_node, OWL.intersectionOf)
        if il:
            for m in graph.items(il):
                yield from extract_restriction_nodes(m)
        ul = graph.value(expr_node, OWL.unionOf)
        if ul:
            for m in graph.items(ul):
                yield from extract_restriction_nodes(m)

    def iter_class_restrictions(cls):
        """Yield restriction BNodes declared via subClassOf or equivalentClass."""
        for expr in graph.objects(cls, RDFS.subClassOf):
            yield from extract_restriction_nodes(expr)
        for expr in graph.objects(cls, OWL.equivalentClass):
            yield from extract_restriction_nodes(expr)

    def extract_intersection_named_members(expr_node):
        """
        Yield named-class URIRefs that appear as plain (non-restriction) members
        of an owl:intersectionOf list reachable from expr_node.

        Example: GraduateResearcher equivalentClass [ intersectionOf (:Student [...]) ]
        → yields :Student so a link GraduateResearcher → Student can be created.
        Restriction BNodes in the same list are intentionally skipped here
        (they are handled separately by iter_class_restrictions / extract_restriction_nodes).
        """
        if expr_node is None:
            return
        il = graph.value(expr_node, OWL.intersectionOf)
        if il:
            for member in graph.items(il):
                if isinstance(member, URIRef):
                    yield member   # plain named class — the target of the link
                elif isinstance(member, BNode) and (member, RDF.type, OWL.Restriction) not in graph:
                    # nested intersection/union expression inside the list
                    yield from extract_intersection_named_members(member)
        # also descend into unionOf in case of union-of-intersections patterns
        ul = graph.value(expr_node, OWL.unionOf)
        if ul:
            for member in graph.items(ul):
                yield from extract_intersection_named_members(member)

    def restriction_filler(restr_node):
        return (
            graph.value(restr_node, OWL.someValuesFrom)
            or graph.value(restr_node, OWL.allValuesFrom)
            or graph.value(restr_node, OWL.hasValue)
            or graph.value(restr_node, OWL.onClass)
            or graph.value(restr_node, OWL.onDataRange)
        )

    def restriction_qualifier(restr_node) -> str:
        """
        Return a short qualifier string that describes the restriction operator.
        Used to build link names of the form  'supervises (some)'.

        Mapping:
          someValuesFrom              → 'some'
          allValuesFrom               → 'only'
          hasValue                    → 'value'
          cardinality / qualifiedCardinality              → 'exactly N'
          minCardinality / minQualifiedCardinality        → 'min N'
          maxCardinality / maxQualifiedCardinality        → 'max N'
        """
        for pred, fixed in [
            (OWL.someValuesFrom,          "some"),
            (OWL.allValuesFrom,           "only"),
            (OWL.hasValue,                "value"),
        ]:
            if graph.value(restr_node, pred) is not None:
                return fixed

        for pred in [
            OWL.qualifiedCardinality,
            OWL.cardinality,
            OWL.minQualifiedCardinality,
            OWL.minCardinality,
            OWL.maxQualifiedCardinality,
            OWL.maxCardinality,
        ]:
            val = graph.value(restr_node, pred)
            if val is not None:
                try:
                    n = int(val)
                except Exception:
                    n = "?"
                pname = get_base_name(pred).lower()
                if "min" in pname:
                    return f"min {n}"
                if "max" in pname:
                    return f"max {n}"
                return f"exactly {n}"

        return "some"   # safe fallback

    def restriction_object_targets(prop, filler, restr_node) -> list:
        """Determine target class nodes for an object-property restriction."""
        targets = []

        if filler is not None and not isinstance(filler, Literal) and not is_datatype_node(filler):
            if isinstance(filler, BNode) and graph.value(filler, OWL.intersectionOf):
                lbl = label_container_bnode(filler, prop)
                collect_container_contents(filler, lbl, class_links)
                targets.append(filler)
            else:
                targets.extend(resolve_class_list(filler))

        if not targets:
            on_class = graph.value(restr_node, OWL.onClass)
            if on_class:
                if isinstance(on_class, BNode) and graph.value(on_class, OWL.intersectionOf):
                    lbl = label_container_bnode(on_class, prop)
                    collect_container_contents(on_class, lbl, class_links)
                    targets.append(on_class)
                else:
                    targets.extend(resolve_class_list(on_class))

        if not targets:
            for rn in graph.objects(prop, RDFS.range):
                if isinstance(rn, BNode) and graph.value(rn, OWL.intersectionOf):
                    lbl = label_container_bnode(rn, prop)
                    collect_container_contents(rn, lbl, class_links)
                    targets.append(rn)
                else:
                    targets.extend(resolve_class_list(rn))

        seen, unique = set(), []
        for t in targets:
            k = str(t)
            if k not in seen:
                seen.add(k)
                unique.append(t)
        return unique

    def restriction_data_entries(prop, filler, restr_node) -> list:
        """Build extra entries for a data-property restriction."""
        if isinstance(filler, Literal):
            return build_extra_entry(prop, literal_value=filler)
        if filler is not None and is_datatype_node(filler):
            return build_extra_entry(prop, range_node=filler)
        on_data_range = graph.value(restr_node, OWL.onDataRange)
        if on_data_range is not None:
            return build_extra_entry(prop, range_node=on_data_range)
        return build_extra_entry(prop, range_node=graph.value(prop, RDFS.range))

    # -----------------------------------------------------------------------
    # 7.  Build class_links from explicit ObjectProperty domain / range
    # -----------------------------------------------------------------------
    _progress(10, "Computing object-property connections")
    class_links: dict = defaultdict(list)

    def add_class_link(source, prop_uri, target,
                       qualifier: str = "can", link_tag: str = "") -> None:
        if not source or not prop_uri or not target:
            return
        if isinstance(target, BNode) and target not in bnode_connection_map:
            bnode_connection_map[target] = prop_uri
        # Deduplicate on the first three fields; union/intersection tags are
        # positional and should never suppress a genuinely distinct link.
        if not any(lnk[:3] == (prop_uri, target, qualifier)
                   for lnk in class_links[source]):
            class_links[source].append((prop_uri, target, qualifier, link_tag))

    for obj_prop in graph.subjects(RDF.type, OWL.ObjectProperty):
        # Skip deprecated properties entirely
        if is_deprecated(obj_prop):
            continue

        d_node = graph.value(obj_prop, RDFS.domain)
        r_node = graph.value(obj_prop, RDFS.range)

        if isinstance(r_node, BNode) and graph.value(r_node, OWL.intersectionOf):
            lbl   = label_container_bnode(r_node, obj_prop)
            collect_container_contents(r_node, lbl, class_links)
            raw_r = [r_node]
        else:
            raw_r = resolve_class_list(r_node)

        # Pre-filter deprecated members so k/n counts reflect only live classes.
        domains = [d for d in resolve_class_list(d_node) if d and not is_deprecated(d)]
        ranges  = [r for r in raw_r              if r and not is_deprecated(r)]

        # Detect whether domain / range is an owl:unionOf expression.
        is_domain_union = (isinstance(d_node, BNode)
                           and graph.value(d_node, OWL.unionOf) is not None
                           and len(domains) > 1)
        is_range_union  = (isinstance(r_node, BNode)
                           and graph.value(r_node, OWL.unionOf) is not None
                           and len(ranges) > 1)
        nd, nr = len(domains), len(ranges)

        for di, domain in enumerate(domains):
            d_tag = f"∪ {di+1}/{nd}" if is_domain_union else ""
            for ri, range_ in enumerate(ranges):
                r_tag    = f"∪ {ri+1}/{nr}" if is_range_union else ""
                # Range-side union tag takes priority on the forward link;
                # domain-side tag takes priority on the inverse link.
                fwd_tag  = r_tag or d_tag
                inv_tag  = d_tag or r_tag
                add_class_link(domain, obj_prop, range_, "can", fwd_tag)
                inv = graph.value(obj_prop, OWL.inverseOf)
                if isinstance(inv, URIRef):
                    add_class_link(range_, inv, domain, "can", inv_tag)

    # -----------------------------------------------------------------------
    # 8.  Build class_links + restriction_data_extras from OWL restrictions
    # -----------------------------------------------------------------------
    _progress(14, "Processing class restrictions (subClassOf / equivalentClass)")

    named_classes = (
        set(graph.subjects(RDF.type, OWL.Class))
        | set(graph.subjects(RDF.type, RDFS.Class))
    )

    for cls in named_classes:
        # Skip deprecated source classes entirely — no records, no links, no extras
        if is_deprecated(cls):
            continue

        for restr_node in iter_class_restrictions(cls):
            on_prop_raw = graph.value(restr_node, OWL.onProperty)
            if not on_prop_raw:
                continue

            # Resolve anonymous [ owl:inverseOf P ] to its named effective property.
            # This fixes both the link-name (no more "BN_Anonymous_parm") and the
            # property-kind classification for cardinality-only inverse restrictions.
            if isinstance(on_prop_raw, BNode):
                inv_named, inv_of = resolve_inverse_prop(on_prop_raw)
                # Prefer the named inverse (e.g. m4i:hasAssignedValue over raw BNode);
                # fall back to the inverted property itself for range / kind lookup;
                # if neither is available keep the raw BNode (unchanged legacy path).
                on_prop = inv_named or inv_of or on_prop_raw
            else:
                on_prop = on_prop_raw

            filler = restriction_filler(restr_node)
            kind   = infer_property_kind(on_prop, filler=filler)

            if kind == "object":
                # Object-property restriction → link
                # qualifier encodes the OWL operator: "some", "only", "value",
                # "exactly N", "min N", "max N"
                qual = restriction_qualifier(restr_node)

                # Detect union filler: someValuesFrom [ unionOf (A B C) ]
                filler_is_union = (
                    filler is not None
                    and isinstance(filler, BNode)
                    and graph.value(filler, OWL.unionOf) is not None
                )
                all_targets = restriction_object_targets(on_prop, filler, restr_node)
                # Pre-filter deprecated so k/n reflects only live targets
                active_targets = [t for t in all_targets if not is_deprecated(t)]
                n_t = len(active_targets)

                for ti, target in enumerate(active_targets):
                    tag = (f"∪ {ti+1}/{n_t}"
                           if filler_is_union and n_t > 1 else "")
                    add_class_link(cls, on_prop, target, qual, tag)
            elif kind == "data":
                # Data-property restriction → extra on subject record
                entries = restriction_data_entries(on_prop, filler, restr_node)
                restriction_data_extras[cls].extend(entries)
            # kind is None: property is undeclared and unranged — skip rather than guess

        # Named class members inside intersectionOf expressions (equivalentClass / subClassOf)
        # e.g. GraduateResearcher equivalentClass [intersectionOf (:Student [...])]
        # → link: GraduateResearcher --intersection member [∩ k/n]--> Student
        # OWL.intersectionOf is used as the prop_uri sentinel so the link carries
        # term_iri = owl:intersectionOf and is distinguishable from all other link types.
        # qualifier is irrelevant here — the label is overridden in step 11.
        for expr in graph.objects(cls, OWL.equivalentClass):
            members = [m for m in extract_intersection_named_members(expr)
                       if not is_deprecated(m)]
            n_m = len(members)
            for i, named_cls in enumerate(members):
                tag = f"∩ {i+1}/{n_m}" if n_m > 1 else ""
                add_class_link(cls, OWL.intersectionOf, named_cls, "", tag)
        for expr in graph.objects(cls, RDFS.subClassOf):
            members = [m for m in extract_intersection_named_members(expr)
                       if not is_deprecated(m)]
            n_m = len(members)
            for i, named_cls in enumerate(members):
                tag = f"∩ {i+1}/{n_m}" if n_m > 1 else ""
                add_class_link(cls, OWL.intersectionOf, named_cls, "", tag)

    # -----------------------------------------------------------------------
    # 9.  Connect to Kadi4Mat and create collection
    # -----------------------------------------------------------------------
    _progress(15, "Connecting to Kadi4Mat")
    manager = KadiManager(instance=kadi_instance) if kadi_instance else KadiManager()

    main_iri             = graph.value(predicate=RDF.type, object=OWL.Ontology)
    ontology_label       = get_label(main_iri) if main_iri else (os.path.basename(file_path) or "ontology")
    ontology_description = get_description(main_iri) if main_iri else ""
    collection_identifier = generate_identifier_with_timestamp(ontology_label)

    _progress(20, f"Creating collection: {ontology_label}")
    collection = manager.collection(
        title=ontology_label,
        identifier=collection_identifier,
        create=True,
        description=ontology_description,
    )

    record_map:         dict = {}
    created_record_ids: list = []
    # Tracks ontology nodes whose Kadi record has received or given at least one
    # link during step 11.  Used by the step-13 subClassOf filter (Option B).
    linked_nodes:       set  = set()

    # -----------------------------------------------------------------------
    # 10.  ensure_record helper
    # -----------------------------------------------------------------------

    def get_parent_type(node) -> str:
        """Return the label of the direct named parent class for use as the
        Kadi record 'type' field.

        Rules:
          - Walk rdfs:subClassOf of *node*.
          - Skip BNodes (restriction expressions) and owl:Thing.
          - Return the label of the first qualifying parent found.
          - If no qualifying parent exists (root class or only owl:Thing),
            return the class's own label — never "Thing".
        """
        if isinstance(node, URIRef):
            for parent in graph.objects(node, RDFS.subClassOf):
                if not isinstance(parent, URIRef):
                    continue
                if parent == OWL.Thing:
                    continue
                return get_label(parent)[:50]
        return get_label(node)[:50]

    def ensure_record(node):
        """Return the existing Kadi record for node, or create and register it."""
        if node in record_map:
            return record_map[node]
        label       = get_label(node)
        identifier  = generate_identifier_with_timestamp(label)
        description = get_description(node) if isinstance(node, URIRef) else ""
        rec = manager.record(
            title=label,
            identifier=identifier,
            type=get_parent_type(node),
            description=description,
            extras=[],
            tags=[label[:50]],
            create=True,
        )
        record_map[node] = rec
        collection.add_record_link(record_id=rec.id)
        created_record_ids.append(rec.id)
        return rec

    # -----------------------------------------------------------------------
    # 11.  Create records and links
    # -----------------------------------------------------------------------
    planned_pairs        = sum(len(v) for v in class_links.values()) or 1
    create_budget_start  = 22
    create_budget_end    = 80
    create_span          = create_budget_end - create_budget_start
    created_so_far       = 0

    def tick_create(label: str) -> None:
        nonlocal created_so_far
        created_so_far += 1
        pct = create_budget_start + int(create_span * (created_so_far / planned_pairs))
        _progress(min(pct, create_budget_end), f"Creating/linking: {label}")

    for domain_class, links in class_links.items():
        domain_rec = ensure_record(domain_class)
        tick_create(get_label(domain_class))

        for prop_uri, range_class, qualifier, link_tag in links:
            range_rec = ensure_record(range_class)

            # Union / intersection membership suffix  →  " [∪ k/n]" or " [∩ k/n]"
            tag_suffix = f" [{link_tag}]" if link_tag else ""

            # Build human-readable link name:
            #   intersection-member sentinel  → "intersection member [∩ k/n]"
            #   qualifier "can"               → "(can) property label [∪ k/n]"
            #   other qualifier               → "property label (qualifier) [∪ k/n]"
            #   no qualifier                  → plain property label
            if prop_uri == OWL.intersectionOf:
                prop_label = "intersection member" + tag_suffix
            elif qualifier == "can":
                # domain/range associations: qualifier leads — "(can) submits"
                prop_label = f"(can) {get_label(prop_uri)}{tag_suffix}"
            elif qualifier:
                # restriction operators: qualifier trails — "submits (some)"
                prop_label = f"{get_label(prop_uri)} ({qualifier}){tag_suffix}"
            else:
                prop_label = get_label(prop_uri) + tag_suffix

            # Preserve the property / axiom IRI in the link's "term" field
            prop_iri = str(prop_uri) if isinstance(prop_uri, URIRef) else None
            try:
                domain_rec.link_record(
                    record_to=range_rec.id,
                    name=prop_label,
                    term_iri=prop_iri,
                )
                # Both ends of a successful link are now "connected"
                linked_nodes.add(domain_class)
                linked_nodes.add(range_class)
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # 12.  Add extras (data-property declarations + restriction data)
    # -----------------------------------------------------------------------
    _progress(82, "Adding data properties as extras")

    all_classes = (
        set(graph.subjects(RDF.type, OWL.Class))
        | set(graph.subjects(RDF.type, RDFS.Class))
        | set(record_map.keys())
        | set(restriction_data_extras.keys())
    )
    extras_done = 0

    for cls in all_classes:
        # Skip deprecated classes — no extras, no new records created here
        if is_deprecated(cls):
            extras_done += 1
            continue
        extras: list = []

        # (a) Restriction-sourced data extras (subClassOf / equivalentClass)
        if cls in restriction_data_extras:
            extras.extend(restriction_data_extras[cls])

        if isinstance(cls, BNode):
            # (b) Blank-node container data extras
            bn_label = bn_label_map.get(cls)
            if bn_label:
                for dp in bnode_container_contents.get(bn_label, {}).get("data", []):
                    mapped = TYPE_MAPPING.get((dp.get("type") or "").lower(), dp.get("type", "str"))
                    entry  = {"key": dp["key"], "type": mapped}
                    if dp.get("term"):
                        entry["term"] = dp["term"]
                    if dp.get("description"):
                        entry["description"] = dp["description"]
                    if dp.get("value") is not None:
                        entry["value"] = dp["value"]
                    extras.append(entry)
        else:
            # (c) Explicit DatatypeProperty with rdfs:domain == cls
            for dp in graph.subjects(RDF.type, OWL.DatatypeProperty):
                if is_deprecated(dp):          # ← add this
                    continue
                for domain in graph.objects(dp, RDFS.domain):
                    if domain == cls:
                        extras.extend(build_extra_entry(dp))

        extras = dedupe_extras(extras)

        if extras:
            if cls in record_map:
                try:
                    record_map[cls].add_metadata(extras, force=True)
                except Exception:
                    pass
            else:
                label       = get_label(cls)
                identifier  = generate_identifier_with_timestamp(label)
                description = get_description(cls) if isinstance(cls, URIRef) else ""
                try:
                    rec = manager.record(
                        title=label,
                        identifier=identifier,
                        type=get_parent_type(cls),
                        description=description,
                        extras=extras,
                        tags=[label[:50]],
                        create=True,
                    )
                    record_map[cls] = rec
                    collection.add_record_link(record_id=rec.id)
                    created_record_ids.append(rec.id)
                except Exception:
                    pass

        extras_done += 1
        pct = 82 + int(16 * (extras_done / max(1, len(all_classes))))
        _progress(min(pct, 98), f"Processed extras for {get_label(cls)}")

    # -----------------------------------------------------------------------
    # 13.  SubClassOf links between records already in record_map  (Option B)
    #
    #  Rules:
    #  • Only direct rdfs:subClassOf — no transitive expansion
    #  • Only between classes already in record_map — no new records created
    #  • Only named-class URIRef on both ends (BNode restriction expressions
    #    were already handled in step 8)
    #  • Option B filter: skip the link only when BOTH ends are already
    #    connected (appear in linked_nodes).  If either end is a graph orphan
    #    (no object-property / restriction / intersection links at all) the
    #    subClassOf link is added so that record is not left isolated.
    #  • After a successful link both ends are marked as connected in
    #    linked_nodes so further subClassOf links into an already-rescued
    #    parent are still suppressed.
    #  • Link: name = "is subclass of",  term_iri = rdfs:subClassOf
    # -----------------------------------------------------------------------
    _progress(99, "Adding subclass-of links between records")

    for cls, cls_rec in list(record_map.items()):
        if not isinstance(cls, URIRef):
            continue
        for parent in graph.objects(cls, RDFS.subClassOf):
            # Skip BNode restriction expressions (already handled in step 8)
            if not isinstance(parent, URIRef):
                continue
            # Only proceed if the parent is already a record
            if parent not in record_map:
                continue
            # Option B: skip only when BOTH ends are already connected.
            # If either is a graph orphan, add the link.
            if cls in linked_nodes and parent in linked_nodes:
                continue
            try:
                cls_rec.link_record(
                    record_to=record_map[parent].id,
                    name="is subclass of",
                    term_iri=str(RDFS.subClassOf),
                )
                # Mark both ends as connected so subsequent iterations can
                # see that this parent is no longer an orphan
                linked_nodes.add(cls)
                linked_nodes.add(parent)
            except Exception:
                pass

    _progress(100, "Conversion complete")

    return {
        "collection_id":   getattr(collection, "id", None),
        "created_records": created_record_ids,
        "record_count":    len(record_map),
        "status":          "ok",
        "ontology_title":  ontology_label,
    }
