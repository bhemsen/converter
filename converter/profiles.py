"""Declarative target-format profiles: value types, the registry, and lookup.

A leaf module by design (`docs/architecture.md`): it holds no ``from converter``
or ``import converter`` statement at all, so a target format can only ever be
data, never new logic. That is also why ``flags()`` and ``Attempt`` live here
instead of being imported from ``jobs.py`` -- importing them would break the
leaf property in the other direction.

``PROFILES`` is the target-name -> profile registry a target-driven CLI needs,
``resolve_target`` is how it looks a target up, and ``SOURCE_SUFFIXES`` is the
curated set of suffixes discovery walks (`docs/design/source-selection.md`) --
curated by hand for the same reason a profile's copy mask is: ffmpeg can be
asked what a file contains, never what it will accept as an input.

See ``docs/design/degradation-ladder.md`` for how the engine in ``jobs.py``
turns one profile into an ordered ladder of attempts, and
``docs/design/stream-decision.md`` for how it decides one stream's fate
against the profile's per-type rule.
"""

from dataclasses import dataclass, field


def flags(spec: str) -> tuple[str, ...]:
    """Split a command-line-shaped string into argv items.

    Recipes then read exactly like what you would type after ``ffmpeg -i in.mkv``,
    and flag/value pairs stay on one line regardless of how the formatter feels
    about trailing commas.  Only ever used for flags and their values -- paths go
    through :func:`converter.ffmpegtool.build_argv`, never through here.
    """
    return tuple(spec.split())


@dataclass(frozen=True)
class Attempt:
    """One ffmpeg option list, with a note of anything it sacrifices."""

    label: str
    options: tuple[str, ...]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Sidecar:
    """A stream a rule writes to a file of its own instead of into the output.

    Declared on a :class:`StreamRule` for a stream the primary output cannot
    carry in-band (no copy-mask hit, no fallback) but a separate file can --
    a text subtitle for a browser, which no player shows from inside an MP4 but
    loads from a WebVTT file through ``<track>``
    (``docs/specs/archive/spec-subtitle-sidecars.md``). Written by a separate ffmpeg
    step after the ladder, so a stream the sidecar encoder rejects can never push
    the video down to a re-encode.
    """

    #: Codec names the sidecar can be written from. A stream outside it still
    #: takes the rule's ordinary drop, so a codec the sidecar muxer cannot hold
    #: (a bitmap subtitle) is named rather than lost silently.
    codecs: frozenset[str]
    #: Per-output options of one sidecar (the codec choice). ``{n}``-free: each
    #: sidecar is its own output, so there is no position among output streams
    #: of a type to substitute -- the registry's ``{n}`` test covers only
    #: ``accept_options`` and ``fallback_options``.
    options: tuple[str, ...]
    #: The ``-f`` value. Required because a sidecar is written under a
    #: ``.partial`` name, which defeats ffmpeg's suffix-based muxer choice.
    muxer: str
    #: The file suffix (``".vtt"``). Must be no source suffix and no target's
    #: suffix: that is what keeps a sidecar name from ever equalling a source or
    #: an output path, so the batch guards need not know sidecar names up front.
    suffix: str
    #: Codecs whose styling the sidecar muxer does not carry (ASS/SSA overrides
    #: and positioning). Whether a stream actually uses styling cannot be read
    #: from the probe, so the codec alone decides whether the note is owed.
    styling_codecs: frozenset[str]
    #: Why that styling is lost -- the reason text of the note. Profile data, so
    #: the engine holds no target-specific wording.
    styling_reason: str


@dataclass(frozen=True)
class StreamRule:
    """How one stream type is handled: accept, re-encode, write to a sidecar, or drop.

    ``accept_options`` and ``fallback_options`` may carry the literal ``{n}``
    placeholder, which the engine replaces with the stream's position among
    output streams of its type. A rule whose ``stream_limit`` is 1 can only
    ever produce one output stream of its type, so it writes the bare
    specifier instead and leaves the placeholder out.
    """

    copy_mask: frozenset[str]
    accept_options: tuple[str, ...]
    fallback_options: tuple[str, ...] | None = None
    fallback_name: str | None = None
    stream_limit: int | None = None
    #: Why a stream is dropped when the copy mask misses and no fallback is
    #: declared -- irrelevant, and left ``None``, for a rule that always has one.
    drop_reason: str | None = None
    #: The pixel format this rule's fallback must force onto a source stream
    #: whose probed ``pix_fmt`` is not a member of ``ALPHA_FREE_PIX_FMTS`` --
    #: the value this profile knows its fallback encoder needs to keep an
    #: alpha channel it would otherwise refuse or silently discard. Applies
    #: only when the fallback branch is taken; a stream the copy mask already
    #: accepts is carried verbatim and never reaches an encoder at all.
    #: ``None`` for every rule whose fallback either cannot hold alpha
    #: regardless of pixel format, or needs no coercion to keep the one it
    #: already has. Only ``webm``'s video rule declares it, as ``"yuva420p"``
    #: (``docs/specs/archive/spec-webm-alpha.md``).
    alpha_pix_fmt: str | None = None
    #: When set, a stream is copyable only if its codec is in ``copy_mask`` *and*
    #: its probed ``pix_fmt`` is a member of this set; an unknown pix_fmt is not.
    #: Separates a playable 8-bit 4:2:0 H.264 from High 10 / 4:2:2, which the
    #: codec name alone cannot. ``None`` (the default) leaves the mask decisive.
    copy_pix_fmts: frozenset[str] | None = None
    #: The reason text of the note a *pixel-format-caused* re-encode carries
    #: (the codec was accepted, the pixel format was not). Profile data, so the
    #: engine holds no target-specific wording. Required alongside
    #: ``copy_pix_fmts`` for the note to name it; without it the ordinary
    #: re-encode note is used.
    pix_fmt_reason: str | None = None
    #: Where a stream goes that this rule can neither copy nor re-encode but a
    #: file of its own can hold: it is not mapped into the output and earns no
    #: drop note, because nothing is lost. Reached only on that edge, so a codec
    #: the sidecar does not accept still takes ``drop_reason``. Only a
    #: probe-first profile may declare one -- a cheap attempt that succeeds has
    #: no stream list to plan it from, and probing for it would break the probe
    #: principle (``docs/specs/archive/spec-subtitle-sidecars.md``).
    sidecar: Sidecar | None = None


@dataclass(frozen=True)
class Profile:
    """One target format, declared entirely as data.

    ``explicit_streams`` says whether ``cheap_attempt`` already selects streams
    by index (WAV's ``-map 0:a:0``) rather than blindly by type (MP4's
    ``-map 0:v?``) -- the one fact the engine cannot derive without parsing
    ffmpeg's own option syntax, per ``docs/design/degradation-ladder.md``.

    ``partial_mapping`` says whether ``cheap_attempt``'s mapping can, *by
    construction*, leave source streams unmapped. It is declared for the same
    reason ``explicit_streams`` is: deriving it would mean parsing the option
    list. A profile that declares it true is verified by an ffprobe round-trip
    even when its cheap attempt exits 0, so a stream that attempt silently left
    behind is named rather than reported as a plain success
    (``docs/design/degradation-ladder.md``). ``probe_first`` below is verified
    the same way, for its selective rung instead of a cheap attempt.

    ``probe_first`` says the profile declares **no** blind cheap attempt
    (``cheap_attempt`` is ``None``): the source is probed before anything runs
    and the engine's selective rung is the first attempt, so a remux cannot let
    an unplayable stream through. It counts as partial for verification too --
    the selective rung's structural (D1/D2) drops are predicted by
    ``jobs.verify_success`` and confirmed against the written file, one probe
    of the source plus a second of the output only when a drop is predicted. A
    probe-first profile is never ``explicit_streams``: that flag makes the
    selective rung vanish for a plan that gives nothing up, which is right only
    behind a cheap attempt that already mapped explicitly.

    ``alpha_unsupported`` says whether this profile's forced encoder cannot
    hold an alpha channel. Declared, not derived, for the same reason the two
    booleans above are -- but sound only under a narrower boundary than
    theirs: **only** a profile whose ``cheap_attempt`` forces a single
    declared encoder unconditionally, for every input, may declare this. A
    copy-based cheap attempt (``webp``) asserts nothing about any encoder's
    behaviour, so it must never declare it
    (``docs/specs/archive/spec-within-stream-loss-notes.md``, issue #105). A source
    stream whose probed ``pix_fmt`` (``converter.ffmpegtool.Stream``) is not a
    member of ``ALPHA_FREE_PIX_FMTS`` then earns the within-stream
    transparency note wherever it survives this profile's rules *and* is not
    itself a stream copy -- the cheap attempt (``converter.jobs.transparency_notes``)
    and the selective rung (``converter.jobs._selective_transparency_notes``)
    alike, the latter excluding a copy-mask hit the same way the boundary
    above already excludes a wholly copy-based profile: a literal copy cannot
    drop what a decode-encode round-trip might. ``False`` by default; only
    ``jpg``, ``gif`` and ``avif`` declare it true.

    ``name`` is the registry key and the ``--to`` token (``"mp4"``); ``label``
    stays the display form ``--list-formats`` and progress bars print
    (``"MP4"``). ``description`` is the one-line explanation
    ``--list-formats`` and the interactive prompt print next to ``name``.

    ``muxer`` is the ffmpeg muxer this profile's ``target_suffix`` selects by
    itself, measured against ffmpeg 9.0 (``docs/specs/archive/spec-abort-safe-writes.md``'s
    muxer table). Writing straight to the final path lets ffmpeg pick the muxer
    from that suffix; writing to a ``.partial`` name defeats that inference, so
    ``build_argv``'s ``output_format`` keyword passes this value through ``-f``
    to force the same choice ffmpeg would have made on its own. Declared, not
    derived, for the same reason ``explicit_streams`` and ``partial_mapping``
    are: it is a fact about ffmpeg's own suffix-sniffing this module cannot
    recover without invoking ffmpeg. Required on every profile, not defaulted,
    so a new target format cannot ship without it -- the same discipline
    ``docs/vision.md``'s "adding a target format changes only its profile
    entry" already holds every other field to.
    """

    label: str
    name: str
    description: str
    target_suffix: str
    container_options: tuple[str, ...]
    cheap_attempt: Attempt | None
    explicit_streams: bool
    partial_mapping: bool
    #: Keyword-only so it can sit here, beside ``partial_mapping``, while every
    #: required field after it stays positional-compatible.
    probe_first: bool = field(default=False, kw_only=True)
    rules: dict[str, StreamRule]
    muxer: str
    alpha_unsupported: bool = False
    last_resort: Attempt | None = None


