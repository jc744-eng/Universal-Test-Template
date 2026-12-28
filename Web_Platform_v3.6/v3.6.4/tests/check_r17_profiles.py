"""Standalone ADV-01. Run with python -I -B tests/check_r17_profiles.py."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

assert sys.flags.isolated and not getattr(sys, "_utt_offline_guard_installed", False)
web = Path(__file__).resolve().parents[1]
template = web.parents[1] / "Baseline_Template_v3.6" / web.name
for key in tuple(os.environ):
    if key.upper() not in {"SYSTEMROOT", "WINDIR", "PATH", "COMSPEC", "PATHEXT", "SYSTEMDRIVE"}:
        del os.environ[key]
def offline(event, args):
    if event.startswith(("socket.", "subprocess.")):
        raise PermissionError("No network or subprocesses in standalone profile check")
sys.addaudithook(offline)
root = Path(tempfile.mkdtemp(dir=web, prefix="_profile_probe_"))
os.environ.update(UTT_DATA_DIR=str(root / "scratch"), UTT_TEMPLATE_DIR=str(template),
                  TEMP=str(root), TMP=str(root), HOME=str(root), USERPROFILE=str(root))
sys.path[:0] = [str(web), str(template)]
from backend import attended, config, portal
from backend.deploy_spec import Denied

assert Path(attended.__file__).resolve().is_relative_to(web)
site = "https://probe.example.invalid"
name = portal.fingerprint(site)[:24]
calls = []
pw = SimpleNamespace(chromium=SimpleNamespace(
    launch_persistent_context=lambda path, **kw: calls.append(path)))
print("filesystem guard absent, sockets/subprocesses denied", attended.__file__)
for depth in (1, 0, 2):
    home = root / str(depth)
    config.DATA_DIR = home / "store"
    chain = ("store", "aup-browser-profiles", name)
    link = home.joinpath(*chain[:depth + 1])
    link.parent.mkdir(parents=True)
    outside = home / "outside"
    marker = outside.joinpath(*chain[depth + 1:], "sentinel.txt")
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"synthetic")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        for fn, args in [(attended.clear_saved_profile, (site,)),
                         (attended.profile_dir, (site,)),
                         (attended.launch_persistent, (pw, home.joinpath(*chain)))]:
            try:
                fn(*args)
            except Denied:
                print(depth, fn.__name__, "Denied", "sentinel", marker.exists())
            else:
                raise AssertionError((depth, fn.__name__, "accepted", marker.exists()))
            assert marker.read_bytes() == b"synthetic" and not calls
        assert not attended.has_saved_profile(site)
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
config.DATA_DIR = root / "control"
target = attended.profile_dir(site)
attended.launch_persistent(pw, target)
assert calls == [str(target)]
(target / "test").write_text("control")
assert attended.has_saved_profile(site)
assert attended.clear_saved_profile(site)["cleared"] and not target.exists()
print("PASS: 3 boundaries, 0 redirected launches/deletions, normal control passed")
