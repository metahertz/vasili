"""Unit tests for system_manager pure helpers (no hardware / git required)."""

import json

import system_manager as sm


# --------------------------------------------------------------------------
# parse_lsblk_disks
# --------------------------------------------------------------------------
LSBLK = json.dumps({
    "blockdevices": [
        {"name": "mmcblk0", "path": "/dev/mmcblk0", "type": "disk",
         "size": 31914983424, "model": None, "tran": None, "rm": True,
         "ro": False, "mountpoints": [None]},
        {"name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk",
         "size": 512110190592, "model": "WD Blue SN570", "tran": "nvme",
         "rm": False, "ro": False, "mountpoints": [None]},
        {"name": "sda", "path": "/dev/sda", "type": "disk",
         "size": 64023257088, "model": "Ultra USB", "tran": "usb",
         "rm": True, "ro": False, "mountpoints": ["/media/stick"]},
        {"name": "loop0", "path": "/dev/loop0", "type": "loop",
         "size": 1024, "mountpoints": [None]},
    ]
})


def test_parse_lsblk_marks_source_and_drops_loop():
    disks = sm.parse_lsblk_disks(LSBLK, "/dev/mmcblk0")
    paths = [d["path"] for d in disks]
    assert paths == ["/dev/mmcblk0", "/dev/nvme0n1", "/dev/sda"]  # loop dropped, sorted
    by_path = {d["path"]: d for d in disks}
    assert by_path["/dev/mmcblk0"]["is_source"] is True
    assert by_path["/dev/nvme0n1"]["is_source"] is False
    assert by_path["/dev/nvme0n1"]["tran"] == "nvme"
    assert by_path["/dev/nvme0n1"]["model"] == "WD Blue SN570"
    assert by_path["/dev/sda"]["mountpoints"] == ["/media/stick"]
    assert by_path["/dev/sda"]["removable"] is True


def test_parse_lsblk_handles_missing_source_and_bad_json():
    disks = sm.parse_lsblk_disks(LSBLK, None)
    assert all(d["is_source"] is False for d in disks)
    assert sm.parse_lsblk_disks("not json", "/dev/x") == []
    assert sm.parse_lsblk_disks("{}", None) == []


def test_human_bytes():
    assert sm._human_bytes(0) == "0 B"
    assert sm._human_bytes(1023) == "1023 B"
    assert sm._human_bytes(1024) == "1.0 KB"
    assert sm._human_bytes(512110190592).endswith("GB")


# --------------------------------------------------------------------------
# cmdline.txt rewrite
# --------------------------------------------------------------------------
def test_rewrite_root_partuuid_replaces_existing():
    line = ("console=serial0,115200 multipath=off dwc_otg.lpm_enable=0 "
            "console=tty1 root=PARTUUID=a1b2c3d4-02 rootfstype=ext4 rootwait")
    out = sm.rewrite_root_partuuid(line, "deadbeef-02")
    assert "root=PARTUUID=deadbeef-02" in out
    assert "a1b2c3d4-02" not in out
    # everything else preserved
    assert out.startswith("console=serial0,115200")
    assert out.endswith("rootwait")


def test_rewrite_root_partuuid_handles_plain_root():
    out = sm.rewrite_root_partuuid("root=/dev/mmcblk0p2 rootwait", "new-02")
    assert out == "root=PARTUUID=new-02 rootwait"


def test_rewrite_root_partuuid_noop_without_root():
    assert sm.rewrite_root_partuuid("quiet splash", "x-02") == "quiet splash"


# --------------------------------------------------------------------------
# fstab rewrite
# --------------------------------------------------------------------------
FSTAB = (
    "# a comment\n"
    "PARTUUID=11112222-01  /boot/firmware  vfat  defaults  0  1\n"
    "PARTUUID=11112222-02  /               ext4  defaults  0  0\n"
    "/swap.img  none  swap  sw  0  0\n"
)


def test_rewrite_fstab_partuuids():
    out = sm.rewrite_fstab_partuuids(FSTAB, "boot-01", "root-02")
    assert "PARTUUID=boot-01  /boot/firmware" in out
    assert "PARTUUID=root-02  /               ext4" in out
    # untouched lines preserved
    assert "# a comment" in out
    assert "/swap.img  none  swap" in out
    # original uuids gone from the mount lines
    assert "11112222-01" not in out
    assert "11112222-02" not in out
    assert out.endswith("\n")


def test_rewrite_fstab_preserves_lines_without_partuuid():
    txt = "LABEL=writable / ext4 defaults 0 1\n"
    assert sm.rewrite_fstab_partuuids(txt, "b", "r") == txt


# --------------------------------------------------------------------------
# partition path derivation + clone target validation
# --------------------------------------------------------------------------
def test_part_naming():
    mgr = sm.SystemManager()
    assert mgr._part("/dev/sda", 1) == "/dev/sda1"
    assert mgr._part("/dev/nvme0n1", 2) == "/dev/nvme0n1p2"
    assert mgr._part("/dev/mmcblk0", 1) == "/dev/mmcblk0p1"


def test_validate_clone_rejects_bad_and_source(monkeypatch):
    mgr = sm.SystemManager()
    # not a /dev path
    try:
        mgr._validate_clone_target("sdx", "sdx")
        assert False, "expected SystemTaskError"
    except sm.SystemTaskError:
        pass

    # refuse the running system disk
    monkeypatch.setattr(mgr, "root_disk", lambda: "/dev/mmcblk0")
    monkeypatch.setattr(sm.os.path, "exists", lambda p: True)
    try:
        mgr._validate_clone_target("/dev/mmcblk0", "mmcblk0")
        assert False, "expected refusal of system disk"
    except sm.SystemTaskError as e:
        assert "system disk" in str(e)


def test_validate_clone_confirm_mismatch(monkeypatch):
    mgr = sm.SystemManager()
    monkeypatch.setattr(mgr, "root_disk", lambda: "/dev/mmcblk0")
    monkeypatch.setattr(sm.os.path, "exists", lambda p: True)
    try:
        mgr._validate_clone_target("/dev/nvme0n1", "wrongname")
        assert False, "expected confirm mismatch"
    except sm.SystemTaskError as e:
        assert "confirmation" in str(e)
