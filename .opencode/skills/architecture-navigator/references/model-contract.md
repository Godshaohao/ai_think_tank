# Architecture Navigator v2 model contract

The editable input is one UTF-8 JSON object. Its `elements` map is keyed by stable ID. `relationships` is an array of directed edges; relation IDs are unique. All IDs are case-sensitive and must match `[A-Za-z0-9_.:-]+`.

## Structural types

| `typ` | Required parent | Main projections |
|---|---|---|
| `Software System` | none | C1, C2 focus |
| `Container` | `Software System` | C2, C3 focus |
| `Data Store` | system (case-dependent) | C2, data |
| `Component` | `Container` | C3, C4 focus |
| `Code element` | `Component` | C4 |
| `Person`, `External System` | none | C1, C2 backdrop |
| `Data contract`, `Domain object` | none | Data and Domain |
| `activity`, `Flow step`, `question`, `success`, `stop` | none | Flow |

## Relationship scopes

- `C1`: Context external edges.
- `C2` and `cluster_ai_lib`: system-level external edges and nested container edges.
- `C3` and `cluster_runner`: container-level external edges and nested component edges.
- `cluster_code_<module>`: internal code calls for a component.
- `C4_<module>`: code-component to other-component external calls.
- `flow_raw`, `flow_formal`, `flow_plugin`: process edges with labelled branches.
- `data_lineage`: data producer/consumer links.
- `domain`: business object associations.

These scope names are the ai_lib preset. A generic architecture renderer should derive dynamic names from `primary_system_id`, `primary_container_id` rather than keeping `cluster_ai_lib`/`cluster_runner`. The supplied v2 engine validates and renders the ai_lib preset, not arbitrary Structurizr workspaces.

## Rendering and reproducibility

- Sorting: element IDs and edge IDs sorted in the renderer to minimize incidental changes.
- Graph layout: `dot`, fixed rank direction per view.
- HTML payload: SVG diagrams, full source model, metadata, code-view data, contracts, directory_tree.
- No CDN, no browser-side Graphviz, no server, no incremental visual editing.
- Same model and exact versions of generator + Graphviz should produce identical output bytes; changes across rendering engine versions may legitimately alter SVG geometry. Track generator and Graphviz versions in a release log.
- XML/SVG labels, tooltips, JS strings are escaped to avoid markup/script injection.

## Evidence semantics

`status=PROPOSED`: design, not runtime fact; `VERIFIED` requires `evidence_ref`; `CONFIRMED_BUSINESS_RULE` affirms business rule without asserting implemented code; `UNKNOWN` is unresolved.
