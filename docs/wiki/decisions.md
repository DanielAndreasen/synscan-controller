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
- **Nudge/stop use the `:P` motor passthrough + `:M` abort in BOTH dialects**
  (verified against SSAP-F-160414V1-EN v3.3 and INDI synscandriver.cpp):
  nudge = `:P chr(3) chr(axis) chr(6|7) chr(hi) chr(lo) 0 0#` (variable
  rate, quarter-arcsec/s, 16-bit BE; official example 150″/s → `02 58`;
  fixed handset rates via `:P chr(2) … chr(rate 1..9)…#`), axis 0x10 =
  RA/Azm, 0x11 = Dec/Alt, equatorial mapping N=Dec+, S=Dec−, W=RA+, E=RA−.
  `stop` = `:M#` (Cancel GOTO / INDI Abort) **plus** rate-0 `:P` on each
  axis (rate 0 = stop; INDI legacy MOTION_STOP) to halt manual slews.
  v3 acks are bare `#`; the v4 ASCII dialect accepts the same command
  bytes (INDI's WiFi-facing synscandriver.cpp drives v4 mounts exactly
  this way) and acks `=#` — only the reply framing differs. CLI
  semantics: `nudge DIR` slews until `stop`/goto/another nudge;
  `nudge DIR <seconds>` holds the slew for that long, then auto-stops.
