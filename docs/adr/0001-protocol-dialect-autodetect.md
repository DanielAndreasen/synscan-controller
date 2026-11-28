# ADR-0001: Two SynScan protocol dialects, auto-detected at connect

- **Status:** accepted (implemented on `ticket/03-link-layer`, issue #3)
- **Date:** 2025 (see git log)

## Context

Sky-Watcher SynScan mounts speak one of **two** serial command dialects,
depending on firmware generation. The SynScan WiFi adapter bridges its
TCP :4030 (primary, AP mode) / TCP :11882 (station mode) / UDP :11880
(fallback) ports to the mount's handset
port, so over the network the mount speaks whichever dialect its firmware
implements — the client cannot know in advance.

1. **v3 "hex" dialect** — *SynScan Serial Communication Protocol Version
   3.3*, Sky-Watcher Application Notes **SSAP-F-160414V1-EN** (applies to
   SynScan V3 firmware ≥ 3.38 and V4 firmware ≥ 4.38.06). Replies are
   **bare** payloads terminated by `#`: `:V#` → `042507#` (6 hex digits,
   no `=`), `:E#` → `34AB,12CE#` (16-bit hex fractions of a revolution,
   RA first, Dec > 180° wraps negative), `:e#` → 32-bit precise RA/Dec,
   `:t#`/`:J#` → a single raw char, `:L#` → ASCII `0`/`1`. Location and
   time are set with **binary** 8-byte commands `:W`/`:H`. There is **no
   tracking-rate query** in this dialect.
2. **v4 "ASCII" dialect** — the *SynScan App Protocol* (formerly
   "SynScanMobile Command Set", the dialect the SynScan app / WiFi-era
   firmware speaks). Replies are **`=`-prefixed**: `:V#` → `=xxxxxx#`,
   `:GR#` → `=HH:MM:SS#`, `:GD#` → `=sDD*MM'SS#`, `:GT#` → `=xxxxxx#`
   (hex tracking rate), `:t#`/`:j#`/`:L#` → `=n#`. Location/time are
   ASCII setters `:W±ddd*mm#`, `:S±dd*mm#`, `:T±hh(*mm)#`, `:hMM/DD/YY#`,
   `:sHH*MM*SS#`.

Both dialects: commands are `:body#`; error replies are `!code#` (hex
code); replies are `#`-terminated.

> Source note (surprising, recorded here because it is hard to reverse):
> the two instruction URLs in issue #3 (inter-static.skywatcher.com
> `synscanserialcommunicationprotocol_version33.pdf` and
> teleskop-spezialisten.de `...SynScan Serial Communication Protocol.pdf`)
> serve the **byte-identical PDF** (md5 `2c9a64da887cab5959ede5d9720cfba8`),
> both titled "SynScan Serial Communication Protocol Version 3.3",
> footer SSAP-F-160414V1-EN. The ASCII dialect is documented separately
> as the *SynScan App Protocol*. Confirmed against INDI's
> `synscandriver.cpp` / `synscandriverlegacy.cpp` (the legacy driver
> speaks the v3 hex dialect with binary `:W`/`:H`).

Two dialect-specific traps that motivated this ADR:

- **`:e#` collision**: in v3, `:e#` is *precise RA/Dec*. The version
  query is `:V#` in **both** dialects — no command letter is ever reused
  with a different meaning across the dialects we implement; raw
  passthrough (`raw` command) sends bytes verbatim, so cross-dialect
  letter reuse in *our* API is impossible by construction.
- **Longitude sign** (INDI issue #1160 documents real-world breakage):
  - v4 ASCII `:W±ddd*mm#` — **east positive**: Copenhagen 12.5683°E →
    `:W+012*34#`; 70.67°W → `:W-070*40#`.
  - v3 binary `:W` + 8 bytes — **latitude first**, then longitude, and
    the E/W flag is the **last byte, 0 = EAST, 1 = WEST** (INDI's bug was
    writing the flag at index 9, i.e. one byte too late). Official
    vector: 118°20'17″W, 33°50'41″N →
    `W chr(33) chr(50) chr(41) chr(0) chr(118) chr(20) chr(17) chr(1)`.
    Copenhagen 55.6761°N, 12.5683°E →
    `bytes([0x57, 55, 40, 34, 0, 12, 34, 6, 0])` (E flag = 0).
  - v3 binary `:H` + 8 bytes — hour, min, sec, month, day, year−2000,
    GMT offset (negative as 256−zone), DST flag. Official vector:
    15:26:00 on 2005-04-06 at UTC−5 with DST →
    `H chr(15) chr(26) chr(0) chr(4) chr(6) chr(5) chr(251) chr(1)`.
    We push the *actual* UTC offset (DST folded in, as INDI does) with
    DST = 0.

## Decision

Support **both dialects**, auto-detected at `connect()`:

1. Send `:V#` and inspect the reply shape:
   `=`-prefixed ⇒ **v4**, bare hex ⇒ **v3** (`codec.sniff_dialect`).
   An `!code#` reply to `:V#` fails the connect with `MountError`.
2. Config override: `protocol = "auto" | "v3" | "v4"` in
   `~/.config/synscan-controller/config.toml` (`"auto"` = detect;
   forced values skip the `:V#` round-trip).
3. The codec and command builders are dialect-aware via
   `ProtocolDialect` objects (`V3Dialect` / `V4Dialect`, `codec.DIALECTS`):
   each knows its read queries (`read_ra_dec`, `read_tracking_mode`, …)
   and its site/time push (`push_site_and_time`). v3's
   `read_tracking_rate` returns `None` (no such query exists) and the
   CLI prints `n/a (v3 protocol has no tracking-rate query)`.
4. On **every** connect (auto or forced), after detection, the client
   pushes site longitude/latitude/timezone + local date/time in the
   detected dialect (v4: `:W/:S/:T/:h/:s` ASCII; v3: binary `:W`/`:H`).
5. `MockMount` emulates both (`firmware="v3" | "v4"`); all byte-asserting
   tests pin the exact wire bytes, including the official-doc vectors
   above and the Copenhagen example.
6. Robustness: `Reply.error_code` raises `ProtocolError` (not a bare
   `ValueError`) on a non-hex error payload such as `!ZZ#`.

## Consequences

- Positive: works against both firmware generations out of the box;
  tests pin both wire formats with known-good vectors (official doc
  examples + Copenhagen), so a regression in either dialect fails CI.
- Negative: two command sets to maintain; the dialect must be known
  before parsing any reply (the client stores it on connect — replies
  before detection are impossible because detection *is* the first
  transaction).
- The v3 dialect simply has no tracking-rate getter; `status` shows
  `n/a` instead of a number. Callers must handle
  `MountStatus.tracking_rate_qas is None`.
- Framing stays `:body#` for everything, including the v3 binary
  commands whose payload may contain `:`/`#` bytes (the codec accepts
  `bytes` bodies verbatim and only validates `str` bodies).

## References

- SSAP-F-160414V1-EN, "SynScan Serial Communication Protocol Version
  3.3" (both instruction URLs serve this identical PDF).
- "SynScan App Protocol" (formerly SynScanMobile Command Set) — the
  `=`-prefixed ASCII dialect.
- INDI `synscandriver.cpp` / `synscandriverlegacy.cpp`
  (github.com/indilib/indi), esp. the 9-byte `:W`/`:H` writers.
- INDI issue #1160 — longitude E/W flag byte written at the wrong index.