#: Move the MP4 index to the front so the file plays before it is fully read.
FASTSTART = flags("-movflags +faststart")

#: Codecs a standard MP4 container accepts, so they can be stream-copied.
MP4_VIDEO_CODECS = frozenset({"h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2video", "mjpeg"})
MP4_AUDIO_CODECS = frozenset({"aac", "mp3", "ac3", "eac3", "alac", "opus", "flac"})
#: Subtitle codecs that convert cleanly into MP4's own ``mov_text``.
TEXT_SUBTITLE_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"})

#: Codecs that discard source information when they encode -- curated by hand
#: for `docs/specs/archive/spec-lossy-source-notes.md`'s advisory ("this lossless target
#: cannot restore what a lossy source had already given up"), the same kind of
#: hand-maintained artifact as the copy masks above and for the same reason:
#: ffmpeg can be asked what a build contains, never how *this* project judges a
#: format's behaviour.
#:
#: Deliberately non-exhaustive: this project does not claim it lists every lossy
#: codec ffmpeg can decode, only the ones checked individually and found
#: unambiguous. A missing codec is a known, disclosable gap (the ADPCM family
#: below is the worked example), not license to guess -- the same discipline the
#: copy masks above already apply to what a muxer accepts.
#:
#: ffmpeg does ship a lossy/lossless classification (``-codecs``, columns ``L``
#: and ``S``), and for the five codecs this issue names it is not wrong -- measured
#: against ffmpeg 9.0: ``alac``, ``flac``, ``wmalossless``, ``truehd`` and every
#: *linear* ``pcm_*`` decoder (``pcm_s16le``, ``pcm_s24le`` and the rest of that
#: family) report ``S`` only, no ``L``. Three ``pcm_*`` decoders are the opposite:
#: ``pcm_alaw``/``pcm_mulaw`` (G.711 companding) and ``pcm_vidc`` report ``L``
#: only, no ``S`` -- genuinely and unambiguously lossy, unlike every case below --
#: so all three are members of this set, not exceptions to it. A companded source
#: is reachable the same way a lossy audio source of any other codec is (a G.711
#: ``.wav`` is an ordinary `SOURCE_SUFFIXES` member), so leaving them out would
#: have been a silent gap, not a saved judgement call. The flag still cannot be
#: read wholesale as a general rule, for three measured reasons:
#:
#: - Some codecs report **both** flags at once. ``webp`` does (``DEVILS``): it is
#:   genuinely used both ways -- a lossy photograph and a lossless screenshot are
#:   both ordinary WebP files -- so the codec name alone cannot say which *this*
#:   stream is. The same measured ambiguity holds for ``h264``, ``hevc`` and
#:   ``av1`` (``DEV.LS``, all three) and for ``dts`` (``DEAILS``): each format has
#:   a real, if less common, mathematically lossless mode (x264/x265 "-qp 0",
#:   AV1's lossless coding tools, DTS-HD Master Audio), so none of the four is in
#:   this set either -- excluded for the identical reason as ``webp``. Unlike
#:   ``h264``/``hevc``/``av1``, which this phase's only consumer (`flac`, an
#:   audio-only rule) can never even map, ``dts`` is audio and genuinely reaches
#:   that rule -- a lossy DTS core into `flac` lands on the selective rung with
#:   no advisory. That is a real accepted gap, not a free exclusion: unlike the
#:   companded PCM trio above, ``dts``'s ambiguity is genuine (a DTS-HD Master
#:   Audio track really is losslessly encoded under the same codec name), so a
#:   false "already lossy" claim against one is the worse failure mode of the
#:   two, and exclusion is kept.
#: - Reading the flag at all costs a subprocess call this project does not
#:   otherwise spend on the happy path; a curated Python literal costs nothing.
#: - ``gif`` reports lossless (``S`` only, no ``L`` -- ffmpeg calls the format
#:   itself lossless) and is a member of this set anyway: phase 5
#:   (`docs/specs/archive/spec-image-formats.md`) measured a photograph through
#:   GIF's palette encoder keeping 182 of 36 485 colours. The flag describes the
#:   container's ceiling, not what its one encoder actually does, and this set
#:   exists precisely to say so instead of repeating ffmpeg's classification.
#:
#: "Ambiguous, so excluded" is anchored to what this ffmpeg build's flags
#: actually report, not to an independent survey of every format's spec --
#: ``vp9`` has a documented lossless mode too, but this build reports it
#: ``L`` only (``DEV.L.``, no ``S``), so it is included on the same basis
#: every other unambiguous member is, consistent with how this set already
#: treats ``gif`` (curated against the tool's own measured output, not
#: against every fact a format's specification could support).
#:
#: A codec's membership never depends on whether this registry's own copy
#: masks or fallback encoders name it -- `LOSSY_CODECS` matches a *source*
#: codec, which can be anything `SOURCE_SUFFIXES` admits, regardless of what
#: any target profile does with it (the same correction that added the
#: companded PCM trio above applies here too). Beyond the codecs already
#: named above, this set covers the common single-codec lossy formats a
#: media library plausibly carries as a source, each checked individually
#: against ffmpeg 9.0 and confirmed ``L`` only: the WMA family (``wmav1``,
#: ``wmav2``, ``wmapro`` -- reachable via the `.wma` source suffix, and the
#: sharpest case this set would otherwise get backwards: guarding against
#: misreading ``wmalossless`` while staying silent on the far commoner lossy
#: WMA), ``mp2`` (`.mpg`/`.ts`/`.vob` sources), ``amr_nb``/``amr_wb``
#: (`.3gp`), and ``nellymoser``/``speex``/``gsm``/``ilbc`` (legacy voice and
#: streaming codecs `.flv`/`.caf`/`.wav` sources can carry).
#:
#: Deliberately **not** enumerated: the ADPCM family. All 62 ``adpcm_*``
#: decoders this ffmpeg build ships report ``L`` only, no ``S`` -- uniformly
#: lossy, unlike PCM's mixed family above -- but the family is an order of
#: magnitude larger than every other curated set in this module and almost
#: entirely made of obscure, game- or broadcast-specific variants
#: (``adpcm_ea_maxis_xa``, ``adpcm_psx``, ``adpcm_thp``) a real media library
#: is unlikely to carry under those names. Naming the two a `.wav`/`.avi`
#: source can plausibly carry -- ``adpcm_ima_wav``, ``adpcm_ms`` -- would
#: silently promise coverage of the other sixty; this comment names the gap
#: instead of curating around it, the same choice this project makes rather
#: than a false claim of completeness (`docs/vision.md`: losses are named,
#: not hidden).
LOSSY_CODECS = frozenset(
    {
        # video
        "mjpeg",
        "mpeg2video",
        "mpeg4",
        "prores",
        "theora",
        "vp8",
        "vp9",
        "gif",
        # audio
        "aac",
        "ac3",
        "eac3",
        "mp3",
        "opus",
        "vorbis",
        "pcm_alaw",
        "pcm_mulaw",
        "pcm_vidc",
        "wmav1",
        "wmav2",
        "wmapro",
        "mp2",
        "amr_nb",
        "amr_wb",
        "nellymoser",
        "speex",
        "gsm",
        "ilbc",
    }
)

