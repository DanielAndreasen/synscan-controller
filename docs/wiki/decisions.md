# Decisions

Short log of non-obvious decisions; full rationale lives in the ADRs under
`docs/adr/`.

- **SynScan protocol dialects (v3 hex vs v4 ASCII) are both supported and
  auto-detected at `connect()` via the `:V#` reply shape**
  (`=`-prefixed ⇒ v4, bare hex ⇒ v3); override with
  `protocol = "auto"|"v3"|"v4"` in `config.toml`.
  `:V#` is the version query in both dialects (v3's `:e#` is precise
  RA/Dec and is never reused). Longitude sign conventions are pinned per
  dialect (v4 `:W±ddd*mm#` east-positive; v3 binary `:W` last byte
  0=E/1=W — INDI issue #1160). Site/time is pushed on every connect in
  the detected dialect. See [ADR-0001](../adr/0001-protocol-dialect-autodetect.md).
