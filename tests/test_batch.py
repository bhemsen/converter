"""Tests for batch behaviour: the failures the old scripts swallowed."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from tqdm import tqdm

from converter import batch, ffmpegtool, jobs, report
from converter.batch import Outcome, Result, Task, convert_one, run_batch, summarise
from converter.ffmpegtool import CommandResult, ProbeError, Stream, Tools
from converter.paths import partial_for
from converter.profiles import (
    AVIF,
    BMP,
    FLAC,
    GIF,
    JPG,
    MKV,
    MOV,
    MP3,
    MP4,
    PNG,
    TIFF,
    WAV,
    WEB,
    WEBM,
    WEBP,
    Attempt,
    Profile,
    Sidecar,
    StreamRule,
    flags,
)

TOOLS = Tools(ffmpeg="ffmpeg", ffprobe="ffprobe")


def exhaustive_profile() -> Profile:
    """A profile whose cheap attempt maps everything its source can carry.

    No shipped profile is exhaustive -- MP4's ``?``-selectors and WAV's single
    index are both partial by construction -- so the half of the narrowed
    happy-path rule that keeps an exhaustive cheap attempt probe-free needs a
    profile of its own before it can be asserted at all.
    """
    return Profile(
        label="EXH",
        name="exh",
        description="a test double, not a shipped format",
        target_suffix=".exh",
        muxer="mp4",
        container_options=(),
        cheap_attempt=Attempt(label="copy-all", options=flags("-c copy")),
        explicit_streams=False,
        partial_mapping=False,
        rules={"video": StreamRule(frozenset({"h264"}), flags("-c:v copy"))},
    )


def picture_carrying_profile() -> Profile:
    """A profile shaped like the audio targets spec-stream-disposition.md
    amends (mp3, m4a, flac): an audio rule plus an ``attached_pic`` one, so the
    full `batch.convert_one` path can be proven end-to-end without waiting on
    a shipped profile to gain the rule (issue #87, a sibling of this one).
    """
    return Profile(
        label="PICT",
        name="pict",
        description="a test double, not a shipped format",
        target_suffix=".pict",
        muxer="mp4",
        container_options=(),
        cheap_attempt=Attempt(
            label="remux", options=flags("-map 0:a? -map 0:disp:attached_pic? -c copy")
        ),
        explicit_streams=False,
        partial_mapping=True,
        rules={
            "audio": StreamRule(frozenset({"aac"}), flags("-c:a copy"), stream_limit=1),
            "attached_pic": StreamRule(frozenset({"png", "mjpeg"}), flags("-c:v:{n} copy")),
        },
    )


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    """Replace ffmpeg with a scripted stand-in and record every invocation."""

    class Fake:
        def __init__(self):
            self.calls: list[list[str]] = []
            self.exit_codes: list[int] = [0]
            self.streams: list[Stream] = []
            #: What a probe of the *written file* reports, as opposed to
            #: ``streams`` (the source). Empty by default: the muxer kept
            #: nothing the mapping did not ask for, so every predicted drop
            #: stands. A profile whose container puts a stream back (MOV's
            #: regenerated timecode track, issue #66) sets this instead.
            self.output_streams: list[Stream] = []
            self.probe_error: str | None = None
            self.creates_output = True
            self.written: set[Path] = set()

        def run(self, argv, **_kwargs):
            argv = list(argv)
            self.calls.append(argv)
            code = self.exit_codes[min(len(self.calls) - 1, len(self.exit_codes) - 1)]
            if self.creates_output:
                Path(argv[-1]).write_bytes(b"partial")
                self.written.add(Path(argv[-1]))
            return CommandResult(tuple(argv), code, "", "boom" if code else "")

        def probe_streams(self, _tools, src):
            if self.probe_error is not None:
                raise ProbeError(self.probe_error)
            # Which file is being probed is the whole point of the
            # confirmation step, so the fake has to tell the two apart rather
            # than answering the same list for both.
            return self.output_streams if Path(src) in self.written else self.streams

    fake = Fake()
    monkeypatch.setattr(batch.ffmpegtool, "run", fake.run)
    monkeypatch.setattr(batch.ffmpegtool, "probe_streams", fake.probe_streams)
    return fake


def make_task(tmp_path: Path, name: str = "clip") -> Task:
    src = tmp_path / f"{name}.mkv"
    src.write_bytes(b"data")
    return Task(src, tmp_path / "out" / f"{name}.mp4")


def spy_on_probe(
    monkeypatch,
    streams: list[Stream],
    output_streams: list[Stream] | None = None,
    task: Task | None = None,
) -> list[Path]:
    """Replace probe_streams on the module and record what it was asked about.

    Patching the module attribute matters: rebinding the attribute on the fake
    object would leave the already-installed reference untouched, and the spy
    would silently never be called.

    Source and output are told apart by *path*, the same way the `fake_ffmpeg`
    fixture does it, so a test cannot pass on the strength of the order the two
    probes happen to run in. The output probe targets the *partial* file, not
    `task.dst` -- the rename into place only happens after it
    (`docs/specs/archive/spec-abort-safe-writes.md`). Pass `task` to answer differently
    for the output; passing `output_streams` without it is refused rather than
    silently ignored, so a test cannot look like it exercises the output probe
    while in fact answering the source list twice.
    """
    if output_streams is not None and task is None:
        raise TypeError("output_streams needs task, to tell the output path apart")
    seen: list[Path] = []

    def probe(_tools, src):
        seen.append(src)
        if task is not None and Path(src) == partial_for(task.dst):
            return list(output_streams or [])
        return list(streams)

    monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)
    return seen


class TestConvertOne:
    def test_success_reports_the_attempt_that_worked(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "remux"
        assert len(fake_ffmpeg.calls) == 1
        # Every attempt writes the partial, never the final path directly
        # (docs/specs/archive/spec-abort-safe-writes.md): the rename is what makes it
        # appear, and nothing is left beside it once that has happened.
        assert task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_existing_output_is_skipped_by_default(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        task.dst.write_bytes(b"already there")

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.SKIPPED
        assert fake_ffmpeg.calls == []
        assert task.dst.read_bytes() == b"already there"

    def test_overwrite_replaces_an_existing_output(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        task.dst.write_bytes(b"already there")

        result = convert_one(MP4, task, TOOLS, overwrite=True)

        assert result.outcome is Outcome.CONVERTED
        assert len(fake_ffmpeg.calls) == 1

    def test_failed_remux_climbs_the_fallback_ladder(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "audio", "pcm_s16le")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "selective"
        assert len(fake_ffmpeg.calls) == 2
        assert any("pcm_s16le" in note for note in result.notes)

    def test_flac_from_a_pcm_source_reaches_the_selective_rung_not_failed(
        self, tmp_path, fake_ffmpeg
    ):
        """Guard rail for issue #23: `--to flac` over a PCM source (`tone.wav`
        in the milestone's QA gate) must climb to the selective rung's re-encode
        rather than exhaust the whole ladder into `Outcome.FAILED` -- verified
        against the real engine during the audio-formats spec's review
        (docs/specs/archive/spec-audio-formats.md's Decision log, 2026-08-25 entry: "a
        PCM stream yields `selective` then `re-encode`"). `mp3`/`flac`'s
        `last_resort` exists to rescue a *different* case -- a mask hit whose
        copy the muxer then refuses -- so a PCM source landing there instead of
        on `selective` would be the wrong rung succeeding for the wrong reason.
        """
        src = tmp_path / "clip.wav"
        src.write_bytes(b"data")
        task = Task(src, tmp_path / "out" / "clip.flac")
        task.dst.parent.mkdir(parents=True)
        # FLAC's cheap attempt is a blind "-c:a copy": a PCM stream cannot copy
        # into FLAC, so it fails and the ladder must be climbed.
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [Stream(0, "audio", "pcm_s16le")]

        result = convert_one(FLAC, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "selective"
        assert len(fake_ffmpeg.calls) == 2

    def test_probe_does_not_run_when_an_exhaustive_first_attempt_succeeds(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """An ffprobe round-trip per file would be pure waste on the happy path.

        The narrowed rule (`docs/constitution.md`): a cheap attempt whose mapping
        is exhaustive has nothing a probe could reveal, so it never pays for one.
        """
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        probes = spy_on_probe(monkeypatch, [])

        result = convert_one(exhaustive_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert probes == []

    def test_probe_does_run_once_the_first_attempt_fails(self, tmp_path, fake_ffmpeg, monkeypatch):
        """Counterpart to the test above: proves the spy would notice a probe."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        probes = spy_on_probe(monkeypatch, [Stream(0, "video", "h264")])

        convert_one(MP4, task, TOOLS, overwrite=False)

        assert probes == [task.src]

    def test_all_attempts_failing_is_reported_as_failure(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = [Stream(0, "video", "h264")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert "remux" in result.error
        assert "re-encode" in result.error

    def test_truncated_output_is_removed_after_failure(self, tmp_path, fake_ffmpeg):
        """Leaving a partial file behind would make the next run 'skip' it."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        # A stream MP4 has a rule for, so the whole ladder is climbed and
        # exhausted -- a genuine failure, not the unsupported outcome.
        fake_ffmpeg.streams = [Stream(0, "video", "h264")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert not task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_pre_existing_output_survives_a_failed_overwrite(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        task.dst.write_bytes(b"good older file")
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.creates_output = False

        convert_one(MP4, task, TOOLS, overwrite=True)

        assert task.dst.read_bytes() == b"good older file"
        assert not partial_for(task.dst).exists()

    def test_probe_failure_is_recorded_not_raised(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.probe_error = "unreadable"

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert "unreadable" in result.error

    def test_unexpected_exception_does_not_escape(self, tmp_path, monkeypatch):
        task = make_task(tmp_path)

        def explode(*_args, **_kwargs):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(batch.ffmpegtool, "run", explode)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert "kaboom" in result.error


class TestPartialCheapAttemptVerification:
    """The success-side probe: a silent drop must never read as a plain success.

    Every test here drives the *cheap-attempt-succeeds* path -- `exit_codes` stays
    at its default `[0]` -- rather than calling `.retries()` directly, because
    that path is the one that used to report `converted` with no note at all.
    """

    def test_a_dropped_attachment_is_named_on_a_successful_remux(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "h264"), Stream(1, "attachment", "ttf")],
            # MP4 really cannot hold a font attachment, so the output has none.
            output_streams=[Stream(0, "video", "h264")],
            task=task,
        )

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "remux"
        assert len(fake_ffmpeg.calls) == 1
        # One probe per file, plus the one the claim itself pays for: the source
        # says what was there, the output says what survived. Never one per rung.
        assert probes == [task.src, partial_for(task.dst)]
        assert result.notes == ("attachment stream 1 (ttf) dropped: not supported by MP4",)

    def test_a_dropped_surplus_audio_stream_is_named_on_a_successful_pcm_run(
        self, tmp_path, fake_ffmpeg
    ):
        src = tmp_path / "two-tone.opus"
        src.write_bytes(b"data")
        task = Task(src, tmp_path / "out" / "two-tone.wav")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "audio", "opus"), Stream(1, "audio", "opus")]
        # WAV really does hold one: the drop the mapping predicts is confirmed
        # by the written file rather than assumed from the mapping alone.
        fake_ffmpeg.output_streams = [Stream(0, "audio", "pcm_s16le")]

        result = convert_one(WAV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "pcm_s16le"
        assert len(fake_ffmpeg.calls) == 1
        assert result.notes == ("audio stream 1 (opus) dropped: WAV holds 1 audio stream",)

    def test_a_source_the_cheap_attempt_fully_maps_still_gets_no_note(self, tmp_path, fake_ffmpeg):
        """The probe is spent, but it must not invent a loss that did not happen."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "audio", "aac")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ()

    def test_a_codec_the_copy_mask_misses_is_not_reported_as_re_encoded(
        self, tmp_path, fake_ffmpeg
    ):
        """ffmpeg exited 0, so it copied the stream; claiming a re-encode that
        never ran would swap one dishonest report for another."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "video", "ffv1")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.notes == ()

    def test_an_unreadable_source_is_not_reported_as_a_plain_success(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.probe_error = "unreadable"

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ("could not verify which source streams were kept: unreadable",)

    @pytest.mark.parametrize(
        "failure",
        [ProbeError("output vanished"), OSError("output vanished")],
        ids=["ProbeError", "OSError"],
    )
    def test_a_probe_of_the_output_that_fails_leaves_the_prediction_standing(
        self, tmp_path, fake_ffmpeg, monkeypatch, failure
    ):
        """The confirmation is what can *remove* a note, so losing it must fall
        back to over-reporting, never to silence (``docs/constitution.md``).

        `OSError` as well: the probe is a spawn, and this one happens after
        ffmpeg already wrote a good file, so a failure to start it must not turn
        that conversion into a reported failure."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        def probe(_tools, src):
            if Path(src) == partial_for(task.dst):
                raise failure
            return [Stream(0, "video", "h264"), Stream(1, "attachment", "ttf")]

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == (
            "attachment stream 1 (ttf) dropped: not supported by MP4",
            "could not confirm this against the output: output vanished",
        )

    def test_a_source_probe_that_cannot_even_spawn_is_not_a_failed_conversion(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """Same argument one function up: the success-side source probe also runs
        after ffmpeg produced a good file, so an `OSError` there degrades the
        bookkeeping rather than the conversion."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        def probe(_tools, _src):
            raise OSError("ffprobe could not be started")

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == (
            "could not verify which source streams were kept: ffprobe could not be started",
        )

    def test_a_later_rung_is_not_verified_a_second_time(self, tmp_path, fake_ffmpeg, monkeypatch):
        """The selective rung was built from the stream list itself, so its own
        notes are already accurate and a second probe would buy nothing."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        probes = spy_on_probe(monkeypatch, [Stream(0, "video", "vp8")])

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.attempt == "selective"
        assert len(probes) == 1
        assert result.notes == ("video stream 0 (vp8) re-encoded to h264",)


#: The three targets that declare `alpha_unsupported`, paired with a codec
#: each one's copy mask accepts and its own target suffix.
ALPHA_UNSUPPORTED_TARGETS = [(JPG, "mjpeg", ".jpg"), (GIF, "gif", ".gif"), (AVIF, "av1", ".avif")]


class TestTransparencyNote:
    """`batch._verify_cheap_attempt`'s hook for `jobs.transparency_notes`
    (spec-within-stream-loss-notes.md, #105, Trap 1) -- exercised through the
    full `convert_one` path so the process-count claim is proven end to end,
    not just against the bare engine function (`test_argv.py`'s job)."""

    @pytest.mark.parametrize(
        "profile,codec,suffix", ALPHA_UNSUPPORTED_TARGETS, ids=["jpg", "gif", "avif"]
    )
    def test_alpha_source_fires_with_no_extra_probe(
        self, tmp_path, fake_ffmpeg, monkeypatch, profile, codec, suffix
    ):
        """The headline QA case: an alpha PNG succeeds the cheap attempt
        outright (nothing structurally dropped), so `verify_success` predicts
        nothing -- the transparency note must still fire on that early-return
        path, and the run must still cost exactly 1 ffmpeg + 1 ffprobe,
        unchanged from before this issue (Prior decisions' measured
        baseline: hooking the note into `verify_success` instead would send
        this exact case into a second, unnecessary probe)."""
        task = Task(tmp_path / "clip.png", tmp_path / "out" / f"clip{suffix}")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        probes = spy_on_probe(monkeypatch, [Stream(0, "video", codec, pix_fmt="rgba")])

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert len(fake_ffmpeg.calls) == 1
        assert probes == [task.src]
        assert any("may carry transparency" in note for note in result.notes)

    @pytest.mark.parametrize(
        "profile,codec,suffix", ALPHA_UNSUPPORTED_TARGETS, ids=["jpg", "gif", "avif"]
    )
    def test_opaque_source_fires_no_note(self, tmp_path, fake_ffmpeg, profile, codec, suffix):
        """The reported defect this issue fixes, proven end to end: an
        ordinary opaque `yuvj420p` source must not be told its transparency
        was not carried."""
        task = Task(tmp_path / "clip.png", tmp_path / "out" / f"clip{suffix}")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "video", codec, pix_fmt="yuvj420p")]

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert not any("may carry transparency" in note for note in result.notes)

    @pytest.mark.parametrize("profile", [PNG, TIFF, BMP, WEBP], ids=lambda p: p.name)
    def test_alpha_preserving_targets_never_fire(self, tmp_path, fake_ffmpeg, profile):
        """png/tiff/bmp/webp keep alpha and declare `alpha_unsupported=False`
        -- `webp` doubles as the copy-based-cheap-attempt guard, since its
        remux is a bare `-c copy`."""
        task = Task(tmp_path / "clip.png", tmp_path / "out" / f"clip{profile.target_suffix}")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "video", "png", pix_fmt="rgba")]

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ()

    def test_output_pix_fmt_is_never_consulted(self, tmp_path, fake_ffmpeg, monkeypatch):
        """The GIF false-negative case (Prior decisions, measured): an alpha
        PNG into GIF writes a file whose own `pix_fmt` reads `bgra` even
        though the channel is opaque, so an output-side comparison would get
        this exactly backwards. Nothing is structurally dropped here, so the
        run never even reaches the output probe -- the note fires from the
        source alone, and the deliberately misleading `output_streams` below
        is never read (`probes` proves it: only the source path appears)."""
        task = Task(tmp_path / "clip.png", tmp_path / "out" / "clip.gif")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "gif", pix_fmt="rgba")],
            output_streams=[Stream(0, "video", "gif", pix_fmt="bgra")],
            task=task,
        )

        result = convert_one(GIF, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert probes == [task.src]
        assert any("may carry transparency" in note for note in result.notes)

    def test_selective_rung_fires_end_to_end(self, tmp_path, fake_ffmpeg):
        """Mirrors the QA gate's actual `twovid-src.mkv` fixture (both
        streams written with `-c:v png`, neither matching JPG's `mjpeg` copy
        mask) through the whole `convert_one` path: the cheap attempt fails
        (a second video stream trips the image2 muxer), the failure-side
        probe builds the selective rung directly from the stream list, and
        that rung's own notes -- already complete -- carry the re-encode
        note, the drop note and the alpha note together, with no second
        probe (`probed` is already `True` by the time it wins, so
        `_verify_cheap_attempt` is never called for it)."""
        task = Task(tmp_path / "clip.mkv", tmp_path / "out" / "clip.jpg")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [
            Stream(0, "video", "png", pix_fmt="rgba"),
            Stream(1, "video", "h264", pix_fmt="yuv420p"),
        ]

        result = convert_one(JPG, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "selective"
        assert len(fake_ffmpeg.calls) == 2
        assert result.notes == (
            "video stream 0 (png) re-encoded to mjpeg",
            "video stream 1 (h264) dropped: JPG holds 1 video stream",
            "video stream 0 (png) may carry transparency, which JPG cannot hold",
        )

    def test_selective_rung_excludes_a_copied_stream_end_to_end(self, tmp_path, fake_ffmpeg):
        """The bug this review round found and fixed: a stream the selective
        rung copies verbatim (`mjpeg` matches JPG's own copy mask) cannot
        have lost anything, so the note must not fire for it -- only the
        drop note for the second, non-surviving stream stands."""
        task = Task(tmp_path / "clip.mkv", tmp_path / "out" / "clip.jpg")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [
            Stream(0, "video", "mjpeg", pix_fmt="rgba"),
            Stream(1, "video", "h264", pix_fmt="yuv420p"),
        ]

        result = convert_one(JPG, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "selective"
        assert result.notes == ("video stream 1 (h264) dropped: JPG holds 1 video stream",)

    def test_alpha_note_survives_the_confirm_against_output_path(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """Trap 1's *other* return path: every test above takes the early
        `if not predicted: return within` branch, since nothing else is
        structurally dropped there. Here an unmapped audio stream gives
        `verify_success` a real prediction, which routes through
        `_confirm_against_output` -- proving `within` is still carried on
        `return (*_confirm_against_output(...), *within)` and is not lost by
        the branch that adds a second probe."""
        task = Task(tmp_path / "clip.png", tmp_path / "out" / "clip.jpg")
        task.src.write_bytes(b"data")
        task.dst.parent.mkdir(parents=True)
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "mjpeg", pix_fmt="rgba"), Stream(1, "audio", "aac")],
            # The muxer put nothing extra back, so the predicted drop stands.
            output_streams=[],
            task=task,
        )

        result = convert_one(JPG, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert probes == [task.src, partial_for(task.dst)]
        # The cheap attempt's own static note ("the image was re-encoded")
        # leads, exactly as it always does; the confirmed drop note leads the
        # two dynamic notes, matching the order `jobs.retries` already uses.
        assert result.notes == (
            "the image was re-encoded",
            "audio stream 1 (aac) dropped: not supported by JPG",
            "video stream 0 (mjpeg) may carry transparency, which JPG cannot hold",
        )


class TestAttachedPictureVerification:
    """stream-decision.md's PIC node, exercised through the full
    `convert_one` path rather than `jobs` in isolation (issue #76): a carried
    picture must never read as a drop, and a real video stream still must."""

    def test_a_carried_picture_is_not_reported_as_dropped(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        picture = Stream(1, "video", "png", attached_pic=True)
        fake_ffmpeg.streams = [Stream(0, "audio", "aac"), picture]
        # The muxer wrote back exactly what the mapping asked for.
        fake_ffmpeg.output_streams = [Stream(0, "audio", "aac"), picture]

        result = convert_one(picture_carrying_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ()

    def test_a_real_video_stream_is_still_named_as_dropped(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "audio", "aac"), Stream(1, "video", "h264")]
        # The profile has no ``video`` rule, so the disposition-less video
        # stream really was left behind.
        fake_ffmpeg.output_streams = [Stream(0, "audio", "aac")]

        result = convert_one(picture_carrying_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ("video stream 1 (h264) dropped: not supported by PICT",)


class TestDropsAreConfirmedAgainstTheOutput:
    """Issue #66: a `-map` set says what ffmpeg was *asked* to carry, which is
    not the same as what the muxer wrote.

    Measured against ffmpeg 9.0: MP4 and MOV regenerate a `tmcd` timecode track
    from the source's metadata although no selector names it, while MKV and
    WebM really do leave it behind. Every test here drives the
    cheap-attempt-succeeds path through `convert_one`, so it exercises the
    success-side verification rather than `jobs.confirm_drops` in isolation.

    MKV's and WebM's cheap-attempt standing note that used to sit alongside
    this per-stream note is retired (issue #67) -- the tuples below are
    pinned directly rather than built from `profile.cheap_attempt.notes`, so
    a standing note re-added to either profile by mistake would fail this
    test rather than being silently absorbed by it.
    """

    #: What ffprobe reports for a `tmcd` stream: a data stream whose codec name
    #: is absent on both sides, which is what lets the confirmation match a
    #: regenerated timecode to its source without ever matching indices.
    TIMECODE = Stream(2, "data", "")

    def _task(self, tmp_path: Path, suffix: str) -> Task:
        src = tmp_path / "tcsrc.mp4"
        src.write_bytes(b"data")
        task = Task(src, tmp_path / "out" / f"tcsrc.{suffix}")
        task.dst.parent.mkdir(parents=True)
        return task

    @pytest.mark.parametrize("profile", [MP4, MOV], ids=lambda profile: profile.label)
    def test_a_timecode_stream_the_muxer_puts_back_is_not_reported_as_dropped(
        self, tmp_path, fake_ffmpeg, profile
    ):
        task = self._task(tmp_path, profile.target_suffix.lstrip("."))
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "audio", "aac"), self.TIMECODE]
        fake_ffmpeg.output_streams = list(fake_ffmpeg.streams)

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ()

    @pytest.mark.parametrize("profile", [MKV, WEBM], ids=lambda profile: profile.label)
    def test_a_timecode_stream_the_muxer_really_drops_is_still_named(
        self, tmp_path, fake_ffmpeg, profile
    ):
        task = self._task(tmp_path, profile.target_suffix.lstrip("."))
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "audio", "aac"), self.TIMECODE]
        fake_ffmpeg.output_streams = [Stream(0, "video", "h264"), Stream(1, "audio", "aac")]

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.notes == (
            f"data stream 2 (unknown) dropped: not supported by {profile.label}",
        )

    @pytest.mark.parametrize(
        ("profile", "video_codec", "audio_codec"),
        [(MKV, "h264", "aac"), (WEBM, "vp9", "opus")],
        ids=lambda value: value.label if isinstance(value, Profile) else value,
    )
    def test_a_source_with_nothing_to_lose_reports_nothing_end_to_end(
        self, tmp_path, fake_ffmpeg, profile, video_codec, audio_codec
    ):
        """Acceptance, issue #67 -- the change a user notices first, proved
        through the same `convert_one`/`fake_ffmpeg` harness the rest of this
        class uses, not just `jobs.verify_success` in isolation. No data or
        timecode stream at all, so the retired standing note's absence is the
        only thing that could still print something here. Each profile's own
        copy-mask codecs, matching the sibling `test_argv.py` tests -- vp9/opus
        is what a real WebM cheap attempt would actually copy, not an
        arbitrary stand-in."""
        task = self._task(tmp_path, profile.target_suffix.lstrip("."))
        fake_ffmpeg.streams = [
            Stream(0, "video", video_codec),
            Stream(1, "audio", audio_codec),
        ]
        fake_ffmpeg.output_streams = list(fake_ffmpeg.streams)

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ()

    def test_an_ambiguous_surplus_forgives_nothing(self, tmp_path, fake_ffmpeg):
        """Two streams the probe cannot tell apart are predicted dropped and one
        comes back. Which one survived is unknowable, so both keep their note --
        guessing would claim a loss that did not happen *and* hide one that
        did."""
        task = self._task(tmp_path, "mp4")
        fake_ffmpeg.streams = [
            Stream(0, "video", "h264", "avc1"),
            Stream(1, "data", "", "tmcd"),
            Stream(2, "data", "", "tmcd"),
        ]
        fake_ffmpeg.output_streams = [
            Stream(0, "video", "h264", "avc1"),
            Stream(1, "data", "", "tmcd"),
        ]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.notes == (
            "data stream 1 (unknown) dropped: not supported by MP4",
            "data stream 2 (unknown) dropped: not supported by MP4",
        )

    @pytest.mark.parametrize("profile", [MP4, MOV], ids=lambda profile: profile.label)
    def test_a_metadata_track_is_not_hidden_behind_the_timecode_that_survived(
        self, tmp_path, fake_ffmpeg, profile
    ):
        """The iPhone `.mov` shape review measured: an Apple `mebx` metadata
        track and a `tmcd` beside it, neither reporting a codec name. Only the
        timecode comes back, at a *different index*. The container tag is what
        keeps the engine from forgiving the metadata track and reporting the
        survivor in its place."""
        task = self._task(tmp_path, profile.target_suffix.lstrip("."))
        fake_ffmpeg.streams = [
            Stream(0, "video", "h264", "avc1"),
            Stream(1, "audio", "aac", "mp4a"),
            Stream(2, "data", "", "mebx"),
            Stream(3, "data", "", "tmcd"),
        ]
        fake_ffmpeg.output_streams = [
            Stream(0, "video", "h264", "avc1"),
            Stream(1, "audio", "aac", "mp4a"),
            Stream(2, "data", "", "tmcd"),
        ]

        result = convert_one(profile, task, TOOLS, overwrite=False)

        assert result.notes == (
            f"data stream 2 (unknown) dropped: not supported by {profile.label}",
        )

    def test_a_real_drop_is_not_forgiven_by_the_re_encode_that_replaced_it(
        self, tmp_path, fake_ffmpeg
    ):
        """The second regression review caught: WAV's cheap attempt re-encodes,
        so its `pcm_s16le` output stream reads as a surplus under the source's
        own `pcm_s16le` key and forgave a track that really was lost. An
        ordinary camera/pro-video MOV carrying one compressed and one PCM track
        reaches this, so it is not a corner case."""
        src = tmp_path / "two-track.mov"
        src.write_bytes(b"data")
        task = Task(src, tmp_path / "out" / "two-track.wav")
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = [Stream(0, "audio", "aac"), Stream(1, "audio", "pcm_s16le")]
        fake_ffmpeg.output_streams = [Stream(0, "audio", "pcm_s16le")]

        result = convert_one(WAV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ("audio stream 1 (pcm_s16le) dropped: WAV holds 1 audio stream",)

    def test_a_real_drop_is_not_forgiven_by_a_stream_the_muxer_synthesised(
        self, tmp_path, fake_ffmpeg
    ):
        """The regression the first review of this fix caught: a `gpmd`/ANC
        telemetry stream really lost, and a `tmcd` the muxer put back. Matching
        on stream type alone reported a clean success while a stream was gone --
        the direction `docs/constitution.md` forbids outright."""
        task = self._task(tmp_path, "mov")
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "data", "bin_data")]
        fake_ffmpeg.output_streams = [Stream(0, "video", "h264"), Stream(1, "data", "")]

        result = convert_one(MOV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == ("data stream 1 (bin_data) dropped: not supported by MOV",)

    def test_the_output_is_probed_only_when_a_loss_is_about_to_be_claimed(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """The confirmation's whole cost argument: a conversion that lost
        nothing still spends the single probe it spent before."""
        task = self._task(tmp_path, "mp4")
        probes = spy_on_probe(monkeypatch, [Stream(0, "video", "h264"), Stream(1, "audio", "aac")])

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.notes == ()
        assert probes == [task.src]


class TestUnsupportedOutcome:
    """The `unsupported` outcome (docs/specs/archive/spec-target-driven-cli.md): a
    source that carries no stream of any type the target profile has a rule
    for at all, distinct from a stream a rule drops or fails to re-encode.
    """

    def _video_only_task(self, tmp_path: Path) -> Task:
        src = tmp_path / "clip.mkv"
        src.write_bytes(b"data")
        return Task(src, tmp_path / "out" / "clip.wav")

    def test_a_video_only_source_under_a_wav_target_is_unsupported(self, tmp_path, fake_ffmpeg):
        """The mixed-tree case the outcome exists for: WAV has no rule for a
        video stream, so a video-only source can never climb its ladder."""
        task = self._video_only_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = [Stream(0, "video", "h264")]

        result = convert_one(WAV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.UNSUPPORTED
        assert result.notes == ("video stream 0 (h264) dropped: not supported by WAV",)

    def test_unsupported_does_not_climb_the_rest_of_the_ladder(self, tmp_path, fake_ffmpeg):
        """Only the cheap attempt and one probe are spent. WAV declares no
        last-resort rung at all, so a video-only source proves nothing here --
        MP4 does declare one, and an attachment-only source would let it
        *succeed* if the short-circuit did not stop the ladder first."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]  # the last-resort rung would succeed if it ran
        fake_ffmpeg.streams = [Stream(0, "attachment", "ttf")]

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.UNSUPPORTED
        assert len(fake_ffmpeg.calls) == 1

    def test_unsupported_output_is_removed_like_a_failure(self, tmp_path, fake_ffmpeg):
        task = self._video_only_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = [Stream(0, "video", "h264")]

        convert_one(WAV, task, TOOLS, overwrite=False)

        assert not task.dst.exists()

    def test_a_re_run_over_the_same_unsupported_source_reports_the_same_outcome(
        self, tmp_path, fake_ffmpeg
    ):
        """The idempotent-re-run criterion (docs/vision.md): the outcome exists
        precisely so a second run does not turn this into a permanent failure."""
        task = self._video_only_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = [Stream(0, "video", "h264")]

        first = summarise([convert_one(WAV, task, TOOLS, overwrite=False)])
        second = summarise([convert_one(WAV, task, TOOLS, overwrite=False)])

        assert (first.unsupported, first.exit_code) == (1, 0)
        assert (second.unsupported, second.exit_code) == (1, 0)

    def test_a_stream_the_profile_has_a_rule_for_is_a_genuine_failure(self, tmp_path, fake_ffmpeg):
        """The distinction that matters: a stream the profile declares a rule
        for is never unsupported, even when every attempt still fails -- or a
        corrupt file would be quietly relabelled (spec-target-driven-cli.md)."""
        task = self._video_only_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = [Stream(0, "audio", "opus")]

        result = convert_one(WAV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED

    def test_summarise_counts_unsupported_and_it_does_not_set_the_exit_code(self):
        summary = summarise(
            [
                Result(Task(Path("video.mkv"), Path("video.wav")), Outcome.UNSUPPORTED),
                Result(Task(Path("clip.mkv"), Path("clip.mp4")), Outcome.CONVERTED),
            ]
        )

        assert (summary.converted, summary.unsupported, summary.failed) == (1, 1, 0)
        assert summary.total == 2
        assert summary.exit_code == 0

    def test_a_probe_that_finds_no_streams_at_all_stays_a_genuine_failure(
        self, tmp_path, fake_ffmpeg
    ):
        """A probe that succeeds but reports zero streams is what a corrupt or
        truncated source looks like -- not evidence the format holds nothing
        usable -- so it must not be quietly relabelled `unsupported` with no
        notes and no error text (docs/specs/archive/spec-target-driven-cli.md)."""
        task = self._video_only_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]
        fake_ffmpeg.streams = []

        result = convert_one(WAV, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert "boom" in result.error


class TestRunBatch:
    def test_creates_output_directories_once_in_the_parent(self, tmp_path, fake_ffmpeg):
        """Every worker used to run 'if not exists: makedirs()' itself, so they
        raced and the losers died with FileExistsError."""
        tasks = [make_task(tmp_path, f"clip{i}") for i in range(5)]

        results = run_batch(MP4, tasks, TOOLS, jobs=4, progress=False)

        assert (tmp_path / "out").is_dir()
        assert all(r.outcome is Outcome.CONVERTED for r in results)

    def test_nested_output_directories_are_created(self, tmp_path, fake_ffmpeg):
        src = tmp_path / "a" / "b" / "clip.mkv"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"data")
        task = Task(src, tmp_path / "out" / "a" / "b" / "clip.mp4")

        results = run_batch(MP4, [task], TOOLS, progress=False)

        assert results[0].outcome is Outcome.CONVERTED
        assert task.dst.parent.is_dir()

    def test_returns_one_result_per_task(self, tmp_path, fake_ffmpeg):
        tasks = [make_task(tmp_path, f"clip{i}") for i in range(7)]

        results = run_batch(WAV, tasks, TOOLS, jobs=3, progress=False)

        assert len(results) == len(tasks)
        assert {r.task.src for r in results} == {t.src for t in tasks}

    def test_empty_task_list_is_harmless(self, tmp_path, fake_ffmpeg):
        assert run_batch(MP4, [], TOOLS, progress=False) == []

    def test_interrupt_drops_work_that_has_not_started(self, tmp_path, monkeypatch):
        """Ctrl+C used to be noticed only after every queued file had converted:
        ThreadPoolExecutor's context manager shuts down with wait=True and no
        cancellation, so the whole batch drained before the interrupt surfaced.

        Asserted as an exact count, not as "fewer than all".  Cancelling the
        futures alone left this timing-dependent -- the single worker can drain
        the queue before the main thread ever consumes the future carrying the
        interrupt -- so the loose bound passed on Windows while the same batch
        ran to completion on Linux.  With one worker and the interrupt on the
        third file, exactly three conversions may ever start.
        """
        tasks = [make_task(tmp_path, f"clip{i:02d}") for i in range(12)]
        calls: list[list[str]] = []

        def run(argv, **_kwargs):
            calls.append(list(argv))
            if len(calls) == 3:
                raise KeyboardInterrupt
            return CommandResult(tuple(argv), 0, "", "")

        monkeypatch.setattr(batch.ffmpegtool, "run", run)

        with pytest.raises(KeyboardInterrupt):
            run_batch(MP4, tasks, TOOLS, jobs=1, progress=False)

        assert len(calls) == 3


class TestOnResult:
    """Issue #139: `run_batch`'s callback seam. `batch` itself prints nothing
    any more -- `_report` is gone -- so every per-file output decision, text,
    JSON or none at all, is made by whoever passes `on_result` in.
    """

    def test_called_once_per_result_from_the_main_thread(self, tmp_path, fake_ffmpeg):
        tasks = [make_task(tmp_path, f"clip{i}") for i in range(4)]
        seen_from: set[int] = set()
        reported: list[Result] = []

        def on_result(result: Result) -> None:
            seen_from.add(threading.get_ident())
            reported.append(result)

        results = run_batch(MP4, tasks, TOOLS, jobs=2, progress=False, on_result=on_result)

        assert reported == results
        assert len(reported) == len(tasks)
        assert seen_from == {threading.get_ident()}

    def test_called_for_a_staging_failure(self, tmp_path, fake_ffmpeg, monkeypatch):
        """A directory that can never be created (a stand-in for Windows'
        MAX_PATH) is reported through `on_result` exactly like any ladder
        result -- the callback contract does not stop at the pool boundary.
        """
        tasks = [make_task(tmp_path, "clip")]

        def boom(_path: Path) -> None:
            raise OSError("path too long")

        monkeypatch.setattr(batch, "ensure_directory", boom)
        reported: list[Result] = []

        results = run_batch(MP4, tasks, TOOLS, progress=False, on_result=reported.append)

        assert len(results) == 1
        assert results[0].outcome is Outcome.FAILED
        assert reported == results

    def test_none_prints_nothing_per_file(self, tmp_path, fake_ffmpeg, capsys, monkeypatch):
        """The default: `on_result=None` must not fall back to any built-in
        prose -- that would be `batch` re-growing the `_report` it lost.
        """
        tasks = [make_task(tmp_path, "clip")]

        def boom(_path: Path) -> None:
            raise OSError("path too long")

        monkeypatch.setattr(batch, "ensure_directory", boom)

        results = run_batch(MP4, tasks, TOOLS, progress=False)

        assert results[0].outcome is Outcome.FAILED
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""


class TestLossySourceAdvisory:
    """Issue #88, `docs/specs/archive/spec-lossy-source-notes.md`: the advisory that
    fires when a lossy source reaches FLAC's selective (failure-side) rung --
    "your FLAC came from a 128 kbit/s MP3." Scoped to `jobs.retries` /
    `convert_one` behaviour; profile definitions and `test_argv.py` are #77's
    concurrent territory and stay untouched.
    """

    def test_lossy_source_into_flac_names_index_and_codec(self):
        """The motivating case: an MP3 fails FLAC's `-c:a copy` cheap attempt,
        lands on the selective rung, and today (pre-#88) that rung carries no
        note at all -- verified unaffected for `test_argv.py`'s own pinned
        cases, none of which name a lossy codec.
        """
        streams = [Stream(0, "audio", "mp3")]

        selective = jobs.retries(FLAC, streams)[0]

        assert selective.options == ("-map", "0:0", "-c:a", "flac")
        assert selective.notes == (
            "audio stream 0 (mp3) was already lossy before this file reached "
            "FLAC; FLAC cannot restore what mp3 discarded",
        )

    def test_lossless_alac_into_flac_carries_no_advisory(self):
        """The negative that actually exercises the guard (spec Verification):
        ALAC fails FLAC's `-c:a copy` cheap attempt exactly like an MP3 does and
        reaches the identical selective rung, so only `LOSSY_CODECS` membership
        -- not merely "reached the rung" -- decides whether the advisory fires.
        """
        streams = [Stream(0, "audio", "alac")]

        selective = jobs.retries(FLAC, streams)[0]

        assert selective.notes == ()

    def test_flac_into_flac_is_a_rung_1_control_and_never_reaches_the_rung(self):
        """flac-into-flac copies and wins at rung 1 (`first_attempt`); it never
        reaches the selective rung the advisory lives on, so it is kept only as
        the control the spec's Verification section names, proving nothing
        about the guard on its own.

        Issue #78, docs/specs/archive/spec-stream-disposition.md: rung 1's standing
        note is retired -- `jobs.verify_success` already names any drop this
        note used to describe, per stream. This control now asserts the
        rung carries no notes of its own at all, still proving nothing about
        the advisory (which lives on the selective rung, never reached here).
        """
        assert jobs.first_attempt(FLAC).notes == ()

    def test_lossy_source_into_a_lossy_target_keeps_the_ordinary_note_only(self):
        """Lossy-to-lossy is out of scope by decision: the engine's own
        re-encode note is the honest report there, and the advisory -- scoped
        to `flac` alone -- must not add a second line.
        """
        streams = [Stream(0, "audio", "opus")]

        selective = jobs.retries(MP3, streams)[0]

        assert selective.notes == ("audio stream 0 (opus) re-encoded to mp3",)

    def test_wav_selective_rung_stays_skipped_trap_1(self):
        """Trap 1, named first in the issue: folding the advisory *inside*
        `_build_selective`'s plan would give its notes list a non-empty entry
        for a lossy source and defeat
        ``if profile.explicit_streams and not notes: return None`` --
        resurrecting the rung WAV's `explicit_streams=True` deliberately skips
        today. Appending the advisory only in `retries`, after that check has
        already run, keeps this `[]` exactly as it was before #88.
        """
        assert jobs.retries(WAV, [Stream(0, "audio", "mp3")]) == []

    @pytest.mark.parametrize("profile", [PNG, TIFF, BMP], ids=lambda p: p.name)
    def test_the_other_lossless_targets_stay_silent(self, profile):
        """The accepted inconsistency (spec Prior decisions, resolved at the
        gate): only `flac` carries the advisory. The rung is called directly
        here -- a lone *single-frame* video stream succeeds at rung 1 in a real
        run, so that shape never reaches this rung on its own. `Stream` carries
        no frame count, so the fixture's `mjpeg` stands for both readings: a
        still, which succeeds at rung 1, and Motion JPEG, which fails rung 1
        *and* this rung and wins on `last_resort` (`converter/profiles.py`'s
        image2 comment). The shape that reaches this rung and **succeeds** is
        the next test's; this one pins the silence per profile so a change
        scoped too widely to `jobs.py` cannot start naming any of the other
        four.
        """
        streams = [Stream(0, "video", "mjpeg")]

        selective = jobs.retries(profile, streams)[0]

        assert selective.notes == ()

    @pytest.mark.parametrize("profile", [PNG, TIFF, BMP], ids=lambda p: p.name)
    def test_the_reachable_selective_rung_stays_silent(self, profile):
        """The same silence on the shape that genuinely reaches the rung.

        Confining the advisory to `flac` is a scope decision, not a structural
        necessity (issue #111): the image2 muxer behind these three refuses a
        second video stream, so a source carrying two single-frame video
        streams fails their cheap attempt and *succeeds* here. Measured with
        ffmpeg 9.0 on such a source -- the cheap attempt's argv exits -22 with
        "Cannot write more than one file with the same name", the rung below
        exits 0 -- which the stubbed suite cannot establish, so only the engine
        half is pinned here.

        Asserting the drop note rather than just an empty tuple is what makes
        the silence meaningful: it proves this really is the selective rung
        doing per-stream work, so a bare `== ()` cannot pass by the rung having
        collapsed to nothing.
        """
        streams = [Stream(0, "video", "mjpeg"), Stream(1, "video", "mjpeg")]

        selective = jobs.retries(profile, streams)[0]

        assert selective.notes == (
            f"video stream 1 (mjpeg) dropped: {profile.label} holds 1 video stream",
        )

    def test_copied_through_cover_art_carries_no_advisory(self):
        """Regression: `main` gained FLAC's `attached_pic` rule (issue #77,
        `docs/specs/archive/spec-stream-disposition.md`) between this issue's review
        and its merge. That rule's copy mask (`_AcceptAnyCodec`) accepts every
        codec and the rule declares no fallback, so a cover picture is always
        copied byte-for-byte, never re-encoded into FLAC's own codec -- unlike
        the audio rule, where reaching `LOSSY_CODECS` membership implies the
        fallback branch ran. A common `mjpeg` cover image is a `LOSSY_CODECS`
        member, so without this guard the copy-through would wrongly read as
        "FLAC cannot restore what mjpeg discarded" for a stream nothing was
        discarded from.
        """
        streams = [
            Stream(0, "audio", "mp3"),
            Stream(1, "video", "mjpeg", attached_pic=True),
        ]

        selective = jobs.retries(FLAC, streams)[0]

        assert selective.options == (
            "-map",
            "0:0",
            "-map",
            "0:1",
            "-c:a",
            "flac",
            "-c:v:0",
            "copy",
        )
        assert selective.notes == (
            "audio stream 0 (mp3) was already lossy before this file reached "
            "FLAC; FLAC cannot restore what mp3 discarded",
        )

    def test_end_to_end_advisory_and_probe_count(self, tmp_path, fake_ffmpeg, monkeypatch):
        """Full `convert_one` path, not just `jobs.retries` in isolation: the
        advisory must survive into `Result.notes`, and
        `docs/constitution.md`'s probe budget -- at most one probe on this
        failure-then-succeed path -- must stay exactly what it was before #88.
        The advisory reads only the stream list `retries` already receives, so
        it must not be the thing that adds a second probe.
        """
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [Stream(0, "audio", "mp3")]
        probes = spy_on_probe(monkeypatch, [Stream(0, "audio", "mp3")])

        result = convert_one(FLAC, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert any("was already lossy" in note for note in result.notes)
        assert probes == [task.src]


class TestSummarise:
    def _result(self, outcome: Outcome) -> Result:
        return Result(Task(Path("in.mkv"), Path("out.mp4")), outcome)

    def test_counts_each_outcome(self):
        summary = summarise(
            [
                self._result(Outcome.CONVERTED),
                self._result(Outcome.CONVERTED),
                self._result(Outcome.SKIPPED),
                self._result(Outcome.FAILED),
                self._result(Outcome.UNSUPPORTED),
            ]
        )

        assert (summary.converted, summary.skipped, summary.failed, summary.unsupported) == (
            2,
            1,
            1,
            1,
        )
        assert summary.total == 5

    def test_any_failure_makes_the_exit_code_non_zero(self):
        """The old scripts always printed 'Conversion completed.' and exited 0."""
        assert summarise([self._result(Outcome.FAILED)]).exit_code == 1

    def test_a_clean_run_exits_zero(self):
        assert summarise([self._result(Outcome.CONVERTED)]).exit_code == 0

    def test_skipped_only_is_not_a_failure(self):
        assert summarise([self._result(Outcome.SKIPPED)]).exit_code == 0

    def test_unsupported_only_is_not_a_failure(self):
        """The whole point of the outcome: it must never set the exit code."""
        assert summarise([self._result(Outcome.UNSUPPORTED)]).exit_code == 0

    def test_describe_mentions_every_bucket(self):
        text = summarise([self._result(Outcome.CONVERTED)]).describe()

        assert "1 converted" in text
        assert "0 failed" in text
        assert "0 unsupported" in text


class TestDefaultJobs:
    def test_is_bounded(self):
        """One process per input file oversubscribed the machine badly."""
        assert 1 <= batch.default_jobs() <= 4


class TestArgvCarriesTheMuxer:
    """`build_argv`'s `output_format` (#144) is what lets a `.partial` name
    still pick the muxer the bare suffix would have chosen."""

    def test_every_rung_writes_the_partial_with_the_profiles_muxer(self, tmp_path, fake_ffmpeg):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1, 0]
        fake_ffmpeg.streams = [Stream(0, "video", "h264"), Stream(1, "audio", "pcm_s16le")]

        convert_one(MP4, task, TOOLS, overwrite=False)

        assert len(fake_ffmpeg.calls) == 2
        for call in fake_ffmpeg.calls:
            assert call[-3:] == ["-f", MP4.muxer, str(partial_for(task.dst))]


class TestStalePartialSweep:
    """A `.partial` an earlier, killed run left behind: swept at the start of
    every batch task, whether it ends up converting or being skipped
    (``docs/specs/archive/spec-abort-safe-writes.md``)."""

    def test_a_stale_partial_beside_a_missing_output_is_removed_and_the_file_converts(
        self, tmp_path, fake_ffmpeg
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        partial_for(task.dst).write_bytes(b"leftover from a killed run")

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert task.dst.read_bytes() == b"partial"  # the fresh write, not the leftover
        assert not partial_for(task.dst).exists()

    def test_a_stale_partial_beside_an_existing_output_is_removed_and_the_file_is_skipped(
        self, tmp_path, fake_ffmpeg
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        task.dst.write_bytes(b"already there")
        partial_for(task.dst).write_bytes(b"leftover from a killed run")

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.SKIPPED
        assert fake_ffmpeg.calls == []
        assert not partial_for(task.dst).exists()

    def test_an_undeletable_stale_partial_is_ignored(self, tmp_path, fake_ffmpeg, monkeypatch):
        """A locked leftover on Windows must not fail the attempt outright --
        ffmpeg's own failure to open the (still occupied) path is what reports
        it, per the spec's Prior decisions."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        partial_for(task.dst).write_bytes(b"leftover from a killed run")

        def locked_unlink(self, missing_ok=False):
            raise PermissionError("still open")

        monkeypatch.setattr(Path, "unlink", locked_unlink)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED


class TestWorkerNoticesTermination:
    """The post-`run()` check (`_raise_if_terminated`): a worker's own ffmpeg
    exiting is not proof the run should continue once `terminate_all` has
    closed the registry (``docs/specs/archive/spec-abort-safe-writes.md``, Prior
    decisions, "Workers after a kill")."""

    def test_a_run_that_returns_after_terminate_all_yields_no_result(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """`convert_one`'s `except Exception` must not swallow this: `Terminated`
        is a `BaseException`, so it has to reach the caller, not become a
        FAILED `Result`."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        real_run = fake_ffmpeg.run

        def run(argv, **kwargs):
            # ffmpeg "succeeded" just as terminate_all flips the flag -- the
            # worker must notice on its own, not trust the exit status.
            result = real_run(argv, **kwargs)
            ffmpegtool.terminate_all()
            return result

        monkeypatch.setattr(batch.ffmpegtool, "run", run)
        probes = spy_on_probe(monkeypatch, [Stream(0, "video", "h264")])

        with pytest.raises(ffmpegtool.Terminated):
            convert_one(MP4, task, TOOLS, overwrite=False)

        assert probes == []  # neither verified nor climbed the ladder
        assert len(fake_ffmpeg.calls) == 1  # no retry rung was started
        assert not task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_a_killed_success_side_probe_does_not_rename_the_partial(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """The second check, right before the rename: a termination noticed
        only during the verification probe must still stop it."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        def probe(_tools, _src):
            ffmpegtool.terminate_all()
            return [Stream(0, "video", "h264"), Stream(1, "attachment", "ttf")]

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        with pytest.raises(ffmpegtool.Terminated):
            convert_one(MP4, task, TOOLS, overwrite=False)

        assert not task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_a_killed_ladder_probe_does_not_report_a_failed_result(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """Review round 1 finding: `_climb_ladder`'s own probe can be the
        thing that gets killed. A killed ffprobe surfaces as an ordinary
        `ProbeError` -- the underlying `run()` call returns a *failing*
        `CommandResult` rather than raising `Terminated` -- so nothing short
        of an explicit check right after `_climb_ladder` returns would ever
        notice; without it the ladder simply runs out and reports FAILED."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]  # the cheap attempt fails for a real reason

        def probe(_tools, _src):
            ffmpegtool.terminate_all()
            raise ProbeError("ffprobe was killed")

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        with pytest.raises(ffmpegtool.Terminated):
            convert_one(MP4, task, TOOLS, overwrite=False)

        assert not task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_terminated_raised_directly_by_a_probe_still_deletes_the_partial(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """Review round 1 finding: once the shutdown flag is already set (by
        some other task's `terminate_all`), a *new* spawn attempt inside
        `ffmpegtool.run` raises `Terminated` directly, unwinding straight out
        of this call stack without passing through any of the explicit
        `_raise_if_terminated` checks. Only the belt-and-braces
        `except BaseException` around the whole attempt in
        `_attempt_conversion` still cleans up the partial here."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.exit_codes = [1]

        def probe(_tools, _src):
            raise ffmpegtool.Terminated

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        with pytest.raises(ffmpegtool.Terminated):
            convert_one(MP4, task, TOOLS, overwrite=False)

        assert not task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_a_worker_started_after_terminate_all_raises_without_spawning(
        self, tmp_path, fake_ffmpeg
    ):
        """`_interruptible`'s own pre-check: a task that has not started yet
        must not spawn ffmpeg at all once a termination is already in
        progress -- the SIGTERM case, distinct from the Ctrl+C `interrupted`
        flag this wrapper already carried."""
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        ffmpegtool.terminate_all()
        work = batch._interruptible(MP4, TOOLS, overwrite=False, interrupted=threading.Event())

        with pytest.raises(ffmpegtool.Terminated):
            work(task)

        assert fake_ffmpeg.calls == []


class TestRenameRetry:
    """The Windows-only rename retry on `PermissionError` (spec's Prior
    decisions): 5 retries, backoff 0.1/0.2/0.4/0.8/1.6 s. `batch._is_windows`
    is the seam that lets a test pick the platform behaviour without touching
    `sys.platform`."""

    def _streams_the_cheap_attempt_fully_maps(self) -> list[Stream]:
        """MP4's own copy mask, so `_verify_cheap_attempt` needs no second
        probe and the rename is the only thing left to exercise."""
        return [Stream(0, "video", "h264"), Stream(1, "audio", "aac")]

    def test_windows_retries_and_succeeds_on_the_third_try(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = self._streams_the_cheap_attempt_fully_maps()
        monkeypatch.setattr(batch, "_is_windows", lambda: True)
        sleeps: list[float] = []
        monkeypatch.setattr(batch.time, "sleep", sleeps.append)
        real_replace = Path.replace
        attempts = {"n": 0}

        def flaky_replace(self, target):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise PermissionError("locked")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", flaky_replace)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert attempts["n"] == 3
        assert sleeps == [0.1, 0.2]
        assert task.dst.exists()
        assert not partial_for(task.dst).exists()

    def test_windows_gives_up_after_five_retries_leaving_the_old_output_intact(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        task.dst.write_bytes(b"good older file")
        fake_ffmpeg.streams = self._streams_the_cheap_attempt_fully_maps()
        monkeypatch.setattr(batch, "_is_windows", lambda: True)
        sleeps: list[float] = []
        monkeypatch.setattr(batch.time, "sleep", sleeps.append)

        def always_locked(_self, _target):
            raise PermissionError("locked")

        monkeypatch.setattr(Path, "replace", always_locked)

        result = convert_one(MP4, task, TOOLS, overwrite=True)

        assert result.outcome is Outcome.FAILED
        assert "locked" in result.error
        assert sleeps == [0.1, 0.2, 0.4, 0.8, 1.6]
        assert task.dst.read_bytes() == b"good older file"
        assert not partial_for(task.dst).exists()

    def test_posix_does_not_retry(self, tmp_path, fake_ffmpeg, monkeypatch):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        fake_ffmpeg.streams = self._streams_the_cheap_attempt_fully_maps()
        monkeypatch.setattr(batch, "_is_windows", lambda: False)
        sleeps: list[float] = []
        monkeypatch.setattr(batch.time, "sleep", sleeps.append)
        attempts = {"n": 0}

        def always_locked(_self, _target):
            attempts["n"] += 1
            raise PermissionError("locked")

        monkeypatch.setattr(Path, "replace", always_locked)

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert attempts["n"] == 1
        assert sleeps == []


class TestHandleInterrupt:
    """Unit-level coverage of `_handle_interrupt`'s three branches, driven
    directly against real futures rather than through a full `run_batch`
    race, so each stays fast and deterministic."""

    def _bar(self) -> tqdm:
        return tqdm(total=1, disable=True)

    def test_a_future_that_completes_during_the_bounded_wait_is_still_reported(self, tmp_path):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        expected = Result(task, Outcome.CONVERTED, "remux")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: expected)
            results: list[Result] = []
            reported: list[Result] = []

            batch._handle_interrupt({future: task}, results, self._bar(), reported.append)

        assert results == [expected]
        # Issue #139: a result drained during the bounded interrupt wait must
        # reach `on_result` exactly like any other, not just land in `results`.
        assert reported == [expected]

    def test_a_future_that_raises_terminated_yields_no_result(self, tmp_path):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        def raise_terminated():
            raise ffmpegtool.Terminated

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(raise_terminated)
            results: list[Result] = []
            reported: list[Result] = []

            batch._handle_interrupt({future: task}, results, self._bar(), reported.append)

        assert results == []
        assert reported == []

    def test_a_future_still_running_past_the_bounded_wait_has_its_partial_removed(
        self, tmp_path, monkeypatch
    ):
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        partial_for(task.dst).write_bytes(b"still being written")
        monkeypatch.setattr(batch, "_SHUTDOWN_WAIT_TIMEOUT", 0.05)
        release = threading.Event()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: release.wait(timeout=2))
            results: list[Result] = []
            reported: list[Result] = []

            batch._handle_interrupt({future: task}, results, self._bar(), reported.append)

            assert not partial_for(task.dst).exists()
            assert results == []
            assert reported == []
            release.set()  # let the worker finish before the pool tears down


class TestRunBatchTermination:
    def test_interrupt_calls_terminate_all_and_leaves_no_partial(self, tmp_path, monkeypatch):
        """The realistic ordering: Ctrl+C surfaces first as a `KeyboardInterrupt`
        out of the main thread's own poll (`_drain`'s `wait`), not out of a
        worker's future -- simulated by making exactly that first `wait` call
        raise. `terminate_all` then unblocks the one worker genuinely in
        flight, whose own post-run check deletes its partial; the two other,
        still-queued tasks are cancelled before they ever touch anything.

        Regression guard (review round 1): the earlier version of this test
        released the blocked worker *before* the real `terminate_all` had
        flipped the shutdown flag, so it passed even with the flag-check bug
        it was meant to catch -- the worker just took the ordinary FAILED
        path instead. This version orders the two correctly and asserts both
        that `terminate_all` really ran and that the in-flight file produced
        no `Result` at all, not even a FAILED one.
        """
        tasks = [make_task(tmp_path, f"clip{i}") for i in range(3)]
        for task in tasks:
            task.dst.parent.mkdir(parents=True, exist_ok=True)
        release = threading.Event()
        started = threading.Event()

        def run(argv, **_kwargs):
            Path(argv[-1]).write_bytes(b"partial")
            started.set()
            release.wait(timeout=5)
            return CommandResult(tuple(argv), 1, "", "killed")

        monkeypatch.setattr(batch.ffmpegtool, "run", run)

        real_wait = batch.wait
        wait_calls = {"n": 0}

        def fake_wait(*args, **kwargs):
            wait_calls["n"] += 1
            if wait_calls["n"] == 1:
                # Wait for the worker to actually be inside its ffmpeg call
                # before raising -- otherwise a slow scheduler could let this
                # fire before the single worker thread has even picked up
                # the first task, which `_handle_interrupt` would then just
                # cancel outright and the test would prove nothing.
                started.wait(timeout=5)
                raise KeyboardInterrupt
            return real_wait(*args, **kwargs)

        monkeypatch.setattr(batch, "wait", fake_wait)

        real_terminate_all = ffmpegtool.terminate_all
        terminate_all_calls = {"n": 0}

        def terminate_all(*args, **kwargs):
            terminate_all_calls["n"] += 1
            real_terminate_all(*args, **kwargs)  # flips the real flag first
            release.set()  # only now does the blocked worker's run() return

        monkeypatch.setattr(batch.ffmpegtool, "terminate_all", terminate_all)

        reported: list[Result] = []

        with pytest.raises(KeyboardInterrupt):
            run_batch(MP4, tasks, TOOLS, jobs=1, progress=False, on_result=reported.append)

        assert started.is_set()
        assert terminate_all_calls["n"] == 1
        assert reported == []  # not even a FAILED Result for the killed file
        for task in tasks:
            assert not partial_for(task.dst).exists()
            assert not task.dst.exists()

    @pytest.mark.parametrize("interrupt", [KeyboardInterrupt, ffmpegtool.Terminated])
    def test_interrupt_during_submission_still_terminates(self, tmp_path, monkeypatch, interrupt):
        """Issue #159: a signal that lands while tasks are still being
        submitted -- here, raised by the second `submit()` -- must take the
        same path as one raised during the drain. Before the fix the
        submission sat outside the handler's `try`, so `terminate_all` never
        ran and the first, already-running worker's ffmpeg was left alone.
        """
        tasks = [make_task(tmp_path, f"clip{i}") for i in range(3)]
        for task in tasks:
            task.dst.parent.mkdir(parents=True, exist_ok=True)
        release = threading.Event()
        started = threading.Event()

        def run(argv, **_kwargs):
            Path(argv[-1]).write_bytes(b"partial")
            started.set()
            release.wait(timeout=5)
            return CommandResult(tuple(argv), 1, "", "killed")

        monkeypatch.setattr(batch.ffmpegtool, "run", run)

        class InterruptingPool(ThreadPoolExecutor):
            calls = 0

            def submit(self, *args, **kwargs):
                InterruptingPool.calls += 1
                if InterruptingPool.calls == 2:
                    started.wait(timeout=5)  # the first task is inside ffmpeg
                    raise interrupt
                return super().submit(*args, **kwargs)

        monkeypatch.setattr(batch, "ThreadPoolExecutor", InterruptingPool)

        real_terminate_all = ffmpegtool.terminate_all
        terminate_all_calls = {"n": 0}

        def terminate_all(*args, **kwargs):
            terminate_all_calls["n"] += 1
            real_terminate_all(*args, **kwargs)
            release.set()

        monkeypatch.setattr(batch.ffmpegtool, "terminate_all", terminate_all)
        reported: list[Result] = []

        with pytest.raises(interrupt):
            run_batch(MP4, tasks, TOOLS, jobs=1, progress=False, on_result=reported.append)

        assert terminate_all_calls["n"] == 1
        assert reported == []
        for task in tasks:
            assert not partial_for(task.dst).exists()
            assert not task.dst.exists()


def probe_first_profile() -> Profile:
    """A synthetic probe-first profile, shaped like the `web` target that will use
    the capability (issue #164): no cheap attempt, a pixel-format copy condition,
    a subtitle rule that always drops, and a fixed-note last resort.

    Not a shipped format -- no real profile is probe-first yet -- so every
    behaviour below is proven against this test double alone.
    """
    return Profile(
        label="PF",
        name="pf",
        description="a test double, not a shipped format",
        target_suffix=".pf",
        muxer="mp4",
        container_options=(),
        cheap_attempt=None,
        explicit_streams=False,
        partial_mapping=False,
        probe_first=True,
        rules={
            "video": StreamRule(
                frozenset({"h264"}),
                flags("-c:v:{n} copy"),
                fallback_options=flags("-c:v:{n} libx264"),
                fallback_name="h264",
                copy_pix_fmts=frozenset({"yuv420p"}),
                pix_fmt_reason="only 8-bit 4:2:0 plays everywhere",
            ),
            "audio": StreamRule(
                frozenset({"aac"}),
                flags("-c:a:{n} copy"),
                fallback_options=flags("-c:a:{n} aac"),
                fallback_name="aac",
            ),
            "subtitle": StreamRule(
                frozenset(),
                flags("-c:s:{n} copy"),
                drop_reason="not shown from inside the container",
            ),
        },
        last_resort=Attempt(
            label="re-encode",
            options=flags("-map 0:v:0? -map 0:a? -c:v libx264 -c:a aac"),
            notes=("re-encoded to h264/aac",),
        ),
    )


class TestProbeFirstProfile:
    """The engine offers no first attempt: `batch` probes, then climbs `retries`."""

    def _task(self, tmp_path: Path) -> Task:
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        return task

    def test_the_source_is_probed_once_before_the_first_run(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        runs_at_probe: list[int] = []
        streams = [Stream(0, "video", "h264", pix_fmt="yuv420p"), Stream(1, "audio", "aac")]

        def probe(_tools, _src):
            runs_at_probe.append(len(fake_ffmpeg.calls))
            return streams

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert runs_at_probe == [0]

    def test_a_copyable_source_is_copied_not_sent_to_the_last_resort(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """The `explicit_streams` regression: the selective rung must exist for a
        plan that gives nothing up, or every copyable source is re-encoded."""
        task = self._task(tmp_path)
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "h264", pix_fmt="yuv420p"), Stream(1, "audio", "aac")],
            output_streams=[],
            task=task,
        )

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "selective"
        assert result.notes == ()
        assert len(fake_ffmpeg.calls) == 1
        assert "libx264" not in fake_ffmpeg.calls[0]
        assert fake_ffmpeg.calls[0].count("copy") == 2
        # Nothing predicted lost, so the written file is never probed.
        assert probes == [task.src]

    def test_a_predicted_data_drop_the_output_holds_is_forgiven_a_subtitle_note_stays(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """The muxer put a timecode track back (issue #66): the structural drop
        the engine predicted is not printed. The subtitle's drop is codec-level,
        decided by the plan itself, so nothing forgives it."""
        task = self._task(tmp_path)
        probes = spy_on_probe(
            monkeypatch,
            [
                Stream(0, "video", "h264", pix_fmt="yuv420p"),
                Stream(1, "audio", "aac"),
                Stream(2, "data", "", codec_tag="tmcd"),
                Stream(3, "subtitle", "mov_text"),
            ],
            output_streams=[
                Stream(0, "video", "h264", pix_fmt="yuv420p"),
                Stream(1, "audio", "aac"),
                Stream(2, "data", "", codec_tag="tmcd"),
            ],
            task=task,
        )

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == (
            "subtitle stream 3 (mov_text) dropped: not shown from inside the container",
        )
        assert probes == [task.src, partial_for(task.dst)]

    def test_a_structural_drop_the_output_lacks_is_named_after_confirmation(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "h264", pix_fmt="yuv420p"), Stream(1, "attachment", "ttf")],
            output_streams=[Stream(0, "video", "h264", pix_fmt="yuv420p")],
            task=task,
        )

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.notes == ("attachment stream 1 (ttf) dropped: not supported by PF",)

    def test_a_pixel_format_re_encode_names_the_stream_and_the_reason(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        spy_on_probe(monkeypatch, [Stream(0, "video", "h264", pix_fmt="yuv420p10le")])

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.notes == (
            "video stream 0 (h264, yuv420p10le) re-encoded to h264: "
            "only 8-bit 4:2:0 plays everywhere",
        )
        assert "libx264" in fake_ffmpeg.calls[0]

    @pytest.mark.parametrize("error", [ProbeError("unreadable"), OSError("no ffprobe")])
    def test_an_unreadable_source_ends_failed_without_running_ffmpeg(
        self, tmp_path, fake_ffmpeg, monkeypatch, error
    ):
        task = self._task(tmp_path)

        def probe(_tools, _src):
            raise error

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.FAILED
        assert str(error) in result.error
        assert fake_ffmpeg.calls == []
        assert not partial_for(task.dst).exists()

    def test_a_source_with_no_stream_the_profile_has_a_rule_for_is_unsupported(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        spy_on_probe(monkeypatch, [Stream(0, "data", "bin_data")])

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.UNSUPPORTED
        assert result.notes == ("data stream 0 (bin_data) dropped: not supported by PF",)
        assert fake_ffmpeg.calls == []

    def test_a_failed_selective_rung_falls_to_the_last_resort_unverified(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """The last resort's notes are fixed profile text: nothing is verified,
        and no second source probe is spent."""
        task = self._task(tmp_path)
        fake_ffmpeg.exit_codes = [1, 0]
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "h264", pix_fmt="yuv420p"), Stream(1, "attachment", "ttf")],
            output_streams=[],
            task=task,
        )

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert result.attempt == "re-encode"
        assert result.notes == ("re-encoded to h264/aac",)
        assert probes == [task.src]

    def test_the_mp4_selective_rung_still_spends_no_success_side_probe(
        self, tmp_path, fake_ffmpeg, monkeypatch
    ):
        """MP4 is never probe-first: its selective rung is not the first attempt
        run, so it stays unverified and the probe count is unchanged."""
        task = self._task(tmp_path)
        fake_ffmpeg.exit_codes = [1, 0]
        probes = spy_on_probe(
            monkeypatch,
            [Stream(0, "video", "h264"), Stream(1, "attachment", "ttf")],
            output_streams=[],
            task=task,
        )

        result = convert_one(MP4, task, TOOLS, overwrite=False)

        assert result.attempt == "selective"
        assert probes == [task.src]


_STYLING = "styling is not carried"


def sidecar_profile() -> Profile:
    """A test-local probe-first profile whose subtitle rule declares a sidecar.

    No shipped profile declares one until issue #181, so the batch step is
    proven against this double, shaped like what ``web`` will declare.
    """
    base = probe_first_profile()
    sidecar = Sidecar(
        codecs=frozenset({"subrip", "ass"}),
        options=flags("-c:s webvtt"),
        muxer="webvtt",
        suffix=".vtt",
        styling_codecs=frozenset({"ass"}),
        styling_reason=_STYLING,
    )
    subtitle = replace(base.rules["subtitle"], sidecar=sidecar)
    return replace(base, rules={**base.rules, "subtitle": subtitle})


def sidecar_source() -> list[Stream]:
    return [
        Stream(0, "video", "h264", pix_fmt="yuv420p"),
        Stream(1, "audio", "aac"),
        Stream(2, "subtitle", "subrip", language="ENG"),
        Stream(3, "subtitle", "ass"),
        Stream(4, "subtitle", "subrip", language="eng"),
    ]


class SidecarFfmpeg:
    """A scripted ffmpeg that tells the primary run from the sidecar step.

    Every ``.partial`` argument is created, as a multi-output ffmpeg would; the
    sidecar process is the one whose argv carries the ``webvtt`` muxer.
    """

    def __init__(self, source: list[Stream]) -> None:
        self.source = source
        self.output_streams: list[Stream] = []
        self.primary: list[list[str]] = []
        self.sidecar: list[list[str]] = []
        self.sidecar_code = 0
        self.sidecar_stderr = ""
        self.probes: list[Path] = []
        self.after_sidecar: Callable[[], None] | None = None

    def run(self, argv, **_kwargs):
        argv = list(argv)
        is_sidecar = "webvtt" in argv
        (self.sidecar if is_sidecar else self.primary).append(argv)
        code = self.sidecar_code if is_sidecar else 0
        for arg in argv:
            if arg.endswith(".partial"):
                Path(arg).write_bytes(b"partial")
        if is_sidecar and self.after_sidecar is not None:
            self.after_sidecar()
        stderr = self.sidecar_stderr if is_sidecar and code else ""
        return CommandResult(tuple(argv), code, "", stderr)

    def probe(self, _tools, src):
        self.probes.append(Path(src))
        return list(self.output_streams if str(src).endswith(".partial") else self.source)


@pytest.fixture
def sidecar_ffmpeg(monkeypatch):
    fake = SidecarFfmpeg(sidecar_source())
    monkeypatch.setattr(batch.ffmpegtool, "run", fake.run)
    monkeypatch.setattr(batch.ffmpegtool, "probe_streams", fake.probe)
    monkeypatch.setattr(batch, "_is_windows", lambda: False)
    return fake


def run_sidecar(task: Task, *, overwrite: bool = False) -> Result:
    return convert_one(sidecar_profile(), task, TOOLS, overwrite=overwrite, sidecar_suffix=".vtt")


def sidecar_names(task: Task) -> list[str]:
    return sorted(p.name for p in task.dst.parent.iterdir() if p.suffix == ".vtt")


def leftover_partials(task: Task) -> list[str]:
    return sorted(p.name for p in task.dst.parent.iterdir() if p.name.endswith(".partial"))


def record_renames(monkeypatch, events: list[tuple[str, str]]) -> None:
    real_replace = Path.replace

    def replace(self, target):
        events.append(("rename", Path(target).name))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)


class TestSidecarStep:
    def _task(self, tmp_path: Path) -> Task:
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        return task

    def test_sidecars_are_written_in_one_process_and_renamed_before_the_output(
        self, tmp_path, sidecar_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        events: list[tuple[str, str]] = []
        record_renames(monkeypatch, events)

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert events == [
            ("rename", "clip.eng.vtt"),
            ("rename", "clip.und.vtt"),
            ("rename", "clip.eng.2.vtt"),
            ("rename", "clip.mp4"),
        ]
        assert len(sidecar_ffmpeg.sidecar) == 1
        assert sidecar_ffmpeg.sidecar[0] == ffmpegtool.build_multi_output_argv(
            "ffmpeg",
            task.src,
            [
                ffmpegtool.OutputSpec(
                    ("-map", f"0:{i}", "-c:s", "webvtt"),
                    "webvtt",
                    partial_for(task.dst.with_name(name)),
                )
                for i, name in ((2, "clip.eng.vtt"), (3, "clip.und.vtt"), (4, "clip.eng.2.vtt"))
            ],
        )
        assert result.sidecars == (
            batch.WrittenSidecar(task.dst.with_name("clip.eng.vtt"), 2, "eng"),
            batch.WrittenSidecar(task.dst.with_name("clip.und.vtt"), 3, "und"),
            batch.WrittenSidecar(task.dst.with_name("clip.eng.2.vtt"), 4, "eng"),
        )
        assert leftover_partials(task) == []

    def test_a_written_ass_sidecar_earns_the_styling_note_with_its_basename(
        self, tmp_path, sidecar_ffmpeg
    ):
        task = self._task(tmp_path)

        result = run_sidecar(task)

        assert result.notes == (f"subtitle stream 3 (ass) written to clip.und.vtt: {_STYLING}",)

    def test_written_sidecar_is_frozen(self):
        sidecar = batch.WrittenSidecar(Path("a.vtt"), 2, "eng")

        with pytest.raises(AttributeError):
            sidecar.stream = 3  # type: ignore[misc]

    def test_a_failing_step_keeps_the_output_and_names_every_sidecar(
        self, tmp_path, sidecar_ffmpeg
    ):
        task = self._task(tmp_path)
        sidecar_ffmpeg.sidecar_code = 1
        sidecar_ffmpeg.sidecar_stderr = "first line\nEncoder failed\n\n"

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert result.sidecars == ()
        assert result.notes == (
            "subtitle stream 2 (subrip) not written as a sidecar: Encoder failed",
            "subtitle stream 3 (ass) not written as a sidecar: Encoder failed",
            "subtitle stream 4 (subrip) not written as a sidecar: Encoder failed",
        )
        assert task.dst.exists()
        assert sidecar_names(task) == []
        assert leftover_partials(task) == []

    def test_a_failing_step_without_stderr_reports_the_exit_code(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        sidecar_ffmpeg.sidecar_code = 3

        result = run_sidecar(task)

        assert result.notes[0] == "subtitle stream 2 (subrip) not written as a sidecar: exit code 3"

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (
                PermissionError("locked"),
                "could not replace the existing output; it appears locked: locked",
            ),
            (FileNotFoundError("missing partial"), "missing partial"),
        ],
    )
    def test_a_single_rename_failure_drops_only_that_sidecar(
        self, tmp_path, sidecar_ffmpeg, monkeypatch, error, reason
    ):
        task = self._task(tmp_path)
        real_replace = Path.replace

        def replace(self, target):
            if Path(target).name == "clip.und.vtt":
                raise error
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", replace)

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert [s.path.name for s in result.sidecars] == ["clip.eng.vtt", "clip.eng.2.vtt"]
        assert result.notes == (
            "subtitle stream 3 (ass) not written: "
            f"could not rename clip.und.vtt into place: {reason}",
        )
        assert task.dst.exists()
        assert sidecar_names(task) == ["clip.eng.2.vtt", "clip.eng.vtt"]
        assert leftover_partials(task) == []

    def test_a_failed_output_rename_fails_the_file_and_keeps_the_sidecars(
        self, tmp_path, sidecar_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        real_replace = Path.replace

        def replace(self, target):
            if Path(target) == task.dst:
                raise PermissionError("locked")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", replace)

        result = run_sidecar(task)

        assert result.outcome is Outcome.FAILED
        assert result.sidecars == ()
        assert not task.dst.exists()
        assert sidecar_names(task) == ["clip.eng.2.vtt", "clip.eng.vtt", "clip.und.vtt"]
        assert leftover_partials(task) == []

    def test_an_existing_sidecar_is_left_alone_and_named(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        existing = task.dst.with_name("clip.eng.vtt")
        existing.write_bytes(b"mine")

        result = run_sidecar(task)

        assert existing.read_bytes() == b"mine"
        assert result.notes[0] == (
            "subtitle stream 2 (subrip) not written: clip.eng.vtt already exists; "
            "pass --overwrite to replace it"
        )
        assert [s.stream for s in result.sidecars] == [3, 4]
        assert "0:2" not in sidecar_ffmpeg.sidecar[0]

    def test_overwrite_replaces_an_existing_sidecar(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        existing = task.dst.with_name("clip.eng.vtt")
        existing.write_bytes(b"mine")

        result = run_sidecar(task, overwrite=True)

        assert existing.read_bytes() == b"partial"
        assert [s.stream for s in result.sidecars] == [2, 3, 4]

    def test_every_sidecar_existing_spends_no_sidecar_process(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        for name in ("clip.eng.vtt", "clip.und.vtt", "clip.eng.2.vtt"):
            task.dst.with_name(name).write_bytes(b"mine")

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert sidecar_ffmpeg.sidecar == []
        assert result.sidecars == ()
        assert len(result.notes) == 3
        assert all("already exists" in note for note in result.notes)
        assert not any("written to" in note for note in result.notes)

    def test_notes_follow_attempt_verification_then_sidecars_in_stream_order(
        self, tmp_path, sidecar_ffmpeg
    ):
        task = self._task(tmp_path)
        sidecar_ffmpeg.source = [*sidecar_source(), Stream(5, "attachment", "ttf")]
        task.dst.with_name("clip.eng.vtt").write_bytes(b"mine")
        task.dst.with_name("clip.und.vtt").write_bytes(b"mine")

        result = run_sidecar(task)

        # The existing ass sidecar earns its existing-path note, never the
        # styling note; the written subrip one earns none.
        assert len(result.notes) == 3
        assert result.notes[0].startswith("attachment stream 5")
        assert result.notes[1:] == (
            "subtitle stream 2 (subrip) not written: clip.eng.vtt already exists; "
            "pass --overwrite to replace it",
            "subtitle stream 3 (ass) not written: clip.und.vtt already exists; "
            "pass --overwrite to replace it",
        )

    def test_the_output_probe_precedes_any_sidecar_rename(
        self, tmp_path, sidecar_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        sidecar_ffmpeg.source = [*sidecar_source(), Stream(5, "attachment", "ttf")]
        events: list[tuple[str, str]] = []
        record_renames(monkeypatch, events)
        real_probe = sidecar_ffmpeg.probe

        def probe(tools, src):
            events.append(("probe", Path(src).name))
            return real_probe(tools, src)

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        run_sidecar(task)

        assert events[:3] == [
            ("probe", "clip.mkv"),
            ("probe", "clip.mp4.partial"),
            ("rename", "clip.eng.vtt"),
        ]

    def test_probe_count_is_unchanged(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)

        run_sidecar(task)

        assert sidecar_ffmpeg.probes == [task.src]

    def test_no_text_subtitle_means_no_sidecar_process(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        sidecar_ffmpeg.source = sidecar_source()[:2]

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert sidecar_ffmpeg.sidecar == []
        assert result.sidecars == ()

    def test_a_profile_without_a_sidecar_behaves_as_before(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)

        result = convert_one(probe_first_profile(), task, TOOLS, overwrite=False)

        assert result.outcome is Outcome.CONVERTED
        assert sidecar_ffmpeg.sidecar == []
        assert len(sidecar_ffmpeg.primary) == 1
        assert result.sidecars == ()

    def test_termination_during_the_sidecar_step_leaves_no_partial(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        sidecar_ffmpeg.after_sidecar = ffmpegtool.terminate_all

        with pytest.raises(ffmpegtool.Terminated):
            run_sidecar(task)

        assert not task.dst.exists()
        assert sidecar_names(task) == []
        assert leftover_partials(task) == []

    def test_terminated_at_spawn_is_cleaned_by_the_outer_net(
        self, tmp_path, sidecar_ffmpeg, monkeypatch
    ):
        task = self._task(tmp_path)
        real_run = sidecar_ffmpeg.run

        def run(argv, **kwargs):
            if "webvtt" in argv:
                # What an interrupted step leaves behind before the raise.
                task.dst.with_name("clip.eng.vtt.partial").write_bytes(b"x")
                raise ffmpegtool.Terminated
            return real_run(argv, **kwargs)

        monkeypatch.setattr(batch.ffmpegtool, "run", run)

        with pytest.raises(ffmpegtool.Terminated):
            run_sidecar(task)

        assert leftover_partials(task) == []
        assert not task.dst.exists()


class TestSidecarSweep:
    def _task(self, tmp_path: Path) -> Task:
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)
        return task

    def _stale(self, task: Task) -> tuple[Path, Path]:
        mine = task.dst.with_name("clip.eng.vtt.partial")
        theirs = task.dst.with_name("other.eng.vtt.partial")
        mine.write_bytes(b"stale")
        theirs.write_bytes(b"not mine")
        return mine, theirs

    def test_a_skipped_task_sweeps_its_stale_sidecar_partials(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        task.dst.write_bytes(b"done")
        mine, theirs = self._stale(task)

        result = run_sidecar(task)

        assert result.outcome is Outcome.SKIPPED
        assert not mine.exists()
        assert theirs.exists()

    def test_a_converting_task_sweeps_them_too(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        sidecar_ffmpeg.source = sidecar_source()[:2]
        mine, theirs = self._stale(task)

        result = run_sidecar(task)

        assert result.outcome is Outcome.CONVERTED
        assert not mine.exists()
        assert theirs.exists()

    def test_without_a_suffix_nothing_is_swept(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        task.dst.write_bytes(b"done")
        mine, _ = self._stale(task)

        convert_one(sidecar_profile(), task, TOOLS, overwrite=False)

        assert mine.exists()

    def test_a_failing_listing_never_aborts_the_task(self, tmp_path, sidecar_ffmpeg, monkeypatch):
        task = self._task(tmp_path)
        task.dst.write_bytes(b"done")

        def denied(_dst, _suffix):
            raise PermissionError("denied")

        monkeypatch.setattr(batch, "stale_sidecar_partials", denied)

        assert run_sidecar(task).outcome is Outcome.SKIPPED

    def test_the_outer_net_sweeps_by_grammar(self, tmp_path, sidecar_ffmpeg, monkeypatch):
        task = self._task(tmp_path)

        def probe(_tools, _src):
            task.dst.with_name("clip.und.vtt.partial").write_bytes(b"x")
            raise ffmpegtool.Terminated

        monkeypatch.setattr(batch.ffmpegtool, "probe_streams", probe)

        with pytest.raises(ffmpegtool.Terminated):
            run_sidecar(task)

        assert leftover_partials(task) == []

    def test_the_stuck_future_clean_up_sweeps_sidecar_partials(self, tmp_path, monkeypatch):
        task = self._task(tmp_path)
        mine, theirs = self._stale(task)
        monkeypatch.setattr(batch, "_SHUTDOWN_WAIT_TIMEOUT", 0.05)
        release = threading.Event()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: release.wait(timeout=2))

            batch._handle_interrupt(
                {future: task}, [], tqdm(total=1, disable=True), None, sidecar_suffix=".vtt"
            )

            assert not mine.exists()
            assert theirs.exists()
            release.set()

    def test_run_batch_threads_the_suffix_into_the_worker(self, tmp_path, sidecar_ffmpeg):
        task = self._task(tmp_path)
        task.dst.write_bytes(b"done")
        mine, _ = self._stale(task)

        [result] = run_batch(sidecar_profile(), [task], TOOLS, jobs=1, progress=False)

        assert result.outcome is Outcome.SKIPPED
        assert not mine.exists()


class TestWebSubtitleSidecars:
    """Issue #181: the shipped `web` profile through `run_batch`, stubbed ffmpeg."""

    def test_web_writes_three_named_sidecars_and_the_record_lists_them(
        self, tmp_path, sidecar_ffmpeg
    ):
        sidecar_ffmpeg.source = [
            Stream(0, "video", "h264", pix_fmt="yuv420p"),
            Stream(1, "audio", "aac"),
            Stream(2, "subtitle", "subrip", language="eng"),
            Stream(3, "subtitle", "subrip", language="eng"),
            Stream(4, "subtitle", "ass"),
            Stream(5, "subtitle", "hdmv_pgs_subtitle"),
        ]
        task = make_task(tmp_path)
        task.dst.parent.mkdir(parents=True)

        [result] = run_batch(WEB, [task], TOOLS, jobs=1, progress=False)

        assert result.outcome is Outcome.CONVERTED
        assert sidecar_names(task) == ["clip.eng.2.vtt", "clip.eng.vtt", "clip.und.vtt"]
        assert len(sidecar_ffmpeg.sidecar) == 1
        assert result.notes == (
            "subtitle stream 5 (hdmv_pgs_subtitle) dropped: "
            "bitmap subtitles cannot be written as WebVTT",
            "subtitle stream 4 (ass) written to clip.und.vtt: "
            "styling and positioning are not carried by WebVTT",
        )
        record = report.file_record(result)
        assert list(record)[-1] == "sidecars"
        assert [
            (s["stream"], s["language"], Path(str(s["path"])).name) for s in record["sidecars"]
        ] == [
            (2, "eng", "clip.eng.vtt"),
            (3, "eng", "clip.eng.2.vtt"),
            (4, "und", "clip.und.vtt"),
        ]
        assert leftover_partials(task) == []