#: Pixel formats `ffprobe -show_pixel_formats -of json` reports with
#: ``flags.alpha == 0`` **and** ``flags.hwaccel == 0`` -- 184 formats,
#: measured against ffmpeg 9.0 (docs/specs/archive/spec-within-stream-loss-notes.md).
#: A source stream whose probed ``pix_fmt`` (``converter.ffmpegtool.Stream``)
#: is a member of this set cannot carry an alpha channel, so the
#: transparency note `jpg`/`gif`/`avif` declare is suppressed for it; every
#: other reported format -- including ``pal8``, which carries no alpha
#: marker but *can* carry alpha, and any ``.gif`` source, whose decoder
#: reports ``bgra`` unconditionally whether the file was opaque or not --
#: still fires the note. Over-reporting is the direction the constitution
#: requires when the probe cannot decide.
#:
#: The second filter is not cosmetic: ``flags.alpha == 0`` alone yields 200
#: formats, 16 of which are hwaccel placeholders (``vaapi``, ``cuda``,
#: ``d3d11va_vld``, ...) that can never be a real file's reported
#: ``pix_fmt``. Excluding them is what brings the count to 184.
#:
#: Generated from ffprobe's own flag, not hand-curated like `LOSSY_CODECS`
#: above -- and its failure mode is the *opposite* of that set's. An
#: omission from `LOSSY_CODECS` is a known, disclosable gap that yields
#: silence; an omission here yields a **false transparency note on an
#: ordinary, alpha-free file**, which is the exact defect this set exists to
#: fix. That inversion is why it is regenerated from the flag rather than
#: judged format by format, and pinned as a literal so the test suite -- which
#: must pass on a machine with no ffmpeg installed -- never has to invoke
#: ffprobe to check it.
#:
#: Regenerate with (PowerShell; both filters must be present, or the count
#: drifts from 184):
#:
#:   $pf = & ffprobe -v quiet -show_pixel_formats -of json | ConvertFrom-Json
#:   $pf.pixel_formats |
#:     Where-Object { $_.flags.alpha -eq 0 -and $_.flags.hwaccel -eq 0 } |
#:     Select-Object -ExpandProperty name | Sort-Object
#:
#: then paste the sorted names back in below and re-run
#: ``tests/test_profiles.py::TestAlphaFreePixFmts::test_pinned_count_is_184``.
#: A different count on a newer ffmpeg build is itself a finding worth
#: recording, not something to silently absorb.
ALPHA_FREE_PIX_FMTS = frozenset(
    {
        "0bgr",
        "0rgb",
        "bayer_bggr16be",
        "bayer_bggr16le",
        "bayer_bggr8",
        "bayer_gbrg16be",
        "bayer_gbrg16le",
        "bayer_gbrg8",
        "bayer_grbg16be",
        "bayer_grbg16le",
        "bayer_grbg8",
        "bayer_rggb16be",
        "bayer_rggb16le",
        "bayer_rggb8",
        "bgr0",
        "bgr24",
        "bgr4",
        "bgr444be",
        "bgr444le",
        "bgr48be",
        "bgr48le",
        "bgr4_byte",
        "bgr555be",
        "bgr555le",
        "bgr565be",
        "bgr565le",
        "bgr8",
        "gbrp",
        "gbrp10be",
        "gbrp10le",
        "gbrp10msbbe",
        "gbrp10msble",
        "gbrp12be",
        "gbrp12le",
        "gbrp12msbbe",
        "gbrp12msble",
        "gbrp14be",
        "gbrp14le",
        "gbrp16be",
        "gbrp16le",
        "gbrp9be",
        "gbrp9le",
        "gbrpf16be",
        "gbrpf16le",
        "gbrpf32be",
        "gbrpf32le",
        "gray",
        "gray10be",
        "gray10le",
        "gray12be",
        "gray12le",
        "gray14be",
        "gray14le",
        "gray16be",
        "gray16le",
        "gray32be",
        "gray32le",
        "gray9be",
        "gray9le",
        "grayf16be",
        "grayf16le",
        "grayf32be",
        "grayf32le",
        "monob",
        "monow",
        "nv12",
        "nv16",
        "nv20be",
        "nv20le",
        "nv21",
        "nv24",
        "nv42",
        "p010be",
        "p010le",
        "p012be",
        "p012le",
        "p016be",
        "p016le",
        "p210be",
        "p210le",
        "p212be",
        "p212le",
        "p216be",
        "p216le",
        "p410be",
        "p410le",
        "p412be",
        "p412le",
        "p416be",
        "p416le",
        "rgb0",
        "rgb24",
        "rgb4",
        "rgb444be",
        "rgb444le",
        "rgb48be",
        "rgb48le",
        "rgb4_byte",
        "rgb555be",
        "rgb555le",
        "rgb565be",
        "rgb565le",
        "rgb8",
        "rgb96be",
        "rgb96le",
        "rgbf16be",
        "rgbf16le",
        "rgbf32be",
        "rgbf32le",
        "uyvy422",
        "uyyvyy411",
        "v30xbe",
        "v30xle",
        "vuyx",
        "vyu444",
        "x2bgr10be",
        "x2bgr10le",
        "x2rgb10be",
        "x2rgb10le",
        "xv30be",
        "xv30le",
        "xv36be",
        "xv36le",
        "xv48be",
        "xv48le",
        "xyz12be",
        "xyz12le",
        "y210be",
        "y210le",
        "y212be",
        "y212le",
        "y216be",
        "y216le",
        "yuv410p",
        "yuv411p",
        "yuv420p",
        "yuv420p10be",
        "yuv420p10le",
        "yuv420p12be",
        "yuv420p12le",
        "yuv420p14be",
        "yuv420p14le",
        "yuv420p16be",
        "yuv420p16le",
        "yuv420p9be",
        "yuv420p9le",
        "yuv422p",
        "yuv422p10be",
        "yuv422p10le",
        "yuv422p12be",
        "yuv422p12le",
        "yuv422p14be",
        "yuv422p14le",
        "yuv422p16be",
        "yuv422p16le",
        "yuv422p9be",
        "yuv422p9le",
        "yuv440p",
        "yuv440p10be",
        "yuv440p10le",
        "yuv440p12be",
        "yuv440p12le",
        "yuv444p",
        "yuv444p10be",
        "yuv444p10le",
        "yuv444p10msbbe",
        "yuv444p10msble",
        "yuv444p12be",
        "yuv444p12le",
        "yuv444p12msbbe",
        "yuv444p12msble",
        "yuv444p14be",
        "yuv444p14le",
        "yuv444p16be",
        "yuv444p16le",
        "yuv444p9be",
        "yuv444p9le",
        "yuvj411p",
        "yuvj420p",
        "yuvj422p",
        "yuvj440p",
        "yuvj444p",
        "yuyv422",
        "yvyu422",
    }
)

#: Pixel formats `ffprobe -show_pixel_formats -of json` reports with
#: ``flags.alpha == 1`` **and** ``flags.hwaccel == 0`` **and** every
#: component's ``bit_depth <= 8`` -- 13 formats, measured against ffmpeg 9.0
#: (docs/specs/archive/spec-webm-alpha.md). A source stream whose probed ``pix_fmt``
#: is a member of this set already carries its alpha channel at 8 bits or
#: less, so forcing it into `webm`'s ``yuva420p`` fallback truncates nothing
#: -- no depth-reduction note is owed. Every alpha-capable format *outside*
#: this set (54 of the 67 that carry the alpha flag, `gbrap10le`,
#: `rgba64be`, `yuva444p12le`, ...) is deeper than 8 bits per component, so
#: the fallback's forced 8-bit `yuva420p` genuinely reduces it. `pal8` is a
#: member -- ffprobe reports it with ``flags.alpha == 1`` (a palette entry
#: may carry an alpha byte) but only 8 bits per index -- so an opaque
#: paletted source's real cost, chroma subsampling from `gbrp` to 4:2:0, is
#: carried by the ordinary re-encode note like every other fallback in this
#: registry, never by the depth note.
#:
#: Same directionality as `ALPHA_FREE_PIX_FMTS` above: an omission from this
#: set is read as "deeper than 8 bits" and fires the note, which is the safe
#: default when the probe cannot decide (`docs/constitution.md`). Pinned as a
#: literal for the same reason -- the test suite must pass with no ffmpeg
#: installed.
#:
#: Regenerate with (PowerShell):
#:
#:   $pf = & ffprobe -v quiet -show_pixel_formats -of json | ConvertFrom-Json
#:   $pf.pixel_formats |
#:     Where-Object {
#:       $depths = $_.components | ForEach-Object { [int]$_.bit_depth }
#:       $_.flags.alpha -eq 1 -and $_.flags.hwaccel -eq 0 -and
#:         ($depths | Measure-Object -Maximum).Maximum -le 8
#:     } | Select-Object -ExpandProperty name | Sort-Object
#:
#: then paste the sorted names back in below and re-run
#: ``tests/test_profiles.py::TestShallowAlphaPixFmts::test_pinned_count_is_13``.
SHALLOW_ALPHA_PIX_FMTS = frozenset(
    {
        "abgr",
        "argb",
        "ayuv",
        "bgra",
        "gbrap",
        "pal8",
        "rgba",
        "uyva",
        "vuya",
        "ya8",
        "yuva420p",
        "yuva422p",
        "yuva444p",
    }
)

MP4 = Profile(
    label="MP4",
    name="mp4",
    description="Video: copies compatible streams, re-encodes the rest to h264/aac",
    target_suffix=".mp4",
    muxer="mp4",
    container_options=FASTSTART,
    # Deliberately not "-map 0": that also selects MKV attachments (font files
    # for ASS subtitles) and data streams, which MP4 cannot hold, so an
    # otherwise perfectly remuxable file would fail. The trailing "?" makes
    # each selector optional instead of fatal.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:v? -map 0:a? -map 0:s? -c copy -c:s mov_text"),
    ),
    explicit_streams=False,
    # The same "?" selectors that make the remux survivable also make it
    # incomplete: nothing selects attachments or data streams, so a source
    # carrying either loses it without ffmpeg ever complaining.
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=MP4_VIDEO_CODECS,
            accept_options=flags("-c:v:{n} copy"),
            fallback_options=flags("-c:v:{n} libx264 -crf:v:{n} 18"),
            fallback_name="h264",
        ),
        "audio": StreamRule(
            copy_mask=MP4_AUDIO_CODECS,
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} aac -b:a:{n} 192k"),
            fallback_name="aac",
        ),
        "subtitle": StreamRule(
            copy_mask=TEXT_SUBTITLE_CODECS,
            # A cheap in-kind transcode, not a literal copy: MP4 only holds
            # text subtitles as its own mov_text.
            accept_options=flags("-c:s:{n} mov_text"),
            drop_reason="bitmap subtitles cannot be stored in MP4",
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags(
            "-map 0:v:0? -map 0:a? "
            "-c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p "
            "-c:a aac -b:a 192k"
        ),
        notes=(
            "re-encoded to h264/aac (lossy); subtitles and extra video streams dropped",
            "10-bit or HDR sources are reduced to 8-bit yuv420p for player compatibility",
        ),
    ),
)

WAV = Profile(
    label="WAV",
    name="wav",
    description="Audio: single stream, uncompressed 16-bit PCM",
    target_suffix=".wav",
    muxer="wav",
    container_options=(),
    # The stream is selected explicitly rather than left to ffmpeg's implicit
    # "best stream" heuristic, so a file with several audio streams converts
    # predictably instead of quietly depending on which one ffmpeg prefers.
    cheap_attempt=Attempt(label="pcm_s16le", options=flags("-map 0:a:0 -c:a pcm_s16le")),
    explicit_streams=True,
    # One index is named and nothing else is, so every further stream the
    # source carries -- a second audio track, cover art -- is left behind.
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            # Empty by construction: WAV holds nothing as-is, only PCM.
            copy_mask=frozenset(),
            # Never emitted -- the empty copy mask means the accept branch of
            # stream-decision.md can never be reached -- so it carries no
            # placeholder either, same as the fallback below.
            accept_options=(),
            fallback_options=flags("-c:a pcm_s16le"),
            # No fallback_name: decoding to PCM is the definition of WAV, not
            # a loss, so the re-encode carries no note.
            stream_limit=1,
        ),
    },
)


