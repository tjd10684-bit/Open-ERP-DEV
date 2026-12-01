from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from io import BytesIO
from threading import Event, get_ident
from types import SimpleNamespace
import sys
import tkinter as tk
import wave

import pytest

from inspection_front_end.gui import inspection
from inspection_front_end.modules import chimes
from inspection_front_end.modules.asset_traceability import AssetEvidence
from inspection_front_end.modules.excel_storage import Batch, Characteristic, InspectionPlan


def test_windows_chimes_play_in_order_without_blocking_or_interrupting(monkeypatch):
    started = Event()
    release = Event()
    calls = []
    main_thread = get_ident()
    def play(data, flags):
        calls.append((data, flags, get_ident()))
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
    sound = SimpleNamespace(PlaySound=play, SND_MEMORY=1, SND_SYNC=2, SND_NODEFAULT=4)
    monkeypatch.setitem(sys.modules, "winsound", sound)
    monkeypatch.setattr(chimes.sys, "platform", "win32")
    with ThreadPoolExecutor(max_workers=1) as player:
        monkeypatch.setattr(chimes, "_player", player)
        try:
            first = chimes.play_inspection_chime("characteristic_pass")
            assert started.wait(5)
            second = chimes.play_inspection_chime("part_complete")
            third = chimes.play_inspection_chime("failure")
            assert not first.done()
            assert not second.done()
            assert not third.done()
            assert len(calls) == 1
        finally:
            release.set()
        for result in (first, second, third):
            result.result(timeout=5)
    assets = Path(chimes.__file__).resolve().parent.parent / "assets"
    assert [call[0] for call in calls] == [
        chimes._playback_data(assets / chimes.CHIME_ASSETS[outcome])
        for outcome in ("characteristic_pass", "part_complete", "failure")
    ]
    assert all(flags == 7 and thread != main_thread for _, flags, thread in calls)


def test_player_exposes_errors_and_can_retry(monkeypatch):
    def fail(path, flags):
        raise RuntimeError("Audio device unavailable")
    sound = SimpleNamespace(PlaySound=fail, SND_MEMORY=1, SND_SYNC=2, SND_NODEFAULT=4)
    monkeypatch.setitem(sys.modules, "winsound", sound)
    monkeypatch.setattr(chimes.sys, "platform", "win32")
    with ThreadPoolExecutor(max_workers=1) as player:
        monkeypatch.setattr(chimes, "_player", player)
        with pytest.raises(RuntimeError, match="Audio device"):
            chimes.play_inspection_chime("failure").result(timeout=5)
        sound.PlaySound = lambda *args: None
        chimes.play_inspection_chime("characteristic_pass").result(timeout=5)


def test_unknown_chime_is_rejected():
    with pytest.raises(ValueError, match="Unsupported"):
        chimes.play_inspection_chime("unknown")


def test_chimes_work_without_snd_sync_on_newer_python(monkeypatch):
    """Python 3.13 removed winsound.SND_SYNC; playback must not require it."""
    calls = []
    sound = SimpleNamespace(PlaySound=lambda data, flags: calls.append(flags),
                            SND_MEMORY=1, SND_NODEFAULT=4)
    monkeypatch.setitem(sys.modules, "winsound", sound)
    monkeypatch.setattr(chimes.sys, "platform", "win32")
    with ThreadPoolExecutor(max_workers=1) as player:
        monkeypatch.setattr(chimes, "_player", player)
        chimes.play_inspection_chime("characteristic_pass").result(timeout=5)
    assert calls == [5]  # SND_MEMORY | SND_NODEFAULT, no SND_SYNC


@pytest.mark.parametrize("outcome", chimes.CHIME_ASSETS)
def test_playback_padding_preserves_complete_original_chime(outcome):
    path = Path(chimes.__file__).resolve().parent.parent / "assets" / chimes.CHIME_ASSETS[outcome]
    original_bytes = path.read_bytes()
    with wave.open(str(path), "rb") as original:
        parameters = original.getparams()
        frames = original.readframes(parameters.nframes)
    padded = chimes._playback_data(path)
    with wave.open(BytesIO(padded), "rb") as playback:
        assert playback.getnchannels() == parameters.nchannels
        assert playback.getsampwidth() == parameters.sampwidth
        assert playback.getframerate() == parameters.framerate
        lead_frames = round(parameters.framerate * .75)
        tail_frames = round(parameters.framerate * .15)
        frame_size = parameters.nchannels * parameters.sampwidth
        assert playback.getnframes() == lead_frames + parameters.nframes + tail_frames
        assert playback.readframes(lead_frames) == bytes(lead_frames * frame_size)
        assert playback.readframes(parameters.nframes) == frames
        assert playback.readframes(tail_frames) == bytes(tail_frames * frame_size)
    assert path.read_bytes() == original_bytes


def test_malformed_sound_is_reported_by_playback_future(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "inspection_fail.wav").write_bytes(b"not a WAV")
    monkeypatch.setattr(chimes, "__file__", str(tmp_path / "modules" / "chimes.py"))
    monkeypatch.setattr(chimes.sys, "platform", "win32")
    with ThreadPoolExecutor(max_workers=1) as player:
        monkeypatch.setattr(chimes, "_player", player)
        with pytest.raises(ValueError, match="Invalid inspection chime WAV"):
            chimes.play_inspection_chime("failure").result(timeout=5)


