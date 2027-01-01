"""Wake lab: clips from the device microphone are filed for the trainer, and the wake detector is bypassed meanwhile."""
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
import server.wake_lab as lab_mod
from server.wake_lab import WakeLab

DEVICE = "echo-show-5"
RATE = 16000


def _tone(seconds: float, amp: float = 0.08) -> bytes:
    t = np.arange(int(RATE * seconds)) / RATE
    sig = amp * np.sin(2 * np.pi * 220 * t) * (1 + np.sin(2 * np.pi * 4 * t)) / 2 * 32767
    return sig.astype("<i2").tobytes()


def _silence(seconds: float) -> bytes:
    return b"\x00\x00" * int(RATE * seconds)


@pytest.fixture()
def lab(tmp_path, monkeypatch) -> WakeLab:
    monkeypatch.setattr(lab_mod, "config_wakeword_dir", lambda cfg=None: tmp_path)
    monkeypatch.setattr(lab_mod, "read_wake_state", lambda: {"phrase": "torva", "slug": "torva"})
    return WakeLab()


def _speak(lab: WakeLab, device: str = DEVICE) -> None:
    # The slicer needs real speech; force it past webrtcvad (absent or picky on a synthetic tone).
    lab._slicer._is_speech = lambda frame: max(frame) > 0 or any(frame)  # type: ignore[union-attr,method-assign]
    audio = _silence(0.5) + _tone(1.0) + _silence(1.2)
    for i in range(0, len(audio), 640):
        lab.feed(device, audio[i : i + 640])


def test_wake_clips_go_where_the_trainer_reads_positives(lab: WakeLab, tmp_path) -> None:
    lab.start(DEVICE, "wake")
    _speak(lab)
    files = list((tmp_path / "feedback" / "torva" / "false_negative").glob("lab_*.wav"))
    assert files, "a wake recording must be filed as a (missed) positive"
    assert not (tmp_path / "feedback" / "torva" / "false_positive").exists()
    assert lab.status()["counts"] == {"wake": 1, "notwake": 0}


def test_notwake_clips_are_negatives(lab: WakeLab, tmp_path) -> None:
    lab.start(DEVICE, "notwake")
    _speak(lab)
    assert list((tmp_path / "feedback" / "torva" / "false_positive").glob("lab_*.wav"))
    assert lab.status()["counts"]["notwake"] == 1


def test_other_devices_are_ignored_and_idle_lab_does_not_feed(lab: WakeLab, tmp_path) -> None:
    assert lab.feeding(DEVICE) is False
    lab.start(DEVICE, "wake")
    assert lab.feeding("kitchen") is False
    assert lab.feed("kitchen", _tone(1.0)) is None


def test_silence_is_not_saved(lab: WakeLab) -> None:
    lab.start(DEVICE, "wake")
    lab._slicer._is_speech = lambda frame: True  # type: ignore[union-attr,method-assign]
    lab._save(_silence(1.0), "wake")
    assert lab.status()["counts"]["wake"] == 0


def test_only_lab_clips_are_listed_or_deletable(lab: WakeLab, tmp_path) -> None:
    folder = tmp_path / "feedback" / "torva" / "false_positive"
    folder.mkdir(parents=True)
    (folder / "false_positive_1797000000000.wav").write_bytes(b"x" * 100)  # filed by the live detector on its own
    lab.start(DEVICE, "notwake")
    _speak(lab)
    names = [c["name"] for c in lab.clips("notwake")]
    assert names and all(n.startswith("lab_") for n in names)
    for bad in ("false_positive_1797000000000.wav", "../x.wav", "lab_1.wav", "lab_1797000000000.wav/../../x"):
        with pytest.raises(FileNotFoundError):
            lab.delete("notwake", bad)
    assert lab.delete("notwake", names[0]) is True
    assert (folder / "false_positive_1797000000000.wav").exists()
    assert lab.clear("notwake") == 0


def test_recording_ends_by_itself(lab: WakeLab, monkeypatch) -> None:
    lab.start(DEVICE, "wake")
    lab.started_at = time.time() - lab_mod.MAX_RECORDING_SECONDS - 1
    lab.feed(DEVICE, _tone(0.1))
    assert lab.mode is None and not lab.feeding(DEVICE)


def test_bad_mode_and_missing_device_are_refused(lab: WakeLab) -> None:
    with pytest.raises(ValueError):
        lab.start(DEVICE, "shout")
    with pytest.raises(ValueError):
        lab.start("", "wake")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(lab_mod, "config_wakeword_dir", lambda cfg=None: tmp_path)
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        yield c


def test_device_microphone_goes_to_the_lab_not_the_wake_detector(client: TestClient) -> None:
    runtime = client.app.state.runtime
    fed = {"n": 0}
    runner = runtime.audio.get_runner(DEVICE)
    runner.feed = lambda pcm: fed.__setitem__("n", fed["n"] + 1)  # type: ignore[method-assign]
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        ws.send_bytes(_silence(0.08))
        ws.send_bytes(_silence(0.08))
        for _ in range(50):  # control: with the lab idle the detector does hear the device
            client.get("/api/wakelab")
            if fed["n"] > 0:
                break
            time.sleep(0.02)
        assert fed["n"] > 0
        client.portal.call(lambda: runtime.wake_lab.start(DEVICE, "wake"))
        before = fed["n"]
        for _ in range(5):
            ws.send_bytes(_silence(0.08))
        client.get("/api/wakelab")  # a round trip so the device frames are processed first
        assert fed["n"] == before, "the wake detector must not hear the mic while the lab records"
        assert runtime.wake_lab.feeding(DEVICE)
    assert not runtime.wake_lab.feeding(DEVICE), "closing the device socket must disarm the lab"


def test_api_flow_and_training_gate(client: TestClient) -> None:
    assert client.get("/wakelab").status_code == 200
    state = client.get("/api/wakelab").json()
    assert state["counts"] == {"wake": 0, "notwake": 0} and state["recording"] is False
    assert client.post("/api/wakelab/start", json={"mode": "wake", "device_id": "ghost"}).status_code == 409
    assert client.post("/api/wakelab/clear", json={"mode": "nope"}).status_code == 422
    assert client.get("/api/wakelab/clip/wake/..%2F..%2Fx.wav").status_code == 404
    assert client.get("/api/wakelab/clip/wake/lab_1797000000000.wav").status_code == 404
    too_few = client.post("/api/wakelab/train")
    assert too_few.status_code == 409 and "at least" in too_few.json()["detail"]
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        started = client.post("/api/wakelab/start", json={"mode": "notwake", "device_id": DEVICE})
        assert started.status_code == 200 and started.json()["recording"] and started.json()["mode"] == "notwake"
        assert client.post("/api/wakelab/stop").json()["recording"] is False