class _AcceptAnyCodec(frozenset):
    """A copy mask that is empty by every ordinary measure yet accepts anything.

    ``len()`` is 0 and iterating it yields nothing -- the "empty-meaning" shape
    ``docs/specs/archive/spec-video-formats.md`` asks for -- but membership testing
    always succeeds, so :func:`converter.jobs._decide_stream`'s
    ``stream.codec_name in rule.copy_mask`` check reads it as "always accept"
    without the engine (a leaf-adjacent module MKV's profile must not import
    anyway) needing to know it. Enumerating font codec names instead would be
    wrong by construction: ffprobe derives an attachment's codec name from its
    MIME type, and a modern font's MIME type (``font/ttf``, ``font/otf``) reads
    back as ``unknown`` -- measured against ffmpeg 9.0.
    """

    def __contains__(self, item: object) -> bool:
        return True


#: Codecs Matroska accepts as a stream copy for video, measured against ffmpeg
#: 9.0 -- includes vp9 and av1 from a WebM source, unlike MP4's narrower mask.
MKV_VIDEO_CODECS = frozenset(
    {
        "h264",
        "hevc",
        "av1",
        "vp8",
        "vp9",
        "mpeg4",
        "mpeg2video",
        "theora",
        "prores",
        "ffv1",
        "mjpeg",
    }
)
#: Codecs Matroska accepts as a stream copy for audio, measured the same way.
MKV_AUDIO_CODECS = frozenset(
    {
        "aac",
        "mp3",
        "ac3",
        "eac3",
        "dts",
        "truehd",
        "flac",
        "opus",
        "vorbis",
        "alac",
        "pcm_s16le",
    }
)
#: Subtitle codecs Matroska accepts as a literal copy -- text *and* bitmap,
#: unlike MP4's text-only mask. ``mov_text`` is deliberately absent: Matroska
#: rejects a mov_text stream copy outright (measured: exit 127, "Subtitle codec
#: mov_text ... is not supported"), so a mov_text source falls through to the
#: ``srt`` fallback below instead of being listed here as copyable.
MKV_SUBTITLE_CODECS = frozenset(
    {
        "subrip",
        "ass",
        "ssa",
        "webvtt",
        "text",
        "hdmv_pgs_subtitle",
        "dvd_subtitle",
        "dvb_subtitle",
    }
)

MKV = Profile(
    label="MKV",
    name="mkv",
    description="Video: copies almost every codec as-is, keeps font attachments",
    target_suffix=".mkv",
    muxer="matroska",
    # Measured: +faststart is MP4/MOV furniture that MKV's own muxer ignores,
    # so declaring it here would be noise, not a real container option.
    container_options=(),
    # Matroska is the one target in this phase that rarely re-encodes, so its
    # cheap attempt maps every stream type its muxer can hold -- video, audio,
    # subtitle, *and* attachment ("-map 0:t?"), which no earlier profile has
    # needed. Still not "-map 0": that would also select data and timecode
    # streams, which no "v/a/s/t" map -- MKV's included -- carries at all
    # (measured).
    #
    # Issue #67, docs/specs/archive/spec-stream-disposition.md: the standing note this
    # cheap attempt used to carry alongside the map is retired. jobs.verify_success
    # already names a real data or timecode drop per stream via _structural_drop's
    # "not supported by MKV" branch -- MKV declares no "data" rule, so any such
    # stream is caught regardless of what the map above did or did not select.
    # Unlike MOV/MP4, MKV's muxer never regenerates one from source metadata
    # (measured, ffmpeg 9.0: a source carrying a `tmcd` timecode track converts
    # to MKV holding video and audio only, nothing put back), so no
    # confirm_drops forgiveness is even in play -- the per-stream note is exact
    # every time.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:v? -map 0:a? -map 0:s? -map 0:t? -c copy"),
    ),
    explicit_streams=False,
    # The blind "?" selectors carry every video, audio, subtitle and attachment
    # stream MKV's muxer can hold, but never a data or timecode one -- a real
    # one is still named by the success-side verification, per stream.
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=MKV_VIDEO_CODECS,
            accept_options=flags("-c:v:{n} copy"),
            fallback_options=flags("-c:v:{n} libx264 -crf:v:{n} 18"),
            fallback_name="h264",
        ),
        "audio": StreamRule(
            copy_mask=MKV_AUDIO_CODECS,
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} aac -b:a:{n} 192k"),
            fallback_name="aac",
        ),
        "subtitle": StreamRule(
            copy_mask=MKV_SUBTITLE_CODECS,
            accept_options=flags("-c:s:{n} copy"),
            fallback_options=flags("-c:s:{n} srt"),
            fallback_name="subrip",
        ),
        # No fallback and no drop_reason: the accept-everything mask means the
        # fallback branch of stream-decision.md can never be reached, the same
        # reason WAV's empty mask carries no accept_options.
        "attachment": StreamRule(
            copy_mask=_AcceptAnyCodec(),
            accept_options=flags("-c:t:{n} copy"),
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags(
            "-map 0:v:0? -map 0:a? "
            "-c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p "
            "-c:a aac -b:a 192k"
        ),
        notes=(
            "re-encoded to h264/aac (lossy); subtitles and extra video streams dropped",
            "10-bit or HDR sources are reduced to 8-bit yuv420p for player compatibility",
        ),
    ),
)

#: Codecs a MOV container accepts as a stream copy for video, measured against
#: ffmpeg 9.0. Narrower than MP4's mask in *two* codecs -- vp9 and av1, both
#: rejected by MOV's muxer ("vp9 only supported in MP4", "av1 only supported
#: in MP4 and AVIF") -- and also rejects vp8 ("VP8 muxing is currently not
#: supported"). Adds ffv1 and theora, which MP4 does not carry either, so this
#: is its own curated set rather than MP4_VIDEO_CODECS with an entry struck.
MOV_VIDEO_CODECS = frozenset(
    {"h264", "hevc", "prores", "mpeg4", "mpeg2video", "mjpeg", "ffv1", "theora"}
)
#: Codecs a MOV container accepts as a stream copy for audio, measured the same
#: way -- adds dts and pcm_s16le (tags dtsc, sowt) over MP4's mask.
MOV_AUDIO_CODECS = frozenset({"aac", "alac", "mp3", "ac3", "eac3", "dts", "pcm_s16le"})

MOV = Profile(
    label="MOV",
    name="mov",
    description="Video: copies compatible streams, re-encodes the rest to h264/aac; no attachments",
    target_suffix=".mov",
    muxer="mov",
    container_options=FASTSTART,
    # Deliberately maps "0:t?" even though MOV holds no attachment rule below:
    # MOV's muxer rejects any mapped attachment outright ("Could not find tag
    # for codec ttf", measured), so an attachment-bearing source fails this
    # cheap attempt and lands on the ladder's failure side instead, where the
    # missing rule drops it with a real per-stream note -- better than a
    # blanket standing note for the one case MOV can make loud. Still not
    # "-map 0": that would also select data and timecode streams, which no
    # "v/a/s/t" map -- MOV's included -- selects at all (measured).
    #
    # Unlike MKV's and WebM's otherwise identical shape (issue #67), MOV's
    # muxer *regenerates* a tmcd timecode track from the source's metadata even
    # though no selector maps it -- a data drop a blanket claim would have
    # gotten wrong for the commonest data stream a MOV source carries (issue
    # #66). What actually reaches the output is settled per file by the
    # success-side verification, which reads the written file rather than the
    # mapping -- a real data drop still gets its own per-stream note there.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:v? -map 0:a? -map 0:s? -map 0:t? -c copy -c:s mov_text"),
    ),
    explicit_streams=False,
    # The blind "?" selectors carry every video, audio and subtitle stream
    # MOV's muxer can hold, and an attachment only ever forces the cheap attempt
    # to fail; what the muxer does with a data stream is checked against the
    # output per file rather than declared here.
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=MOV_VIDEO_CODECS,
            accept_options=flags("-c:v:{n} copy"),
            fallback_options=flags("-c:v:{n} libx264 -crf:v:{n} 18"),
            fallback_name="h264",
        ),
        "audio": StreamRule(
            copy_mask=MOV_AUDIO_CODECS,
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} aac -b:a:{n} 192k"),
            fallback_name="aac",
        ),
        "subtitle": StreamRule(
            copy_mask=TEXT_SUBTITLE_CODECS,
            # A cheap in-kind transcode, not a literal copy: MOV only holds
            # text subtitles as its own mov_text, same as MP4.
            accept_options=flags("-c:s:{n} mov_text"),
            drop_reason="bitmap subtitles cannot be stored in MOV",
        ),
        # No "attachment" rule: MOV's muxer rejects any mapped attachment, so
        # mapping "0:t?" only ever forces this cheap attempt to fail when the
        # source has one. The type never reaches the success side, so it is
        # exempted from the partial_mapping equality (FORCED_FAILURE_TYPES,
        # docs/design/degradation-ladder.md, issue #39) rather than needing a
        # drop-only rule here. An attachment-bearing source falls through to
        # the selective rung, where the missing rule drops it with a real
        # per-stream note via _structural_drop (converter/jobs.py).
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags(
            "-map 0:v:0? -map 0:a? "
            "-c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p "
            "-c:a aac -b:a 192k"
        ),
        notes=(
            "re-encoded to h264/aac (lossy); subtitles and extra video streams dropped",
            "10-bit or HDR sources are reduced to 8-bit yuv420p for player compatibility",
        ),
    ),
)

#: Codecs a WebM container accepts as a stream copy for video, measured against
#: ffmpeg 9.0. WebM enforces its own codec set at the muxer level ("Only VP8 or
#: VP9 or AV1 video and Vorbis or Opus audio and WebVTT subtitles are supported
#: for WebM"), so a copy outside this mask does not silently degrade -- it fails
#: the cheap attempt outright and the ladder re-encodes.
WEBM_VIDEO_CODECS = frozenset({"vp8", "vp9", "av1"})
#: Codecs a WebM container accepts as a stream copy for audio, measured the
#: same way.
WEBM_AUDIO_CODECS = frozenset({"opus", "vorbis"})

