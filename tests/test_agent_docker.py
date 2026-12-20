"""Docker-backed tests for the agentic sandbox. Skipped when Docker or the sandbox image is unavailable.
LLM calls are scripted; nothing here touches the network."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

import wowbench.agent as agent
from wowbench.agent.sandbox import DEFAULT_IMAGE, Sandbox, docker_available, docker_cmd
from wowbench.agent.testing import ScriptedLLM, reply, tool_call
from wowbench.schema import InputItem, ModelPayload

IMAGE = os.environ.get("WOWBENCH_SANDBOX_IMAGE", DEFAULT_IMAGE)
pytestmark = pytest.mark.skipif(not docker_available(IMAGE), reason=f"docker or image {IMAGE} not available")


def _containers() -> set[str]:
    r = subprocess.run(docker_cmd(["ps", "-a", "--filter", "label=wowbench=sandbox", "--format", "{{.Names}}"]),
                       capture_output=True, text=True)
    return set(r.stdout.split())


@pytest.fixture
def media(tmp_path):
    d = tmp_path / "media" / "instances" / "inst_SECRETID_17"
    d.mkdir(parents=True)
    f = d / "the_answer_is_seven_ORIGNAME.txt"
    f.write_text("hello media\n")
    return f


@pytest.fixture
def sb(media, tmp_path):
    with Sandbox([(media, "document")], stage_root=tmp_path / "stage") as s:
        yield s


def test_bash_exec_exit_code_and_persistence(sb):
    r = sb.exec("echo out; echo err >&2; echo data > f.txt; exit 3")
    assert r.exit_code == 3 and "out" in r.output and "err" in r.output and not r.timed_out
    assert r.render().startswith("[exit code: 3")
    r = sb.exec("cat f.txt; pwd; whoami; python3 -c 'import cv2, numpy, librosa; print(\"imports ok\")'")
    assert "data" in r.output and "/work/scratch" in r.output and "sandbox" in r.output and "imports ok" in r.output
    r = sb.exec("import sys\nprint(sys.version_info[:2])", interpreter="python")
    assert "(3, 12)" in r.output


def test_bash_output_truncated_head_and_tail(sb):
    r = sb.exec("python3 -c \"print('HEAD'); print('x'*400000); print('TAIL')\"")
    assert r.truncated and r.total_chars > 400000
    assert len(r.output) < 12600
    assert r.output.startswith("HEAD") and r.output.rstrip().endswith("TAIL") and "truncated by harness" in r.output


def test_large_script_via_stdin(sb):
    script = "cat > /dev/null <<'EOF'\n" + ("y" * 200 + "\n") * 2000 + "EOF\necho big-ok"
    assert len(script) > 300000
    assert "big-ok" in sb.exec(script).output


def test_timeout_kills_command(sb):
    r = sb.exec("sleep 60; echo never", timeout_s=2)
    assert r.timed_out and "never" not in r.output and r.duration_s < 20
    assert "timeout" in r.render()
    assert "alive" in sb.exec("echo alive").output                       # sandbox still usable
    assert "sleep 60" not in sb.exec("ps aux").output


def test_input_is_read_only_and_neutrally_named(sb):
    r = sb.exec("ls /work/input; cat /work/input/input_1.txt; echo x > /work/input/new.txt; echo y >> /work/input/input_1.txt; "
                "rm -f /work/input/input_1.txt; ls /work/input; cat /work/input/input_1.txt")
    assert r.output.count("input_1.txt") >= 2 and r.output.count("hello media") == 2
    assert "Read-only file system" in r.output or "Permission denied" in r.output
    assert "new.txt" not in sb.exec("ls /work/input").output
    assert "ok" in sb.exec("touch /work/scratch/w && echo ok").output     # scratch is writable


def test_no_instance_info_inside_container(sb):
    r = sb.exec("env; hostname; cat /proc/self/mountinfo; ls -laR /work; cat /proc/1/cmdline | tr '\\0' ' '", output_limit=200000)
    for secret in ("SECRETID", "ORIGNAME", "the_answer_is", "inst_"):
        assert secret not in r.output, f"{secret} visible inside the sandbox"


def test_no_network_inside_container(sb):
    r = sb.exec("python3 - <<'EOF'\n"
                "import socket, urllib.request\n"
                "for name, fn in [('dns', lambda: socket.gethostbyname('example.com')),\n"
                "                 ('tcp', lambda: socket.create_connection(('1.1.1.1', 443), 3)),\n"
                "                 ('http', lambda: urllib.request.urlopen('http://93.184.216.34', timeout=3))]:\n"
                "    try:\n"
                "        fn(); print(name, 'REACHABLE')\n"
                "    except Exception as e:\n"
                "        print(name, 'blocked', type(e).__name__)\n"
                "EOF\n"
                "ls /sys/class/net; pip install --disable-pip-version-check -q tinydb 2>&1 | tail -1")
    assert "REACHABLE" not in r.output and r.output.count("blocked") == 3
    assert r.output.split("ls /sys")[0] is not None and "eth0" not in r.output
    insp = subprocess.run(docker_cmd(["inspect", "-f", "{{.HostConfig.NetworkMode}} {{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} "
                                      "{{.HostConfig.PidsLimit}} {{.Config.User}}", sb.name]), capture_output=True, text=True).stdout.split()
    assert insp == ["none", str(16 * 1024 ** 3), str(8 * 10 ** 9), "1024", "sandbox"]


def test_runs_as_non_root_without_capabilities(sb):
    r = sb.exec("id -u; cat /proc/self/status | grep CapEff; touch /opt/x 2>&1; cat /opt/TOOLS.md | head -3")
    assert r.output.splitlines()[0] == "1000" and "0000000000000000" in r.output and "Permission denied" in r.output
    assert "Sandbox tools" in r.output


def test_view_image_roundtrip(sb):
    sb.exec("python3 -c \"import numpy as np, cv2; cv2.imwrite('big.png', np.random.randint(0,255,(3000,4000,3),dtype=np.uint8)); "
            "cv2.imwrite('small.png', np.zeros((40,60,3),np.uint8))\"")
    v = sb.read_image("small.png")
    assert v.fmt == "png" and (v.orig_w, v.orig_h, v.width, v.height) == (60, 40, 60, 40)
    v = sb.read_image("/work/scratch/big.png", max_side=1000)
    assert (v.orig_w, v.orig_h) == (4000, 3000) and max(v.width, v.height) == 1000 and len(v.data) < 3_600_000
    with pytest.raises(ValueError):
        sb.read_image("nope.png")
    with pytest.raises(ValueError):
        sb.read_image("/etc/passwd")


def test_cleanup_on_close_and_on_error(media, tmp_path):
    before = _containers()
    s = Sandbox([(media, "document")], stage_root=tmp_path / "stage").start()
    assert s.name in _containers() and s.exists()
    stage = s._stage_dir
    assert os.path.isdir(stage)
    s.close()
    assert s.name not in _containers() and not os.path.exists(stage)
    with pytest.raises(RuntimeError):
        with Sandbox([(media, "document")], stage_root=tmp_path / "stage") as s2:
            name2 = s2.name
            assert name2 in _containers()
            raise RuntimeError("boom")
    assert name2 not in _containers() and name2 not in before
    assert media.read_text() == "hello media\n"                          # original untouched


def _run_tracking_containers(monkeypatch, fn):
    """Run fn() and return (result, names of the sandboxes it started). Other evaluations may run in parallel on the
    same daemon, so cleanup is asserted for the containers this test created, not by global equality."""
    import wowbench.agent.sandbox as sbm
    started = []
    orig = sbm.Sandbox.start

    def start(self):
        started.append(self.name)
        return orig(self)
    monkeypatch.setattr(sbm.Sandbox, "start", start)
    return fn(), started


def _payload(media, root, **kw):
    return ModelPayload(instance_id="inst_SECRETID_17",
                        inputs=[InputItem(path=str(media.relative_to(root)), kind="document", sha256=hashlib.sha256(b"x").hexdigest())],
                        question="What does the file say?", answer_format="The exact text.", **kw)


def test_run_agentic_end_to_end_with_real_sandbox(media, tmp_path, monkeypatch):
    llm = ScriptedLLM([
        reply("", tool_call("bash", command="cat /work/input/input_1.txt; cat /proc/self/mountinfo | grep -c work")),
        reply("", tool_call("bash", command="python3 -c \"import numpy as np, cv2; cv2.imwrite('p.png', np.full((50,80,3),200,np.uint8))\"")),
        reply("", tool_call("view_image", path="p.png")),
        reply("", tool_call("submit_answer", answer="hello media")),
    ])
    cfg = {"family": "claude", "api": "converse", "model_id": "scripted", "modalities": ["image"], "tool_use": True}
    pred, started = _run_tracking_containers(monkeypatch, lambda: agent.run_agentic(
        _payload(media, tmp_path), cfg, tmp_path / "run", model_key="scripted", run_id="t", repo_root=tmp_path,
        _client_factory=llm.factory()))
    assert pred.status == "ok" and pred.parsed_answer == "hello media" and pred.raw_output.endswith("FINAL ANSWER: hello media")
    assert pred.n_tool_calls == 4 and pred.input_manifest["images_viewed"] == 1 and pred.input_manifest["image"] == IMAGE
    assert pred.input_manifest["files"][0]["name"] == "input_1.txt"
    assert "hello media" in llm.calls[1]["history"][-1]["results"][0]["text"]
    assert llm.calls[3]["history"][-1]["results"][0]["n_images"] == 1
    seen = llm.everything_seen()
    assert "SECRETID" not in seen and "ORIGNAME" not in seen
    assert len(started) == 1 and started[0] not in _containers()         # container removed
    assert not any((tmp_path / "run" / ".sandbox_stage").iterdir())       # staging dir removed
    tdir = tmp_path / "run" / "trajectories" / "scripted"
    events = [json.loads(l) for l in (tdir / "inst_SECRETID_17.jsonl").read_text().splitlines()]
    assert [e["type"] for e in events].count("tool_result") == 3
    assert len(list((tdir / "inst_SECRETID_17_images").glob("*.png"))) == 1


def test_run_agentic_cleans_up_when_the_llm_crashes(media, tmp_path, monkeypatch):
    llm = ScriptedLLM([reply("```bash\necho hi\n```"), RuntimeError("client exploded")])
    cfg = {"family": "open", "api": "mantle_chat", "model_id": "scripted", "modalities": [], "tool_use": False}
    pred, started = _run_tracking_containers(monkeypatch, lambda: agent.run_agentic(
        _payload(media, tmp_path), cfg, tmp_path / "run", model_key="scripted", run_id="t", repo_root=tmp_path,
        _client_factory=llm.factory()))
    assert pred.status == "model_error" and len(started) == 1 and started[0] not in _containers()
    assert "hi" in llm.calls[1]["history"][-1]["text"]
