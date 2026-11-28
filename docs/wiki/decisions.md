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
- **Tracking mode/rate and parking (issue #7)** — set tracking mode is
  `:T chr(mode)#` in BOTH dialects (SSAP-F-160414V1-EN "Tracking
  Commands" verbatim, modes 0=off/1=Alt-Az/2=Equatorial/3=PEC; INDI
  synscandriver.cpp `SetTrackMode`/`SetTrackEnabled` send the same raw
  byte to WiFi-attached v4 mounts — in v4 it is distinguished from the
  `:T±hh#` timezone setter by its non-sign second byte; v3 acks `#`,
  v4 `=#`). `track on` re-asserts the queried `:t#` mode (equatorial
  mode 2 if the mount reports off). Tracking *rate*: the v3 protocol has
  no tracking-rate command at all (only `:t#`/`:T…#`), so `track rate`
  on v3 is a clear error (nothing sent) and `status` shows `n/a`; v4
  queries with `:GT#` (`=00003C#`, 6-hex quarter-arcsec/s) and sets with
  `:GTxxxxxx#` — the set letter is an **assumption**: no official doc
  pins a v4 set-rate command and INDI implements only the query; we
  extend the `GT` verb with a payload, following the v3 get/set
  letter-sharing pattern (`:t#` query / `:T…#` set). Named rates encode
  as quarter-arcsec/s (`rate*4`, per SSAP-F-160414V1-EN): sidereal
  15.041″/s → 60 (`00003C`), lunar 14.685″/s → 59 (`00003B`), solar
  15″/s → 60 (`00003C`) — sidereal and solar quantize identically at
  quarter-arcsec resolution. Parking: neither dialect has a park
  command (SSAP-F-160414V1-EN has none — `:p#` is the pier-side query),
  so `park` follows INDI synscandriverlegacy.cpp `Park()`:
  `:T chr(0)#` then `:b00000000,40000000#` (Az 0°, Alt 90° home; the
  same `b%08X,%08X` Az/Alt goto that synscandriver.cpp `GotoAzAlt` uses
  on v4 WiFi mounts) and waits for arrival; `unpark` re-enables
  tracking (`:T chr(mode)#`, INDI `UnPark`). Parked state is
  client-tracked (`bool | None`, no parked-state query exists in either
  dialect); `status` reports it clearly as `yes`/`no`/`unknown`.