WEBM = Profile(
    label="WebM",
    name="webm",
    description="Video: copies VP8/VP9/AV1 and Opus/Vorbis, re-encodes the rest to VP9/Opus",
    target_suffix=".webm",
    muxer="webm",
    # Measured: WebM's muxer enforces its own codec set and has no faststart
    # equivalent worth declaring, so this stays empty like MKV's.
    container_options=(),
    # Unlike MKV and MOV, deliberately does NOT map "0:t?": WebM does not reject
    # a mapped attachment, it silently discards it at exit 0 (measured), so
    # mapping it would buy nothing -- the "map to force a failure" trick MOV
    # uses does not work here. A source with an attachment still loses it, and
    # the success-side verification is what says so, per stream, since nothing
    # ever fails on one. Still not "-map 0": that would also select data and
    # timecode streams, which no "v/a/s" map -- WebM's included -- carries at
    # all (measured).
    #
    # Issue #67, docs/specs/archive/spec-stream-disposition.md: the standing note this
    # cheap attempt used to carry alongside the map is retired. WebM declares
    # no "attachment" or "data" rule, so jobs.verify_success's
    # _structural_drop already names any attachment, data or timecode stream
    # per stream via its "not supported by WebM" branch -- regardless of the
    # map above never selecting one, the same mechanism MP4's own attachment
    # gap already relies on. Measured, ffmpeg 9.0: WebM's muxer regenerates
    # nothing from source metadata (unlike MOV/MP4's `tmcd`), so no
    # confirm_drops forgiveness is in play here either.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:v? -map 0:a? -map 0:s? -c copy -c:s webvtt"),
    ),
    explicit_streams=False,
    # The blind "?" selectors carry every video, audio and subtitle stream
    # WebM's muxer can hold, but never an attachment, data or timecode stream --
    # a real one is still named by the success-side verification, per stream.
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=WEBM_VIDEO_CODECS,
            accept_options=flags("-c:v:{n} copy"),
            # VP9 needs "-b:v 0" alongside "-crf" to mean quality-targeted
            # mode; "-crf" alone leaves it in constrained-quality mode instead
            # (measured, spec-video-formats.md's "one open decision").
            fallback_options=flags(
                "-c:v:{n} libvpx-vp9 -crf:v:{n} 32 -b:v:{n} 0 -row-mt 1 -cpu-used 4"
            ),
            fallback_name="vp9",
            # Measured (spec-webm-alpha.md): "yuva420p" is the only alpha
            # pixel format libvpx-vp9 accepts without "-strict experimental",
            # and it round-trips the channel (at 8-bit -- a >8-bit source's
            # extra precision is truncated, not preserved losslessly, per the
            # spec's decision 1). #117 teaches the engine to read this and
            # append "-pix_fmt:v:{n}" on the fallback branch when a source
            # stream's probed pix_fmt is not in ALPHA_FREE_PIX_FMTS; this
            # issue (#116) only declares the value, and changes no argv this
            # profile builds today.
            alpha_pix_fmt="yuva420p",
        ),
        "audio": StreamRule(
            copy_mask=WEBM_AUDIO_CODECS,
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} libopus -b:a:{n} 128k"),
            fallback_name="opus",
        ),
        "subtitle": StreamRule(
            copy_mask=TEXT_SUBTITLE_CODECS,
            # A cheap in-kind transcode, not a literal copy: WebM only holds
            # text subtitles as WebVTT.
            accept_options=flags("-c:s:{n} webvtt"),
            drop_reason="bitmap subtitles cannot be stored in WebM",
        ),
        # No "attachment" rule: the cheap attempt maps no attachment at all
        # (unlike MOV, which maps one only to force a failure), so this type
        # never appears in mapped_types and needs no FORCED_FAILURE_TYPES
        # exemption either -- it is simply absent from both sides of the
        # equality, the same way MP4 declares no "attachment" rule. A source
        # that has one still succeeds the cheap attempt, and the success-side
        # verification (jobs.verify_success) names the drop per stream because
        # no rule matches "attachment" -- the only place that drop is ever
        # reported (issue #67).
    },
    # This Attempt is not built from rules and declares no alpha_pix_fmt of
    # its own. Decision (spec-webm-alpha.md Decision log, 2026-09-15): #117's
    # engine reaches the value by cross-referencing the "video" rule from
    # here, e.g. "video_rule = rules.get('video'); value =
    # video_rule.alpha_pix_fmt if video_rule else None" -- rather than this
    # Profile declaring the same "yuva420p" a second time. One declaration,
    # read from both rungs, instead of a duplicate literal the two could
    # drift out of. Both the dict lookup *and* the attribute access on its
    # result must be guarded: five profiles with a last_resort declare no
    # "video" rule at all (mp3, flac, m4a, ogg, opus), so
    # "rules['video'].alpha_pix_fmt" KeyErrors on all five and
    # "rules.get('video').alpha_pix_fmt" AttributeErrors on the same five --
    # neither shortcut is safe on its own. Costs nothing today: this rung is
    # defensive (Prior decisions -- unreachable once the selective rung is
    # fixed), so #116 adds no code for the cross-reference itself, only this
    # record of the choice.
    last_resort=Attempt(
        label="re-encode",
        options=flags(
            "-map 0:v:0? -map 0:a? "
            "-c:v libvpx-vp9 -crf 32 -b:v 0 -row-mt 1 -cpu-used 4 "
            "-c:a libopus -b:a 128k"
        ),
        notes=("re-encoded to vp9/opus (lossy); subtitles and extra video streams dropped",),
    ),
)

MP3 = Profile(
    label="MP3",
    name="mp3",
    description="Audio: single stream, MP3 (libmp3lame if re-encoded)",
    target_suffix=".mp3",
    muxer="mp3",
    container_options=(),
    # Blind by type, not by index: the mp3 muxer -- not this mapping --
    # enforces "at most one audio stream" (measured against ffmpeg 9.0,
    # docs/specs/archive/spec-audio-formats.md), so a second stream fails the cheap
    # attempt outright rather than needing an index-based selector to keep it
    # out; that is what lets stream_limit=1 coexist with a blind "-map 0:a?"
    # below, the muxer-enforced exemption docs/design/degradation-ladder.md
    # names, rather than WAV's index-named one.
    #
    # "-map 0:disp:attached_pic?" (docs/specs/archive/spec-stream-disposition.md): the
    # disposition specifier maps an embedded cover picture and nothing else --
    # measured, it never matches a real video stream, so this cheap attempt
    # still never sees one. "-c copy" replaces "-c:a copy" deliberately: with
    # no codec option covering the picture, ffmpeg would re-encode it to the
    # muxer's default instead of copying it, an undeclared loss the mask would
    # hide; "-c copy" behaves identically to "-c:a copy" for the audio stream
    # since the map now selects only audio and pictures.
    # Issue #78, docs/specs/archive/spec-stream-disposition.md: the standing note this
    # cheap attempt used to carry alongside the map is retired.
    # partial_mapping's success-side verification (jobs.verify_success) already
    # names every dropped stream -- index, codec and reason -- so the blanket
    # line was pure duplication for a plain video/subtitle drop, and for cover
    # art specifically it had already gone false the moment artwork started
    # being carried (issue #77).
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:a? -map 0:disp:attached_pic? -c copy"),
    ),
    explicit_streams=False,
    # "-map 0:a?" selects no video, subtitle or attachment stream, so any of
    # those a source carries is left behind without ffmpeg ever complaining.
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            copy_mask=frozenset({"mp3"}),
            # stream_limit=1 means at most one output audio stream ever exists,
            # so the position placeholder StreamRule's docstring describes is
            # left out -- there is only ever "{n} == 0" to substitute.
            accept_options=flags("-c:a copy"),
            fallback_options=flags("-c:a libmp3lame -q:a 2"),
            fallback_name="mp3",
            stream_limit=1,
        ),
        # Accept-anything mask, the same mechanism MKV's attachment rule uses
        # (_AcceptAnyCodec above): the decision resting on this rule is the
        # disposition, not the codec, so enumerating codec names would repeat
        # the phase-4 mistake the MP4 attachment rule corrected. No
        # stream_limit: one "-map 0:disp:attached_pic?" carries *every*
        # picture a source holds (measured), so a limit of 1 would report a
        # carried picture as dropped (Prior decisions, spec-stream-disposition.md).
        "attached_pic": StreamRule(
            copy_mask=_AcceptAnyCodec(),
            accept_options=flags("-c:v:{n} copy"),
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:a:0 -c:a libmp3lame -q:a 2"),
        # Rescues the one case the selective rung cannot: a mask hit whose
        # -c:a copy the mp3 muxer refuses regardless. Explicit-index, so unlike
        # the selective rung it cannot name a per-stream drop itself -- this is
        # the only place that information about it exists.
        notes=(
            "non-audio streams, and any audio stream beyond the first, are not carried into MP3",
        ),
    ),
)

FLAC = Profile(
    label="FLAC",
    name="flac",
    description="Audio: single stream, lossless FLAC",
    target_suffix=".flac",
    muxer="flac",
    container_options=(),
    # Same blind-by-type shape and the same reason as MP3's above: the flac
    # muxer enforces "at most one audio stream" itself.
    #
    # Same disposition addition as MP3's, and the same "-c copy" reasoning --
    # see its comment (docs/specs/archive/spec-stream-disposition.md).
    # Standing note retired -- issue #78, see MP3's identical comment.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:a? -map 0:disp:attached_pic? -c copy"),
    ),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            copy_mask=frozenset({"flac"}),
            accept_options=flags("-c:a copy"),
            fallback_options=flags("-c:a flac"),
            # No fallback_name: encoding into a container's own lossless codec
            # gives up nothing, the same rule WAV's PCM fallback carries.
            stream_limit=1,
        ),
        # Same accept-anything shape as MP3's -- see its comment.
        "attached_pic": StreamRule(
            copy_mask=_AcceptAnyCodec(),
            accept_options=flags("-c:v:{n} copy"),
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:a:0 -c:a flac"),
        # Unlike MP3's, this note names no codec loss -- flac is lossless --
        # only the streams -map 0:a:0 cannot reach, the same information MP3's
        # last-resort note carries for the same structural reason.
        notes=(
            "non-audio streams, and any audio stream beyond the first, are not carried into FLAC",
        ),
    ),
)

