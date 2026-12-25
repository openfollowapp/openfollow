# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Guard tests for the rpi-image-gen appliance layer.

The image build is config-only (no Python runtime), so ``make ci`` can't
exercise it on a flashed unit. These tests catch the failure modes that bit
past changes: the layer YAML must parse, and every shell script heredoc'd into
the rootfs must be syntactically valid with its ``#!/bin/sh`` landing at column
0 once YAML strips the block-scalar indentation.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_LAYER = Path(__file__).resolve().parents[1] / "packaging" / "image" / "layer" / "openfollow.yaml"


def _customize_hooks() -> list[str]:
    doc = yaml.safe_load(_LAYER.read_text(encoding="utf-8"))
    return list(doc["mmdebstrap"]["customize-hooks"])


def _heredoc_scripts(hook: str) -> list[str]:
    """Extract every ``cat > ... <<'TAG' ... TAG`` shell-script body in a hook."""
    bodies: list[str] = []
    for tag in re.findall(r"<<'([A-Z0-9_]+)'", hook):
        m = re.search(rf"<<'{tag}'\n(.*?)\n {{0,}}{tag}\n", hook, re.DOTALL)
        if m:
            bodies.append(m.group(1))
    return bodies


def test_layer_yaml_parses() -> None:
    doc = yaml.safe_load(_LAYER.read_text(encoding="utf-8"))
    assert "mmdebstrap" in doc
    assert isinstance(doc["mmdebstrap"]["customize-hooks"], list)


def test_the_image_rewrites_no_file_the_deb_ships_as_a_conffile() -> None:
    """The image installs the .deb, so a copy of one of its conffiles written
    afterwards leaves dpkg seeing it as modified - and the first update that
    changes that file stops at a conffile prompt on every imaged station."""
    build = (_LAYER.parents[2] / "build-deb.sh").read_text(encoding="utf-8")
    listed = build[build.index("printf '%s\\n'") : build.index('"$STAGE/DEBIAN/conffiles"')]
    conffiles = re.findall(r"(/etc/\S+)", listed)
    assert conffiles, "build-deb.sh declares no conffiles"
    hooks = "\n".join(_customize_hooks())
    assert "apt-get install -y --no-install-recommends /tmp/openfollow.deb" in hooks
    for path in conffiles:
        assert path not in hooks, f"the image writes {path}, which the .deb owns"


def test_parted_is_in_the_package_list() -> None:
    doc = yaml.safe_load(_LAYER.read_text(encoding="utf-8"))
    assert "parted" in doc["mmdebstrap"]["packages"]


def _mount_nvme_hook() -> str:
    hooks = [h for h in _customize_hooks() if "openfollow-mount-nvme.sh" in h]
    assert len(hooks) == 1, "expected exactly one NVMe mount hook"
    return hooks[0]


def test_mount_nvme_script_shebang_at_column_zero() -> None:
    # The shell body the device runs starts where YAML's block scalar stripped
    # the layer indentation; a stray indent would make #!/bin/sh inert.
    body = _heredoc_scripts(_mount_nvme_hook())[0]
    assert body.startswith("#!/bin/sh\n")


