# Domain Docs

How engineering skills should consume this repo's domain documentation.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root, or
- **`GLOSSARY-MAP.md`** at the repo root if it exists: it points to one `GLOSSARY.md` per context. Read each one relevant to the topic.
- **`docs/adr/`**: read ADRs that touch the area being changed. In multi-context repos, also check `src/<context>/docs/adr/` for context-scoped decisions.

If these files do not exist, proceed silently. Do not flag their absence or suggest creating them upfront; create them when terms or decisions are actually resolved.

## File structure

This is a single-context repo:

```text
/
├── GLOSSARY.md
├── docs/adr/
└── src/
```

## Use the glossary's vocabulary

Use domain terms as defined in `GLOSSARY.md`. If a needed concept is missing, reconsider whether it is genuinely part of the project vocabulary or note the gap for domain modeling.

## Flag ADR conflicts

If a proposed change contradicts an existing ADR, surface the conflict explicitly rather than silently overriding it.