M4A = Profile(
    label="M4A",
    name="m4a",
    description="Audio: every stream the source has; most players use only the first",
    target_suffix=".m4a",
    muxer="ipod",
    container_options=(),
    # ".m4a" auto-selects the "ipod" muxer, whose accept set is narrower than a
    # standard MP4's -- it rejects mp3, opus and flac stream copies -- so the
    # mask below is curated by hand rather than reused from MP4_AUDIO_CODECS
    # (docs/specs/archive/spec-audio-formats.md).
    #
    # Same disposition addition as MP3's cheap attempt, and the same reason
    # "-c:a copy" becomes "-c copy": trap 1 in
    # docs/specs/archive/spec-stream-disposition.md. Measured, this one matters most --
    # the ipod muxer's *default* video encoder is h264, which ipod then
    # rejects, so leaving "-c:a copy" in place would fail every artwork-bearing
    # "--to m4a" at rung 1 rather than silently mis-encoding as mp3/flac would.
    # Standing note retired -- issue #78, see MP3's identical comment.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:a? -map 0:disp:attached_pic? -c copy"),
    ),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            copy_mask=frozenset({"aac", "alac"}),
            # No stream_limit: the ipod muxer holds several audio streams, so
            # every one the source has is carried rather than one kept and the
            # rest silently dropped -- unlike mp3/flac, whose muxers enforce
            # exactly one. The position placeholder is required here, unlike
            # mp3/flac's bare form: ffmpeg's unindexed "-c:a" options are not
            # positional -- when several are given, the *last* one wins for
            # every audio output stream, not one per stream in map order
            # (measured against ffmpeg 9.0: a two-stream source with one
            # mask hit and one miss had its accepted stream silently
            # re-encoded anyway). MP4's video/audio rules already carry this
            # placeholder for the same reason.
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} aac -b:a:{n} 192k"),
            fallback_name="aac",
        ),
        # Same accept-anything shape as MP3's -- see its comment.
        "attached_pic": StreamRule(
            copy_mask=_AcceptAnyCodec(),
            accept_options=flags("-c:v:{n} copy"),
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:a:0 -c:a aac -b:a 192k"),
        notes=(
            "non-audio streams, and any audio stream beyond the first, are not carried into M4A",
        ),
    ),
)

OGG = Profile(
    label="OGG",
    name="ogg",
    description="Audio: every stream the source has; most players use only the first",
    target_suffix=".ogg",
    muxer="ogg",
    container_options=(),
    # "-c copy" rather than "-c:a copy": the ogg muxer's own video codec is
    # theora, so mapping video here would pass a theora source straight
    # through as a whole video file renamed ".ogg" -- the same defect that
    # rules m4a out. The cheap attempt maps audio only, so the two spellings
    # behave identically; "-c copy" is what the spec pins.
    # Issue #78, docs/specs/archive/spec-stream-disposition.md: the standing note this
    # cheap attempt used to carry alongside the map is retired -- ogg gains no
    # artwork rule (Out of scope), so a cover-art stream here is an ordinary
    # video stream and partial_mapping's success-side verification
    # (jobs.verify_success) already names its drop per stream, the same as any
    # other unsupported type. The blanket line was pure duplication.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:a? -c copy"),
    ),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            # The ogg muxer accepts vorbis, opus and flac as-is; it rejects
            # mp3 and aac (docs/specs/archive/spec-audio-formats.md).
            copy_mask=frozenset({"vorbis", "opus", "flac"}),
            # No stream_limit: the ogg muxer holds several audio streams. The
            # position placeholder is required for the same reason m4a's
            # audio rule carries one -- see its comment.
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} libvorbis -q:a:{n} 5"),
            fallback_name="vorbis",
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:a:0 -c:a libvorbis -q:a 5"),
        notes=(
            "non-audio streams, and any audio stream beyond the first, are not carried into OGG",
        ),
    ),
)

OPUS = Profile(
    label="OPUS",
    name="opus",
    description="Audio: every stream the source has; most players use only the first",
    target_suffix=".opus",
    muxer="opus",
    container_options=(),
    # "-c copy": on the happy path the muxer, not the copy mask, decides --
    # the opus muxer also accepts a Vorbis stream, so a blind copy can ship a
    # file whose extension lies about its contents. That risk is accepted
    # (Prior decisions, spec-audio-formats.md: "opus copies") because forcing
    # every already-Opus file through libopus would be a real generation loss
    # on the common case to prevent a mislabel reachable only from an Ogg
    # source.
    # Standing note retired -- issue #78, see OGG's identical comment.
    cheap_attempt=Attempt(
        label="remux",
        options=flags("-map 0:a? -c copy"),
    ),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "audio": StreamRule(
            copy_mask=frozenset({"opus"}),
            # "opus does not copy" describes the cheap attempt alone; the
            # selective rung does, on a mask hit -- an empty accept_options,
            # WAV's precedent, would emit a map with no codec option and
            # produce an undeclared re-encode instead (Prior decisions,
            # spec-audio-formats.md). The spec's Prior decisions row pins this
            # as the bare flags("-c:a copy"); review measured that bare form
            # broken against a real multi-stream, mixed accept/fallback
            # source (see m4a's audio rule comment) and the spec was amended
            # accordingly -- this carries the position placeholder like the
            # other two new profiles rather than the row's original text.
            accept_options=flags("-c:a:{n} copy"),
            # No stream_limit: the opus muxer holds several audio streams, by
            # copy and by encode.
            fallback_options=flags("-c:a:{n} libopus -b:a:{n} 128k"),
            fallback_name="opus",
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:a:0 -c:a libopus -b:a 128k"),
        notes=(
            "non-audio streams, and any audio stream beyond the first, are not carried into OPUS",
        ),
    ),
)

#: Phase 5 (`docs/specs/archive/spec-image-formats.md`): the image2 muxer -- the one
#: behind PNG, JPEG, TIFF and BMP -- accepts *any* video codec under
#: ``-c copy``, so a stream copy would ship a mislabelled file (measured:
#: ``flat.jpg -c copy out.png`` exits 0 and writes a JPEG named ``.png``).
#: Every profile below forces its encoder in the cheap attempt instead, and the
#: copy mask -- and the copy branch it drives on the rarely-reached selective
#: rung -- exists only for the case a source's video stream already carries the
#: target's own codec.
#:
#: The same muxer also refuses to write more than one frame to one output file
#: ("Cannot write more than one file with the same name"), so a multi-frame
#: source fails both the cheap attempt and the selective rung; only the
#: ``last_resort`` below, which adds ``-frames:v 1``, can turn a video into a
#: still. A source with two video streams (cover art beside the real one) hits
#: the same failure for the same reason, which is what ``stream_limit=1``
#: (muxer-enforced, not mapping-enforced -- the cheap attempt still maps
#: ``0:v?`` blindly) is for.
#:
#: The ``last_resort``'s explicit ``-map 0:v:0`` selects only the first video
#: stream and nothing else, the same shape MP3's and FLAC's index-named
#: last-resort above uses -- so, like theirs, it cannot name a per-stream drop
#: itself and carries a standing note for whatever it structurally cannot
#: reach (docs/design/degradation-ladder.md: "Every rung carries its own
#: notes").
PNG = Profile(
    label="PNG",
    name="png",
    description="Image: force-encoded to PNG, lossless",
    target_suffix=".png",
    muxer="image2",
    container_options=(),
    cheap_attempt=Attempt(label="force-encode", options=flags("-map 0:v? -c:v png")),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"png"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v png"),
            # No fallback_name: re-encoding into PNG's own lossless codec
            # gives up nothing worth naming.
            fallback_name=None,
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="single-frame",
        options=flags("-map 0:v:0 -frames:v 1 -c:v png"),
        notes=(
            "only the first frame was kept; PNG cannot hold more than one image",
            "non-video streams, and any video stream beyond the first, are not carried into PNG",
        ),
    ),
)