def test_non_windows_fallback_stays_on_caller_thread(monkeypatch):
    monkeypatch.setattr(chimes.sys, "platform", "linux")
    calls = []
    assert chimes.play_inspection_chime("failure", lambda: calls.append(get_ident())) is None
    assert calls == [get_ident()]


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def make_frame(root, monkeypatch, kind="direct", count=2):
    monkeypatch.setattr(inspection, "asset_evidence",
                        lambda *args, **kwargs: AssetEvidence(name="Test Gauge", asset_id="test-id", current_tag=args[0]))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    frame = inspection.InspectionFrame(root)
    plan = InspectionPlan(part_number="TEST", characteristics=[
        Characteristic(
            balloon=index + 1, nominal=1, plus_tolerance=.1, minus_tolerance=.1,
            measurement_type=kind, asset_tag="TEST-1",
        ) for index in range(count)
    ])
    frame.set_job(plan, Batch(batch_id="TEST", part_number="TEST"))
    frame.activate_job()
    return frame


def advance(frame):
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()


@pytest.mark.parametrize("kind", ["direct", "indirect", "gonogo"])
def test_fast_repeated_submissions_do_not_repeat_or_skip_cues(root, monkeypatch, kind):
    calls = []
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda outcome, **kwargs: calls.append(outcome))
    frame = make_frame(root, monkeypatch, kind)
    def submit():
        if kind == "direct":
            frame.input_var.set("1")
            frame.evaluate_measurement()
        elif kind == "indirect":
            frame.input_a_var.set("2")
            frame.input_b_var.set("1")
            frame.evaluate_indirect_measurement()
        else:
            frame.evaluate_go()
    submit()
    submit()
    frame.session_save()
    assert frame.current_index == 1
    assert len(frame.measurement_records) == 1
    assert calls == ["characteristic_pass"]
    advance(frame)
    submit()
    advance(frame)
    frame.show_current_characteristic()
    frame.show_current_characteristic()
    assert calls == ["characteristic_pass", "part_complete"]
    assert frame.state == "Complete"
    frame.start_next_part()
    submit()
    advance(frame)
    submit()
    advance(frame)
    assert calls.count("part_complete") == 2
    assert len(frame.measurement_records) == 4


@pytest.mark.parametrize("kind", ["direct", "indirect", "gonogo"])
@pytest.mark.parametrize("count", [1, 3])
def test_final_pass_plays_only_completion_chime(root, monkeypatch, kind, count):
    calls = []
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda outcome, **kwargs: calls.append(outcome))
    frame = make_frame(root, monkeypatch, kind, count=count)
    for index in range(count):
        if kind == "direct":
            frame.input_var.set("1")
            frame.evaluate_measurement()
        elif kind == "indirect":
            frame.input_a_var.set("2")
            frame.input_b_var.set("1")
            frame.evaluate_indirect_measurement()
        else:
            frame.evaluate_go()
        assert calls == ["characteristic_pass"] * min(index + 1, count - 1)
        advance(frame)
    assert calls == ["characteristic_pass"] * (count - 1) + ["part_complete"]
    frame.show_current_characteristic()
    assert calls.count("part_complete") == 1


@pytest.mark.parametrize("kind", ["direct", "indirect", "gonogo"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_audio_failure_does_not_interrupt_pass_progress(root, monkeypatch, caplog, kind, asynchronous):
    failed = Future()
    failed.set_exception(RuntimeError("Audio device unavailable"))
    def play(*args, **kwargs):
        if asynchronous:
            return failed
        raise RuntimeError("Audio device unavailable")
    monkeypatch.setattr(inspection, "play_inspection_chime", play)
    warnings = []
    monkeypatch.setattr(inspection.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    frame = make_frame(root, monkeypatch, kind)
    if kind == "direct":
        frame.input_var.set("1")
        frame.evaluate_measurement()
    elif kind == "indirect":
        frame.input_a_var.set("2")
        frame.input_b_var.set("1")
        frame.evaluate_indirect_measurement()
    else:
        frame.evaluate_go()
    assert frame.current_index == 1
    assert len(frame.measurement_records) == 1
    assert frame.advance_callback_id is not None
    if asynchronous:
        frame.after_cancel(frame._chime_poll_id)
        frame._check_chime_results()
    assert not frame.chime_enabled_var.get()
    assert len(warnings) == 1
    assert "Inspection chime failed" in caplog.text
    advance(frame)
    assert frame.current_index == 1
    assert frame.result_label.cget("text") == "READY"


def test_failure_sound_error_still_opens_inspection_decision(root, monkeypatch):
    def play(*args, **kwargs):
        raise RuntimeError("Audio device unavailable")
    monkeypatch.setattr(inspection, "play_inspection_chime", play)
    monkeypatch.setattr(inspection.messagebox, "showwarning", lambda *args, **kwargs: None)
    frame = make_frame(root, monkeypatch)
    frame.input_var.set("2")
    frame.evaluate_measurement()
    assert frame.decision_open
    assert frame.state == "Decision"
    assert not frame.chime_enabled_var.get()
    for child in frame.winfo_children():
        if isinstance(child, tk.Toplevel):
            child.destroy()


def test_checkbox_mutes_and_reenables_chimes(root, monkeypatch):
    calls = []
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda outcome, **kwargs: calls.append(outcome))
    frame = make_frame(root, monkeypatch)
    frame.chime_enabled_var.set(False)
    frame._play_chime("failure")
    assert not calls
    frame.chime_enabled_var.set(True)
    frame._play_chime("failure")
    assert calls == ["failure"]


def test_destroy_cancels_queued_chimes_and_polling(root, monkeypatch):
    queued = Future()
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: queued)
    frame = make_frame(root, monkeypatch)
    frame._play_chime("failure")
    poll = frame._chime_poll_id
    frame.destroy()
    assert queued.cancelled()
    assert frame._chime_poll_id is None
    assert poll not in root.tk.call("after", "info")