def _sh_n(body: str, tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    path.write_text(body + "\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True)
    assert proc.returncode == 0, f"sh -n failed:\n{proc.stderr}\n---\n{body}"


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
def test_every_heredoc_script_is_sh_syntax_clean(tmp_path: Path) -> None:
    scripts = [body for hook in _customize_hooks() for body in _heredoc_scripts(hook)]
    # The growroot + mount-nvme hooks each ship one script.
    assert len(scripts) >= 2
    for i, body in enumerate(scripts):
        _sh_n(body, tmp_path, f"script_{i}.sh")


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
def test_heredoc_carrying_hook_wrappers_are_sh_syntax_clean(tmp_path: Path) -> None:
    # The outer customize-hook shell (the cat/chmod/ln wrapper around the
    # heredocs) runs in the build chroot – it must parse too.
    wrappers = [h for h in _customize_hooks() if "<<'" in h]
    assert len(wrappers) >= 2
    for i, hook in enumerate(wrappers):
        _sh_n(hook, tmp_path, f"wrapper_{i}.sh")


def test_mount_nvme_unit_is_presence_gated_and_ordered_before_app() -> None:
    hook = _mount_nvme_hook()
    # Empty slot -> systemd skips the unit cleanly instead of failing.
    assert "ConditionPathExistsGlob=/dev/nvme*" in hook
    # Storage is ready before the kiosk app starts.
    assert "Before=openfollow.service" in hook
    # nofail keeps a later drive removal from blocking boot.
    assert "nofail" in hook


def test_mount_nvme_never_reformats_existing_data() -> None:
    body = _heredoc_scripts(_mount_nvme_hook())[0]
    # The format path is gated on a truly-blank disk: zero partitions AND no
    # wipefs signatures. A disk with data is left untouched.
    assert "wipefs --no-act" in body
    assert 'part_count" -eq 0' in body
    assert "leaving untouched" in body


def _keyboard_hook() -> str:
    hooks = [h for h in _customize_hooks() if "/etc/default/keyboard" in h]
    assert len(hooks) == 1, "expected exactly one keyboard hook"
    return hooks[0]


def _run_keyboard_hook(root: Path) -> None:
    subprocess.run(["sh", "-c", _keyboard_hook(), "hook", str(root)], check=True, timeout=10)


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
def test_the_image_gives_the_session_a_us_system_layout(tmp_path: Path) -> None:
    from openfollow.keyboard_layout import read_system_keyboard

    _run_keyboard_hook(tmp_path)
    assert read_system_keyboard(tmp_path / "etc" / "default" / "keyboard") == {
        "XKBMODEL": "pc105",
        "XKBLAYOUT": "us",
        "XKBVARIANT": "",
        "XKBOPTIONS": "",
    }


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
@pytest.mark.parametrize("existing", ['XKBLAYOUT="de"\n', "XKBLAYOUT=gb\n", "XKBLAYOUT='de'\n"])
def test_the_image_keeps_a_system_layout_the_base_set(tmp_path: Path, existing: str) -> None:
    target = tmp_path / "etc" / "default" / "keyboard"
    target.parent.mkdir(parents=True)
    target.write_text(existing)
    _run_keyboard_hook(tmp_path)
    assert target.read_text() == existing


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
@pytest.mark.parametrize("existing", ['XKBLAYOUT=""\n', "# no layout\n", ""])
def test_the_image_fills_in_a_system_file_without_a_layout(tmp_path: Path, existing: str) -> None:
    target = tmp_path / "etc" / "default" / "keyboard"
    target.parent.mkdir(parents=True)
    target.write_text(existing)
    _run_keyboard_hook(tmp_path)
    assert 'XKBLAYOUT="us"' in target.read_text()


def _sudoers_hook() -> str:
    hooks = [h for h in _customize_hooks() if "/etc/sudoers.d" in h]
    assert len(hooks) == 1, "expected exactly one sudoers hook"
    return hooks[0]


def _run_sudoers_hook(root: Path, bin_dir: Path, visudo_status: int) -> subprocess.CompletedProcess[str]:
    """Run the hook with a stand-in chroot that records its arguments and answers *visudo_status*.

    Like sudo's own check, the stand-in fails while a drop-in is not 0440.
    """
    calls = bin_dir / "chroot-calls"
    fake = bin_dir / "chroot"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" >> "{calls}"\n'
        'find "$1/etc/sudoers.d" -type f ! -perm 0440 | grep -q . && exit 1\n'
        f"exit {visudo_status}\n"
    )
    fake.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    return subprocess.run(
        ["sh", "-c", _sudoers_hook(), "hook", str(root)], env=env, capture_output=True, text=True, timeout=10
    )


def _image_root_with_rules(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    drop_ins = root / "etc" / "sudoers.d"
    drop_ins.mkdir(parents=True)
    for name, mode in (("010_pi-nopasswd", 0o644), ("90-build", 0o664), ("README", 0o440)):
        (drop_ins / name).write_text("openfollow ALL=(ALL) NOPASSWD: ALL\n")
        (drop_ins / name).chmod(mode)
    return root


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
def test_every_sudoers_drop_in_the_image_ships_is_0440(tmp_path: Path) -> None:
    """Whatever rpi-image-gen names its rule, sudo's own check must pass on the image."""
    root = _image_root_with_rules(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    proc = _run_sudoers_hook(root, bin_dir, visudo_status=0)

    assert proc.returncode == 0, proc.stderr
    modes = {path.name: path.stat().st_mode & 0o777 for path in (root / "etc" / "sudoers.d").iterdir()}
    assert modes == {"010_pi-nopasswd": 0o440, "90-build": 0o440, "README": 0o440}
    assert (bin_dir / "chroot-calls").read_text().splitlines() == [str(root), "visudo", "-c"]


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
def test_an_image_whose_sudo_configuration_fails_its_check_fails_the_build(tmp_path: Path) -> None:
    root = _image_root_with_rules(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    assert _run_sudoers_hook(root, bin_dir, visudo_status=3).returncode == 3
    assert (bin_dir / "chroot-calls").read_text().splitlines() == [str(root), "visudo", "-c"]


def _hook(marker: str) -> str:
    (hook,) = [h for h in _customize_hooks() if marker in h]
    return hook


def test_the_first_start_runs_behind_the_splash_and_once() -> None:
    hook = _hook("openfollow-first-start.service")
    splash = (_LAYER.parents[2] / "debian" / "splash.sh").read_text(encoding="utf-8")
    marker = "/var/lib/openfollow/first-start"

    assert f'touch "$1{marker}"' in hook and f'FIRST_START = "{marker}"' in splash
    assert f"ConditionPathExists={marker}" in hook
    # ExecStopPost also runs after a failure or a timeout, so no start repeats it.
    assert f"ExecStopPost=+/usr/bin/rm -f {marker}" in hook
    assert "Before=openfollow.service" in hook
    after = re.search(r"^ *After=(.*)$", hook, re.MULTILINE)
    assert after is not None
    assert {"openfollow-splash.service", "openfollow-mount-nvme.service"} <= set(after.group(1).split())


def _chroot_stub(tmp_path: Path) -> dict[str, str]:
    """A ``chroot`` that runs the command on the image root, without the owner only root can set."""
    stub = tmp_path / "bin" / "chroot"
    stub.parent.mkdir()
    stub.write_text(
        '#!/bin/sh\nroot=$1; shift\necho "$*" >> "$root/calls"\n'
        '[ "$1" = install ] || exit 0\nfor path; do case $path in /*) mkdir -p "$root$path" ;; esac; done\n'
    )
    stub.chmod(0o755)
    return {"PATH": f"{stub.parent}:/usr/bin:/bin"}


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
@pytest.mark.parametrize("names", [["n.onnx", "s.onnx"], []], ids=["models", "built-without-models"])
def test_the_image_has_the_models_in_place_without_a_second_copy(tmp_path: Path, names: list[str]) -> None:
    root = tmp_path / "root"
    bundled = root / "usr" / "share" / "openfollow" / "models"
    bundled.mkdir(parents=True)
    for name in names:
        (bundled / name).write_bytes(b"model")

    subprocess.run(
        ["sh", "-c", _hook("usr/share/openfollow/models"), "hook", str(root)],
        env=_chroot_stub(tmp_path),
        check=True,
        timeout=10,
    )

    placed = root / "var" / "lib" / "openfollow" / "yolo" / "models"
    assert sorted(path.name for path in placed.iterdir()) == names
    assert all((placed / name).samefile(bundled / name) for name in names)
    assert "-o openfollow -g openfollow" in (root / "calls").read_text()


def test_the_image_leaves_systemd_no_update_work_for_the_first_start() -> None:
    """A stamp older than ``/usr`` makes systemd rebuild the linker cache on the first start."""
    doc = yaml.safe_load(_LAYER.read_text(encoding="utf-8"))
    last = doc["mmdebstrap"]["cleanup-hooks"][-1]
    assert last.index("ldconfig") < last.index("touch")
    assert 'touch -d \'+1 day\' "$1/etc/.updated" "$1/var/.updated"' in last