# Issue #67, docs/specs/archive/spec-stream-disposition.md: the QA finding this issue
# was filed against reads "standing notes fire when nothing was lost **and
# name no stream**" -- this covered JPG's, GIF's and AVIF's standing notes
# below (transparency, colour palette, frame reduction) and recorded two
# separate halves of it, only one of which #67 itself fixed.
#
# * Half one -- firing when nothing was lost. Worded as claims about what
#   *this profile's pipeline always does* ("GIF holds at most a 256-colour
#   palette", "AVIF holds a single frame" -- true of this profile's forced
#   pipeline specifically, not of the GIF/AVIF formats, which support more
#   colours and more frames elsewhere), true of every conversion through that
#   profile regardless of what the source held -- not a claim that *this*
#   file's colour count or frame count was actually reduced, so they do not
#   over-report the way the retired MKV/WEBM notes did. #67 itself fixed the
#   one defect here: GIF's note used to read "colours are reduced", an action
#   claim measured false for an already-GIF, already-<=256-colour source
#   (which re-encodes pixel-identically) -- reworded to the fact-not-action
#   shape above.
# * Half two -- naming a stream index and codec. #67 left this unfixed for
#   all five notes across all three profiles, recording it as a gap needing
#   both a `pix_fmt`/frame-count field on `Stream` (converter/ffmpegtool.py)
#   and new decision logic in `jobs.py`'s engine to compare a kept stream's
#   measured properties against what its target actually holds -- both out
#   of that issue's file boundary. Issue #105 closed this for the
#   *transparency* third of it: `Stream.pix_fmt` (added by #104) plus
#   `Profile.alpha_unsupported` below and `jobs.transparency_notes`/
#   `jobs._selective_transparency_notes` now decide, per stream, whether
#   *this* file's transparency was actually at risk, naming the surviving
#   stream's index and codec when it fires and staying silent for an
#   ordinary opaque source. That closes it for the two rungs that ever hold a
#   stream list -- the transparency clause is gone from the cheap attempt's
#   own `notes` tuple below on all three profiles. `last_resort`, which never
#   sees a stream list, is deliberately left out of that widening
#   (spec-within-stream-loss-notes.md's Outcome and Decision log): its
#   transparency clause stands below on all three profiles exactly as
#   before, in JPG's and GIF's case verbatim -- AVIF's is verbatim too, but
#   sits alongside a frame-count clause this same issue *did* reword (next
#   paragraph), so "verbatim" describes the transparency half of that rung
#   only, not the whole tuple.
#
#   The colour-count and frame-count thirds of half two are unfixed by this
#   issue everywhere they appear -- neither names a stream index or codec,
#   and both stay format facts about the *shape* of what the profile can
#   hold rather than a per-stream verdict. Their *text* is not frozen: #67
#   already reworded GIF's palette line once (above), and this issue rewords
#   AVIF's frame line for the same reason, in both its `cheap_attempt` and
#   its `last_resort` tuple -- "a multi-frame source is reduced to a single
#   frame" was an action claim measured false for a source already holding
#   one frame, so it becomes "AVIF holds a single frame" here, the same
#   fact-not-action shape GIF's line already has. Counting distinct colours
#   needs a decode pass, and naming a frame count would need
#   `-count_packets`, which this issue's own gate measured and declined
#   (spec-within-stream-loss-notes.md's Decision log) -- so both stay
#   unconditional, index-less standing notes regardless of wording. That spec
#   records them as an accepted deviation from stream-decision.md's "every
#   note names three things" rule rather than a carve-out that document
#   itself grants yet -- #106 is where stream-decision.md is amended to say
#   so.
#
# Retiring the colour-count and frame-count notes outright, leaving that
# within-stream loss unsaid entirely, would violate docs/constitution.md's
# "never report success for a conversion that silently dropped something" --
# an unmeasured loss is still a loss the constitution forbids leaving unsaid
# -- so both stay unconditional standing notes rather than being deleted.
JPG = Profile(
    label="JPG",
    name="jpg",
    description="Image: force-encoded to JPEG; transparency is not carried",
    target_suffix=".jpg",
    muxer="image2",
    container_options=(),
    cheap_attempt=Attempt(
        label="force-encode",
        options=flags("-map 0:v? -c:v mjpeg -q:v 2"),
        # Standing note, not a fallback-branch one: this cheap attempt always
        # wins for an ordinary single-frame image (it forces the encoder
        # unconditionally), so it is the only rung whose notes are ever
        # actually reported for the overwhelming majority of inputs. Retained
        # unconditionally -- see the module-level comment above this profile.
        # The transparency half that used to stand alongside it (issue #67)
        # moved off this static tuple -- it is now conditional on the
        # source's measured pix_fmt (alpha_unsupported below,
        # converter.jobs.transparency_notes, issue #105) and fires only when
        # the source could actually carry alpha.
        notes=("the image was re-encoded",),
    ),
    explicit_streams=False,
    partial_mapping=True,
    alpha_unsupported=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"mjpeg"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v mjpeg -q:v 2"),
            fallback_name="mjpeg",
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="single-frame",
        options=flags("-map 0:v:0 -frames:v 1 -c:v mjpeg -q:v 2"),
        # Carries the old combined re-encode-plus-transparency wording that
        # used to stand on the cheap attempt too, before issue #105 made the
        # transparency half conditional there: this rung re-encodes just as
        # the cheap attempt does, but never sees a stream list to compute
        # that conditional verdict from, so it keeps the static statement.
        notes=(
            "only the first frame was kept; JPEG cannot hold more than one image",
            "transparency is not carried by JPEG; the image was re-encoded",
            "non-video streams, and any video stream beyond the first, are not carried into JPEG",
        ),
    ),
)

TIFF = Profile(
    label="TIFF",
    name="tiff",
    description="Image: force-encoded to TIFF, lossless",
    target_suffix=".tiff",
    muxer="image2",
    container_options=(),
    cheap_attempt=Attempt(label="force-encode", options=flags("-map 0:v? -c:v tiff")),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"tiff"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v tiff"),
            fallback_name=None,
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="single-frame",
        options=flags("-map 0:v:0 -frames:v 1 -c:v tiff"),
        notes=(
            "only the first frame was kept; TIFF cannot hold more than one image",
            "non-video streams, and any video stream beyond the first, are not carried into TIFF",
        ),
    ),
)

BMP = Profile(
    label="BMP",
    name="bmp",
    description="Image: force-encoded to BMP, lossless",
    target_suffix=".bmp",
    muxer="image2",
    container_options=(),
    cheap_attempt=Attempt(label="force-encode", options=flags("-map 0:v? -c:v bmp")),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"bmp"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v bmp"),
            fallback_name=None,
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="single-frame",
        options=flags("-map 0:v:0 -frames:v 1 -c:v bmp"),
        notes=(
            "only the first frame was kept; BMP cannot hold more than one image",
            "non-video streams, and any video stream beyond the first, are not carried into BMP",
        ),
    ),
)

#: Phase 5 (`docs/specs/archive/spec-image-formats.md`): the animated-capable trio.
#: ``gif`` and ``webp`` write every frame of a multi-frame source -- an
#: animation, not a still -- so unlike the image2 four above, neither carries a
#: frame limit anywhere. ``avif``'s muxer silently keeps only one frame no
#: matter what is asked of it (measured: dropping ``-still-picture 1`` still
#: yields one frame), so its reduction can only ever be *named*, never avoided,
#: which is why it carries a standing note instead of a `last_resort` shaped
#: around extraction.
#:
#: ``webp``'s muxer self-polices (a non-matching codec copy exits 127, "webp
#: muxer supports only codec webp"), so it keeps a bare ``-c copy`` cheap
#: attempt safely -- it loses neither alpha nor frames, so no standing note's
#: reachability depends on which rung wins. ``gif`` and ``avif`` are different:
#: their drafted copy-based cheap attempt only ever won for a source already in
#: that format, the one input with nothing to lose, so both force their encoder
#: instead -- the cheap attempt then always wins and both standing notes always
#: print. Measured, this costs `gif` only CPU (a GIF source re-encodes through
#: `-c:v gif` pixel-identically) and costs `avif` a real generation loss plus
#: several seconds per already-AVIF file, accepted so its frame loss is named
#: rather than left silent (issue #105: an already-AVIF source's transparency
#: is *not* named here -- its `gbrp` pix_fmt correctly suppresses that note,
#: since no AV1 decode path in this build ever surfaces its alpha in the
#: first place; see `ALPHA_FREE_PIX_FMTS`'s own comment).
#:
#: All three still declare `stream_limit=1`: none of these muxers holds more
#: than one video *stream* (a second one -- cover art beside an animation --
#: fails the cheap attempt outright), which is orthogonal to how many *frames*
#: the one stream it does hold may carry.
GIF = Profile(
    label="GIF",
    name="gif",
    description="Image: force-encoded to GIF, animated; a photograph is reduced to 256 colours",
    target_suffix=".gif",
    muxer="gif",
    container_options=(),
    cheap_attempt=Attempt(
        label="force-encode",
        options=flags("-map 0:v? -c:v gif"),
        # Standing note, not a fallback-branch one: this cheap attempt always
        # wins (it forces the encoder unconditionally), so it is the only rung
        # whose notes are ever actually reported for the overwhelming majority
        # of inputs -- the same shape JPG's cheap-attempt note is. Retained
        # unconditionally -- issue #67, see the module-level comment above JPG
        # for why: it is a within-stream loss no per-stream drop note can
        # replace. Worded as a format fact, true of every conversion to GIF
        # regardless of what the source held -- not a claim that *this* file's
        # colour count was actually reduced (issue #67 review: an already-GIF,
        # already <=256-colour source re-encodes pixel-identically, measured,
        # so "colours are reduced" would have been a false claim of an action
        # that did not happen for that file; "holds at most" makes the same
        # point as a limit instead).
        # Issue #105: a transparency line used to stand alongside this one --
        # it moved off this static tuple entirely, and is now conditional on
        # the source's measured pix_fmt (alpha_unsupported below,
        # converter.jobs.transparency_notes). Every .gif source still fires
        # it: ffmpeg's gif decoder reports bgra unconditionally, opaque or
        # not, so the over-report is deliberate, not a regression.
        notes=("GIF holds at most a 256-colour palette",),
    ),
    explicit_streams=False,
    partial_mapping=True,
    alpha_unsupported=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"gif"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v gif"),
            # Declared, unlike PNG/TIFF/BMP: GIF is a 256-colour palette format,
            # not a lossless one, so the selective rung's re-encode branch must
            # name the quantisation the same way JPG's "mjpeg" does.
            fallback_name="gif",
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:v:0 -c:v gif"),
        notes=(
            # The palette line repeats the cheap attempt's own standing note
            # (this rung is only reached when that attempt failed, so its
            # note never printed). The transparency line is different: issue
            # #105 made it conditional on the cheap attempt, computed from a
            # stream list this index-named rung never has, so it keeps the
            # old static wording here instead -- the same reasoning JPG's
            # last_resort keeps its old combined wording for.
            "transparency is not carried by GIF",
            "GIF holds at most a 256-colour palette",
            "non-video streams, and any video stream beyond the first, are not carried into GIF",
        ),
    ),
)

#: WebP's muxer self-polices and loses neither alpha nor frames (measured), so
#: it is the one target in this trio that keeps a bare copy-based cheap
#: attempt -- see the block comment above GIF for the full reasoning.
WEBP = Profile(
    label="WEBP",
    name="webp",
    description="Image: copies compatible streams, animated; falls back to WebP re-encode",
    target_suffix=".webp",
    muxer="webp",
    container_options=(),
    cheap_attempt=Attempt(label="remux", options=flags("-map 0:v? -c copy")),
    explicit_streams=False,
    partial_mapping=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"webp"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v libwebp -quality:v 80"),
            # Declared: the fallback is a real, lossy re-encode (quality 80),
            # unlike PNG/TIFF/BMP's lossless one, so it must be named.
            fallback_name="webp",
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:v:0 -c:v libwebp -quality:v 80"),
        notes=(
            "the image was re-encoded to WebP (lossy)",
            "non-video streams, and any video stream beyond the first, are not carried into WEBP",
        ),
    ),
)

AVIF = Profile(
    label="AVIF",
    name="avif",
    description="Image: force-encoded to AVIF; a multi-frame source is reduced to a single frame",
    target_suffix=".avif",
    muxer="avif",
    container_options=(),
    cheap_attempt=Attempt(
        label="force-encode",
        options=flags("-map 0:v? -c:v libaom-av1 -crf:v 30 -still-picture 1"),
        # Standing note: the cheap attempt always wins (forced encoder), so
        # this is the only place AVIF's one silent loss this phase cannot
        # avoid -- the muxer keeps one frame no matter what is asked of it --
        # is ever actually named. Retained unconditionally -- issue #67, see
        # the module-level comment above JPG for why: it is a within-stream
        # loss no per-stream drop note can replace. Measured: a
        # single-frame, alpha-less source still prints this note. Reworded
        # (issue #101/#105) to read as a format fact true of every input,
        # single-frame or not, rather than an action that happened to this
        # file -- the gate declined `-count_packets` on every probe in the
        # system for the sake of making it conditional
        # (spec-within-stream-loss-notes.md's Decision log, 2026-08-28).
        #
        # The transparency line that used to stand alongside it is now
        # conditional on the source's measured pix_fmt (alpha_unsupported
        # below, converter.jobs.transparency_notes, issue #105); no AV1
        # decode path in this build surfaces an alpha aux item for an AVIF
        # source (it reports gbrp either way -- ALPHA_FREE_PIX_FMTS's own
        # comment), so an already-AVIF source correctly suppresses the note.
        notes=("AVIF holds a single frame",),
    ),
    explicit_streams=False,
    partial_mapping=True,
    alpha_unsupported=True,
    rules={
        "video": StreamRule(
            copy_mask=frozenset({"av1"}),
            accept_options=flags("-c:v copy"),
            fallback_options=flags("-c:v libaom-av1 -crf:v 30 -still-picture 1"),
            fallback_name="av1",
            stream_limit=1,
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags("-map 0:v:0 -c:v libaom-av1 -crf 30 -still-picture 1"),
        notes=(
            "transparency is not carried by AVIF",
            "AVIF holds a single frame",
            "non-video streams, and any video stream beyond the first, are not carried into AVIF",
        ),
    ),
)

#: Browser-playable MP4 (`docs/specs/archive/spec-web-target.md`, roadmap phase 13). Where
#: ``mp4`` asks "can MP4 hold this?", ``web`` asks "will a plain <video> play
#: this?", so its copy masks are far narrower than MP4's and it never remuxes
#: blind: the source is probed first and the engine's selective rung is the
#: first attempt. Text subtitles are not mapped into the MP4 at all: the
#: ``subtitle`` rule's sidecar writes each as a WebVTT file beside it in a
#: separate step (``docs/specs/archive/spec-subtitle-sidecars.md``).
WEB = Profile(
    label="Web",
    name="web",
    description=(
        "Video for web browsers: copies 8-bit h264 and aac/mp3, re-encodes the rest to h264/aac"
    ),
    target_suffix=".mp4",
    muxer="mp4",
    container_options=FASTSTART,
    # No blind remux: MP4 legally holds HEVC, AC-3 and 10-bit H.264, so a remux
    # would succeed and report a file no browser plays.
    cheap_attempt=None,
    # False on purpose: True would make the selective rung vanish for a plan that
    # gives nothing up, sending every fully copyable source to the last resort.
    explicit_streams=False,
    # There is no cheap attempt whose mapping could be partial; the selective
    # rung's drops are verified through probe_first instead.
    partial_mapping=False,
    probe_first=True,
    rules={
        "video": StreamRule(
            # Codec alone cannot tell a playable H.264 from High 10 / 4:2:2.
            copy_mask=frozenset({"h264"}),
            copy_pix_fmts=frozenset({"yuv420p", "yuvj420p"}),
            pix_fmt_reason="browsers only play 8-bit 4:2:0 video",
            accept_options=flags("-c:v:{n} copy"),
            # CRF 18 matches mp4; veryfast is ~1.9x faster than medium at equal
            # or smaller size, which keeps a Raspberry Pi 4 usable.
            fallback_options=flags(
                "-c:v:{n} libx264 -crf:v:{n} 18 -preset:v:{n} veryfast -pix_fmt:v:{n} yuv420p"
            ),
            fallback_name="h264",
        ),
        "audio": StreamRule(
            copy_mask=frozenset({"aac", "mp3"}),
            accept_options=flags("-c:a:{n} copy"),
            fallback_options=flags("-c:a:{n} aac -b:a:{n} 192k"),
            fallback_name="aac",
        ),
        "subtitle": StreamRule(
            copy_mask=frozenset(),
            # Unreachable -- the empty mask never accepts -- but the registry's
            # placeholder test requires every rule's options to carry "{n}".
            accept_options=flags("-c:s:{n} copy"),
            # No browser shows an in-band mov_text track in a plain <video>, so
            # a text subtitle never goes into the MP4: it becomes a WebVTT file
            # beside it, loaded through <track> (docs/prior-art.md, "Subtitle
            # sidecars for browsers"). Only ASS/SSA earn a styling note;
            # SubRip/mov_text lose <font color> only when it is present, which
            # neither the probe nor stderr may tell (spec Decision log).
            sidecar=Sidecar(
                codecs=TEXT_SUBTITLE_CODECS,
                options=flags("-c:s webvtt"),
                muxer="webvtt",
                suffix=".vtt",
                styling_codecs=frozenset({"ass", "ssa"}),
                styling_reason="styling and positioning are not carried by WebVTT",
            ),
            # What the sidecar cannot take: a bitmap stream WebVTT cannot hold.
            drop_reason="bitmap subtitles cannot be written as WebVTT",
        ),
        # Without this rule an MJPEG cover would match the video rule and be
        # re-encoded into a second H.264 stream. A browser ignores the picture,
        # so keeping it costs nothing; no copy_pix_fmts because its pixel format
        # does not affect playback.
        "attached_pic": StreamRule(
            copy_mask=frozenset({"mjpeg", "png"}),
            accept_options=flags("-c:v:{n} copy"),
            drop_reason="only mjpeg and png cover art can be stored in MP4",
        ),
    },
    last_resort=Attempt(
        label="re-encode",
        options=flags(
            "-map 0:v:0? -map 0:a? "
            "-c:v libx264 -crf 18 -preset veryfast -pix_fmt yuv420p "
            "-c:a aac -b:a 192k"
        ),
        notes=(
            (
                "re-encoded to h264/aac (lossy); bitmap subtitles, cover art and extra video "
                "streams dropped"
            ),
            "10-bit or HDR sources are reduced to 8-bit yuv420p so browsers can play them",
        ),
    ),
)

#: Keep the declarations available before the name lookup collapses duplicates.
_DECLARED_PROFILES: tuple[Profile, ...] = (
    MP4,
    WEB,
    WAV,
    MKV,
    MOV,
    MP3,
    FLAC,
    WEBM,
    M4A,
    OGG,
    OPUS,
    PNG,
    JPG,
    TIFF,
    BMP,
    GIF,
    WEBP,
    AVIF,
)

#: Target name -> profile. Built from each profile's own ``name`` rather than
#: repeating it as a literal key, so the two can never drift apart.
PROFILES: dict[str, Profile] = {profile.name: profile for profile in _DECLARED_PROFILES}

#: The curated set of suffixes discovery walks (`docs/design/source-selection.md`):
#: a file is a candidate only if its suffix is in this set, never discovered from
#: what ffmpeg happens to accept. Phase 2 seeds it with exactly what the old
#: ``video``/``audio`` sub-commands read (``.mkv``, ``.opus``) plus each shipped
#: profile's own target suffix (``.mp4``, ``.wav``) -- the latter is what lets a
#: source that already carries the target suffix take part in selection at all
#: (the self-write and existing-output-skip cases `source-selection.md` and this
#: phase's QA gate both need). Phase 3 (issue #20, `spec-audio-formats.md`) widens
#: it three ways: the audio containers people actually have that were not yet
#: readable as a source, the video containers a "rip the audio" run needs, and the
#: remaining audio target suffixes (``.mp3``, ``.m4a``, ``.flac``, ``.ogg``) so the
#: profiles this milestone still adds already have their own suffix covered when
#: they land -- `.opus` and `.wav` are covered already. Phase 4 (issue #26,
#: `spec-video-formats.md`) widens it once more with the video containers no
#: earlier phase added, ahead of the `mkv`/`webm`/`mov` profiles that milestone
#: still adds. Phase 5 (issue #33, `spec-image-formats.md`) widens it once more
#: with the image containers the seven image profiles that milestone still adds
#: will need, ahead of those profiles landing. None of them re-adds a suffix this
#: set already holds.
SOURCE_SUFFIXES: frozenset[str] = frozenset(
    {
        # phase 2: old sub-commands plus the two shipped profiles' own suffixes
        ".mkv",
        ".mp4",
        ".opus",
        ".wav",
        # phase 3: audio containers people actually have
        ".aac",
        ".m4b",
        ".wma",
        ".aiff",
        ".aif",
        ".ape",
        ".wv",
        ".caf",
        # phase 3: video containers a "rip the audio" run needs
        ".mov",
        ".avi",
        ".webm",
        ".m4v",
        ".wmv",
        ".flv",
        # phase 3: the remaining audio target suffixes, ahead of their profiles
        ".mp3",
        ".m4a",
        ".flac",
        ".ogg",
        # phase 4: video containers no earlier phase added
        ".mpg",
        ".mpeg",
        ".ts",
        ".m2ts",
        ".mts",
        ".vob",
        ".ogv",
        ".3gp",
        # phase 5: image containers ahead of the seven image profiles
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".avif",
        ".gif",
        ".tif",
        ".tiff",
        ".bmp",
        ".ppm",
        ".pgm",
        ".tga",
    }
)


def resolve_target(target: str) -> Profile:
    """Look up *target* in ``PROFILES``, accepting a name or a dotted suffix.

    ``mp4``, ``MP4`` and ``.mp4`` all resolve to the same profile (Prior
    decisions, ``spec-target-driven-cli.md``). An unknown target is a usage
    error, not a conversion failure -- the same shape as ``--jobs`` being out
    of range -- so it is raised as a plain ``ValueError`` for ``cli.py`` to
    turn into its exit-2 ``UsageError``, with a message that lists every
    target actually available rather than just naming the typo.
    """
    name = target.lower().removeprefix(".")
    try:
        return PROFILES[name]
    except KeyError:
        available = ", ".join(sorted(PROFILES))
        raise ValueError(f"unknown target {target!r}; available targets: {available}") from None
