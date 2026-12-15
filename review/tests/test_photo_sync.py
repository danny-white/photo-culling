"""Tests for ops/photo-sync (DAN-293).

Runs the real script against temp directories for T7, Mac, NAS destination, and
state dir, with system checks stubbed (matching review/tests/test_watch_ingest.py),
plus direct unit tests for every preflight check and edge case.

Run from the repo root:
    ./venv/bin/python -m unittest review/tests/test_photo_sync.py
"""
import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get("PHOTO_SYNC_SCRIPT", str(ROOT / "ops" / "photo-sync")))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    import photo_cull as pc  # noqa: E402
except ImportError:
    pc = None


def load_photo_sync():
    loader = importlib.machinery.SourceFileLoader("photo_sync_mod", str(SCRIPT))
    spec = importlib.util.spec_from_loader("photo_sync_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["photo_sync_mod"] = mod
    loader.exec_module(mod)
    return mod


ps = load_photo_sync()


class StubProbe(ps.SystemProbe):
    """Deterministic SystemProbe for unit testing preflight checks without touching the OS."""

    def __init__(self, responses=None, tcp_ok=True, free_bytes=500 * 1024**3):
        super().__init__(env={})
        self.responses = dict(responses or {})
        self.tcp_ok = tcp_ok
        self.free_bytes = free_bytes
        self.calls = []

    def run(self, default_path, name, args, timeout=5.0):
        key = (name, tuple(args))
        self.calls.append(key)
        if key in self.responses:
            val = self.responses[key]
            return val() if callable(val) else val
        if name in self.responses:
            val = self.responses[name]
            return val(args) if callable(val) else val
        return 1, "", f"unexpected call: {name} {args}"

    def tcp_probe(self, host, port, timeout=1.0):
        self.calls.append(("tcp_probe", (host, port)))
        if self.tcp_ok:
            return True, f"{host}:{port} reachable"
        return False, f"{host}:{port} timed out"

    def statvfs_free_bytes(self, path):
        self.calls.append(("statvfs", (str(path),)))
        return self.free_bytes

    def sleep(self, seconds):
        self.calls.append(("sleep", (seconds,)))


SAMPLE_HWPORTS = """
Hardware Port: USB 10/100/1000 LAN
Device: en8
Ethernet Address: f4:4d:ad:09:d1:47

Hardware Port: Thunderbolt Bridge
Device: bridge0
Ethernet Address: 36:88:76:3e:8c:40

Hardware Port: Wi-Fi
Device: en0
Ethernet Address: f4:d4:88:82:c6:c2
"""

SAMPLE_MOUNT_OK = """\
/dev/disk3s3s1 on / (apfs, sealed, local, read-only, journaled)
//GUEST:@192.168.1.7/Passport on /Volumes/Passport (smbfs, nodev, nosuid, noowners, mounted by danny)
/dev/disk4s1 on /Volumes/T7 (exfat, local, nodev, nosuid, noowners, noatime, fskit)
"""

SAMPLE_T7_PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>VolumeName</key>
    <string>T7</string>
    <key>VolumeUUID</key>
    <string>FE764A94-B5CB-3959-971D-1EE3810DEC6D</string>
</dict>
</plist>
"""


class PhotoSyncCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t7_vol = self.root / "T7"
        self.t7_root = self.t7_vol / "Pictures"
        self.mac_root = self.root / "MacPictures"
        self.dest_mount = self.root / "Passport"
        self.dest_root = self.dest_mount / "Pictures"
        self.state_dir = self.root / "state"
        self.stub_bin = self.root / "stub_bin"
        for d in (self.t7_root, self.mac_root, self.dest_root, self.stub_bin):
            d.mkdir(parents=True)

    @staticmethod
    def write_exec(path: Path, text: str) -> Path:
        path.write_text(text, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def add_photo(self, root: Path, year: str, folder: str, name: str, content: bytes = b"RAWDATA", mtime: int = 1700000000) -> Path:
        d = root / year / folder
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_bytes(content)
        os.utime(p, (mtime, mtime))
        return p

    def make_config(self, **overrides) -> ps.Config:
        kwargs = dict(
            state_dir=self.state_dir,
            t7_volume=self.t7_vol,
            t7_root=self.t7_root,
            t7_uuid="FE764A94-B5CB-3959-971D-1EE3810DEC6D",
            mac_root=self.mac_root,
            dest_mount=self.dest_mount,
            dest_root=self.dest_root,
            nas_ip="192.168.1.7",
            nas_port=445,
            home_router_mac="80:cc:9c:89:e5:26",
            min_free_pad_bytes=1024,
            rsync_bin=os.environ.get("PHOTO_SYNC_RSYNC_BIN", "/usr/bin/rsync" if os.access("/usr/bin/rsync", os.X_OK) else "rsync"),
            skip_env_checks=True,
        )
        kwargs.update(overrides)
        return ps.Config(**kwargs)

    def run_cli(self, *cli_args, skip_env_checks=True, env_extra=None):
        env = dict(os.environ)
        env.update({
            "HOME": str(self.root),
            "PHOTO_SYNC_STATE_DIR": str(self.state_dir),
            "PHOTO_SYNC_T7_VOLUME": str(self.t7_vol),
            "PHOTO_SYNC_T7_ROOT": str(self.t7_root),
            "PHOTO_SYNC_MAC_ROOT": str(self.mac_root),
            "PHOTO_SYNC_DEST_MOUNT": str(self.dest_mount),
            "PHOTO_SYNC_DEST_ROOT": str(self.dest_root),
            "PHOTO_SYNC_MIN_FREE_PAD_BYTES": "1024",
            "PHOTO_SYNC_SKIP_ENV_CHECKS": "1" if skip_env_checks else "0",
            "PHOTO_SYNC_NO_CAFFEINATE": "1",
        })
        if env_extra:
            env.update({k: str(v) for k, v in env_extra.items()})
        return subprocess.run(
            [sys.executable, str(SCRIPT), *cli_args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )

    def db_rows(self):
        conn = sqlite3.connect(str(self.state_dir / "state.db"))
        conn.row_factory = sqlite3.Row
        try:
            return {(r["source"], r["rel_path"]): dict(r) for r in conn.execute("SELECT * FROM files")}
        finally:
            conn.close()


class ExtensionSyncTests(unittest.TestCase):
    def test_extensions_match_photo_cull_all_extensions(self):
        if pc is not None:
            self.assertEqual(ps.ALL_EXTENSIONS, pc.ALL_EXTENSIONS)
        self.assertEqual(
            ps.ALL_EXTENSIONS,
            {
                ".arw", ".cr2", ".cr3", ".nef", ".raf", ".rw2", ".dng", ".orf", ".pef", ".srw",
                ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff",
            },
        )
        self.assertTrue(ps.is_photo_filename("DSC05308.ARW"))
        self.assertTrue(ps.is_photo_filename("IMG_0001.heic"))
        self.assertTrue(ps.is_photo_filename("photo.Cr3"))
        self.assertFalse(ps.is_photo_filename("._DSC05308.ARW"))
        self.assertFalse(ps.is_photo_filename(".DS_Store"))
        self.assertFalse(ps.is_photo_filename("DSC05308.xmp"))
        self.assertFalse(ps.is_photo_filename("CLIP0001.MP4"))
        self.assertFalse(ps.is_photo_filename("CLIP0001.MOV"))


class PreflightCheckTests(PhotoSyncCase):
    def _healthy_probe(self, dest_mount=None, t7_vol=None):
        dm = str(dest_mount or self.dest_mount)
        tv = str(t7_vol or self.t7_vol)
        mount_out = (
            f"//GUEST:@192.168.1.7/Passport on {dm} (smbfs, nodev, nosuid, noowners, mounted by danny)\n"
            f"/dev/disk4s1 on {tv} (exfat, local, nodev, nosuid, noowners, noatime, fskit)\n"
        )
        return StubProbe(
            responses={
                ("mount", ()): (0, mount_out, ""),
                ("ifconfig", ("-l",)): (0, "lo0 en0 en8 utun0", ""),
                ("ifconfig", ("en0",)): (0, "en0: flags=8863\n\tstatus: inactive\n", ""),
                ("ifconfig", ("en8",)): (0, "en8: flags=8863\n\tinet 192.168.1.88 netmask 0xffffff00\n\tstatus: active\n", ""),
                ("ipconfig", ("getoption", "en8", "router")): (0, "192.168.1.1\n", ""),
                ("arp", ("-n", "192.168.1.1")): (0, "? (192.168.1.1) at 80:cc:9c:89:e5:26 on en8 ifscope [ethernet]\n", ""),
                ("route", ("-n", "get", "192.168.1.7")): (0, "   route to: 192.168.1.7\n  interface: en8\n", ""),
                ("networksetup", ("-listallhardwareports",)): (0, SAMPLE_HWPORTS, ""),
                ("diskutil", ("info", "-plist", tv)): (0, SAMPLE_T7_PLIST, ""),
            },
            tcp_ok=True,
            free_bytes=500 * 1024**3,
        )

    def test_all_checks_pass_on_home_ethernet(self):
        cfg = self.make_config(skip_env_checks=False, min_free_pad_bytes=10 * 1024**3)
        probe = self._healthy_probe()
        checks = ps.run_env_checks(cfg, probe, source_filter="all", lock_result=ps.CheckResult(True, "ok"))
        checks["free_space"] = ps.check_free_space(cfg, probe, planned_bytes=100 * 1024**3, passport_ok=checks["passport"].ok)
        for name, res in checks.items():
            self.assertTrue(res.ok, f"{name} failed: {res.detail}")

    def test_wifi_only_is_rejected(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.responses[("route", ("-n", "get", "192.168.1.7"))] = (0, "  interface: en0\n", "")
        probe.responses[("ifconfig", ("en0",))] = (0, "en0: flags=8863\n\tinet 192.168.1.50\n\tstatus: active\n", "")
        res = ps.check_ethernet(cfg, probe)
        self.assertFalse(res.ok)
        self.assertIn("Wi-Fi", res.detail)

    def test_tailscale_utun_is_rejected(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.responses[("route", ("-n", "get", "192.168.1.7"))] = (0, "  interface: utun4\n", "")
        res = ps.check_ethernet(cfg, probe)
        self.assertFalse(res.ok)
        self.assertIn("utun4", res.detail)

    def test_thunderbolt_bridge_is_rejected(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.responses[("route", ("-n", "get", "192.168.1.7"))] = (0, "  interface: bridge0\n", "")
        res = ps.check_ethernet(cfg, probe)
        self.assertFalse(res.ok)

    def test_inactive_ethernet_is_rejected(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.responses[("ifconfig", ("en8",))] = (0, "en8: flags=8863\n\tstatus: inactive\n", "")
        res = ps.check_ethernet(cfg, probe)
        self.assertFalse(res.ok)
        self.assertIn("not active", res.detail)

    def test_away_from_home_router_mac_mismatch_is_rejected(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.responses[("arp", ("-n", "192.168.1.1"))] = (0, "? (192.168.1.1) at aa:bb:cc:dd:ee:ff on en8\n", "")
        probe.responses[("ping", ("-c", "1", "-t", "2", "192.168.1.1"))] = (0, "", "")
        res = ps.check_home_lan(cfg, probe)
        self.assertFalse(res.ok)
        self.assertIn("not on home LAN", res.detail)

    def test_mac_normalization_strips_leading_zeros(self):
        cfg = self.make_config(skip_env_checks=False, home_router_mac="80:cc:0c:09:e5:06")
        probe = self._healthy_probe()
        probe.responses[("arp", ("-n", "192.168.1.1"))] = (0, "? (192.168.1.1) at 80:cc:c:9:e5:6 on en8\n", "")
        res = ps.check_home_lan(cfg, probe)
        self.assertTrue(res.ok, res.detail)

    def test_passport_unmounted_fails_without_touching_vfs(self):
        # Point dest_mount at a non-existent path; check_passport must reject via mount table first.
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        mounts = ps.parse_mount_table("/dev/disk3s3s1 on / (apfs, local)\n")
        with mock.patch.object(Path, "is_dir", side_effect=AssertionError("must not stat unmounted Passport!")):
            res = ps.check_passport(cfg, probe, mounts=mounts)
        self.assertFalse(res.ok)
        self.assertIn("not mounted", res.detail)

    def test_passport_stale_mount_fails_on_port_445_without_stat(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        probe.tcp_ok = False
        mounts = ps.parse_mount_table(
            f"//GUEST:@192.168.1.7/Passport on {self.dest_mount} (smbfs, nodev, nosuid)\n"
        )
        with mock.patch.object(Path, "is_dir", side_effect=AssertionError("must not stat when port 445 unreachable!")):
            res = ps.check_passport(cfg, probe, mounts=mounts)
        self.assertFalse(res.ok)
        self.assertIn("445", res.detail)

    def test_different_drive_named_t7_rejected_by_uuid(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        wrong_plist = SAMPLE_T7_PLIST.replace("FE764A94-B5CB-3959-971D-1EE3810DEC6D", "11111111-2222-3333-4444-555555555555")
        probe.responses[("diskutil", ("info", "-plist", str(self.t7_vol)))] = (0, wrong_plist, "")
        mounts = ps.parse_mount_table(f"/dev/disk4s1 on {self.t7_vol} (exfat, local)\n")
        res = ps.check_t7_drive(cfg, probe, source_filter="all", mounts=mounts)
        self.assertFalse(res.ok)
        self.assertIn("UUID mismatch", res.detail)

    def test_t7_check_skipped_when_source_mac(self):
        cfg = self.make_config(skip_env_checks=False)
        probe = self._healthy_probe()
        res = ps.check_t7_drive(cfg, probe, source_filter="mac", mounts={})
        self.assertTrue(res.ok)
        self.assertTrue(res.skipped)

    def test_free_space_requires_planned_plus_buffer(self):
        cfg = self.make_config(min_free_pad_bytes=10 * 1024**3)
        probe = StubProbe(free_bytes=15 * 1024**3)
        self.assertTrue(ps.check_free_space(cfg, probe, planned_bytes=5 * 1024**3, passport_ok=True).ok)
        self.assertFalse(ps.check_free_space(cfg, probe, planned_bytes=6 * 1024**3, passport_ok=True).ok)

    def test_cli_exits_2_when_checks_fail_via_stub_bin(self):
        # Stub mount/ifconfig/route/networksetup/diskutil so route returns Wi-Fi (en0).
        self.write_exec(self.stub_bin / "mount", f"#!/usr/bin/env bash\necho '//GUEST:@192.168.1.7/Passport on {self.dest_mount} (smbfs, nodev)'\necho '/dev/disk4s1 on {self.t7_vol} (exfat, local)'\n")
        self.write_exec(self.stub_bin / "ifconfig", "#!/usr/bin/env bash\nif [ \"$1\" = -l ]; then echo 'en0'; else echo 'inet 192.168.1.50'; echo 'status: active'; fi\n")
        self.write_exec(self.stub_bin / "ipconfig", "#!/usr/bin/env bash\necho '192.168.1.1'\n")
        self.write_exec(self.stub_bin / "arp", "#!/usr/bin/env bash\necho '? (192.168.1.1) at 80:cc:9c:89:e5:26 on en0'\n")
        self.write_exec(self.stub_bin / "route", "#!/usr/bin/env bash\necho '  interface: en0'\n")
        self.write_exec(self.stub_bin / "networksetup", f"#!/usr/bin/env bash\ncat <<'EOF'\n{SAMPLE_HWPORTS}\nEOF\n")
        self.write_exec(self.stub_bin / "diskutil", f"#!/usr/bin/env bash\ncat <<'EOF'\n{SAMPLE_T7_PLIST}\nEOF\n")

        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.ARW", b"abc")
        r = self.run_cli("run", "--json", skip_env_checks=False, env_extra={
            "PHOTO_SYNC_STUB_BIN": str(self.stub_bin),
            "PHOTO_SYNC_STUB_TCP_OK": "1",
        })
        self.assertEqual(r.returncode, ps.EXIT_CHECKS_FAILED, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertFalse(data["checks"]["items"]["ethernet"]["ok"])
        self.assertTrue(data["checks"]["items"]["home_lan"]["ok"])
        self.assertFalse((self.dest_root / "2026" / "2026-12-04").exists())


class PlanRunAndVerifyTests(PhotoSyncCase):
    def test_dry_run_plan_writes_nothing_and_filters_scope(self):
        # Included: YYYY/YYYY-MM-DD direct photos (case-insensitive extensions)
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.ARW", b"a" * 100)
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00002.jpg", b"b" * 200)
        # Excluded files in shoot folder
        self.add_photo(self.t7_root, "2026", "2026-12-04", "._DSC00001.ARW", b"appledouble")
        self.add_photo(self.t7_root, "2026", "2026-12-04", ".DS_Store", b"dsstore")
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.xmp", b"sidecar")
        self.add_photo(self.t7_root, "2026", "2026-12-04", "CLIP0001.MP4", b"video")
        # Excluded nested subfolder inside YYYY-MM-DD
        sub = self.t7_root / "2026" / "2026-12-04" / "nested"
        sub.mkdir()
        (sub / "NESTED.ARW").write_bytes(b"nested")
        # Excluded top-level YYYY-MM-DD and LR Sync Destination under Mac Pictures
        (self.mac_root / "2026-12-05").mkdir()
        (self.mac_root / "2026-12-05" / "TOPLEVEL.ARW").write_bytes(b"top")
        (self.mac_root / "LR Sync Destination").mkdir()
        (self.mac_root / "LR Sync Destination" / "LR.ARW").write_bytes(b"lr")
        # Included Mac folder: already on NAS with same size -> adopt
        self.add_photo(self.mac_root, "2026", "2026-10-01", "DSC01000.ARW", b"x" * 50)
        self.add_photo(self.dest_root, "2026", "2026-10-01", "DSC01000.ARW", b"y" * 50)

        # Test both `plan` and `--dry-run` alias
        for cmd in (("plan", "--json"), ("--dry-run", "--json"), ("run", "--dry-run", "--json")):
            r = self.run_cli(*cmd)
            self.assertEqual(r.returncode, ps.EXIT_OK, r.stderr + r.stdout)
            data = json.loads(r.stdout)
            self.assertEqual(data["mode"], "plan")
            self.assertEqual(data["plan"]["copy_files"], 2)
            self.assertEqual(data["plan"]["copy_bytes"], 300)
            self.assertEqual(data["plan"]["adopt_files"], 1)
            self.assertEqual(data["plan"]["conflict_files"], 0)
            # Wrote nothing: state dir was not even created, dest folder for 2026-12-04 not created
            self.assertFalse(self.state_dir.exists())
            self.assertFalse((self.dest_root / "2026" / "2026-12-04").exists())

    def test_run_copies_verifies_preserves_mtime_and_second_run_skips_nas_readdir(self):
        cam_mtime = 1712345678
        c1 = b"photo-one-" * 100
        c2 = b"photo-two-" * 200
        self.add_photo(self.mac_root, "2026", "2026-06-09", "DSC00001.ARW", c1, mtime=cam_mtime)
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00002.ARW", c2, mtime=cam_mtime + 60)
        # Pre-existing identical-size file -> adopted
        self.add_photo(self.mac_root, "2026", "2026-10-01", "DSC00099.ARW", b"same-size", mtime=cam_mtime)
        self.add_photo(self.dest_root, "2026", "2026-10-01", "DSC00099.ARW", b"same-size", mtime=cam_mtime)

        r1 = self.run_cli("run", "--json")
        self.assertEqual(r1.returncode, ps.EXIT_OK, r1.stderr + r1.stdout)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["results"]["copied_files"], 2)
        self.assertEqual(d1["results"]["adopted_files"], 1)
        self.assertEqual(d1["results"]["skipped_files"], 0)
        self.assertEqual(d1["plan"]["nas_folders_listed"], 3)

        # Folders processed in date order
        self.assertEqual(
            [f["folder"] for f in d1["plan"]["folders"]],
            ["2026-06-09", "2026-10-01", "2026-12-04"],
        )

        # Destination files match content and preserve camera mtime
        dst1 = self.dest_root / "2026" / "2026-06-09" / "DSC00001.ARW"
        dst2 = self.dest_root / "2026" / "2026-12-04" / "DSC00002.ARW"
        self.assertEqual(dst1.read_bytes(), c1)
        self.assertEqual(dst2.read_bytes(), c2)
        self.assertEqual(int(dst1.stat().st_mtime), cam_mtime)
        self.assertEqual(int(dst2.stat().st_mtime), cam_mtime + 60)

        # State DB recorded SHA-256 for copied files and adopted status
        rows = self.db_rows()
        self.assertEqual(rows[("mac", "2026/2026-06-09/DSC00001.ARW")]["status"], "copied")
        self.assertEqual(
            rows[("mac", "2026/2026-06-09/DSC00001.ARW")]["sha256"],
            hashlib.sha256(c1).hexdigest(),
        )
        self.assertEqual(rows[("t7", "2026/2026-12-04/DSC00002.ARW")]["status"], "copied")
        self.assertEqual(rows[("mac", "2026/2026-10-01/DSC00099.ARW")]["status"], "adopted")
        self.assertIsNone(rows[("mac", "2026/2026-10-01/DSC00099.ARW")]["sha256"])

        # last-run.json and log written
        self.assertTrue((self.state_dir / "last-run.json").exists())
        self.assertTrue((self.state_dir / "photo-sync.log").exists())

        # Second run straight after: copies nothing and lists 0 NAS folders!
        r2 = self.run_cli("run", "--json")
        self.assertEqual(r2.returncode, ps.EXIT_OK, r2.stderr + r2.stdout)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["results"]["copied_files"], 0)
        self.assertEqual(d2["results"]["adopted_files"], 0)
        self.assertEqual(d2["results"]["skipped_files"], 3)
        self.assertEqual(d2["plan"]["nas_folders_listed"], 0)

        # Also verify build_plan directly never calls nas_lister on fully recorded folders
        cfg = self.make_config()
        conn = ps.open_db_ro(cfg.db_path)
        try:
            recorded = ps.load_recorded_files(conn)
        finally:
            conn.close()
        listed = []
        plan = ps.build_plan(cfg, recorded=recorded, source_filter="all", nas_lister=lambda p: (listed.append(p), {})[1])
        self.assertEqual(listed, [])
        self.assertEqual(plan.nas_folders_listed, 0)

    def test_deleting_state_db_re_adopts_files_without_recopying(self):
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.ARW", b"hello" * 50)
        self.assertEqual(self.run_cli("run").returncode, ps.EXIT_OK)

        # Delete state.db
        (self.state_dir / "state.db").unlink()
        r = self.run_cli("run", "--json")
        self.assertEqual(r.returncode, ps.EXIT_OK, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        self.assertEqual(d["results"]["copied_files"], 0)
        self.assertEqual(d["results"]["adopted_files"], 1)

    def test_conflict_including_zero_byte_nas_file_is_reported_and_never_overwritten(self):
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC05997.ARW", b"REAL-PHOTO-BYTES")
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC05998.ARW", b"OTHER-GOOD-PHOTO")
        # 0-byte file on NAS!
        nas_zero = self.add_photo(self.dest_root, "2026", "2026-12-05", "DSC05997.ARW", b"")

        # Also a non-zero different-size conflict
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC05999.ARW", b"1234567890")
        nas_diff = self.add_photo(self.dest_root, "2026", "2026-12-05", "DSC05999.ARW", b"12345")

        r = self.run_cli("run", "--json")
        self.assertEqual(r.returncode, ps.EXIT_CONFLICT, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        self.assertEqual(d["results"]["copied_files"], 1)  # DSC05998 copied cleanly
        self.assertEqual(d["results"]["conflict_files"], 2)
        # Conflicting NAS files were left untouched!
        self.assertEqual(nas_zero.read_bytes(), b"")
        self.assertEqual(nas_diff.read_bytes(), b"12345")
        self.assertEqual((self.dest_root / "2026" / "2026-12-05" / "DSC05998.ARW").read_bytes(), b"OTHER-GOOD-PHOTO")

    def test_source_changed_after_sync_is_reported_and_not_copied(self):
        src = self.add_photo(self.mac_root, "2026", "2026-06-09", "DSC00001.ARW", b"original-bytes", mtime=1700000000)
        self.assertEqual(self.run_cli("run").returncode, ps.EXIT_OK)

        # Modify source file
        src.write_bytes(b"modified-bytes-longer")
        os.utime(src, (1700009999, 1700009999))

        r = self.run_cli("run", "--json")
        self.assertEqual(r.returncode, ps.EXIT_CONFLICT, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        self.assertEqual(d["results"]["copied_files"], 0)
        self.assertEqual(d["results"]["source_changed_files"], 1)
        self.assertEqual(d["plan"]["nas_folders_listed"], 0)
        # NAS file was NOT overwritten
        self.assertEqual((self.dest_root / "2026" / "2026-06-09" / "DSC00001.ARW").read_bytes(), b"original-bytes")

        # Subsequent run still reports source_changed (exit 3) without touching NAS
        r2 = self.run_cli("run", "--json")
        self.assertEqual(r2.returncode, ps.EXIT_CONFLICT)
        self.assertEqual(json.loads(r2.stdout)["results"]["source_changed_files"], 1)

    def test_interrupted_mid_folder_leaves_no_partial_and_next_run_finishes_remaining(self):
        # 3 files in one folder; stub rsync copies only the first file, then fails (simulating Ethernet unplug).
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC00001.ARW", b"one" * 100)
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC00002.ARW", b"two" * 100)
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC00003.ARW", b"three" * 100)

        flaky_rsync = self.write_exec(
            self.stub_bin / "flaky-rsync",
            """#!/usr/bin/env python3
import os, shutil, sys
files_from = None
for arg in sys.argv[1:]:
    if arg.startswith("--files-from="):
        files_from = arg.split("=", 1)[1]
src_dir, dst_dir = sys.argv[-2], sys.argv[-1]
names = [ln.strip() for ln in open(files_from) if ln.strip()]
# Copy only the first file completely, then abort as if Ethernet unplugged
first = names[0]
shutil.copy2(os.path.join(src_dir, first), os.path.join(dst_dir, first))
sys.stderr.write("rsync: connection unexpectedly closed\\n")
sys.exit(30)
""",
        )

        r1 = self.run_cli("run", "--json", env_extra={"PHOTO_SYNC_RSYNC_BIN": str(flaky_rsync)})
        self.assertEqual(r1.returncode, ps.EXIT_ERROR, r1.stderr + r1.stdout)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["results"]["folders_failed"], 1)
        dest_dir = self.dest_root / "2026" / "2026-12-05"
        self.assertEqual(sorted(p.name for p in dest_dir.iterdir()), ["DSC00001.ARW"])

        # Next run with real rsync: adopts DSC00001 and copies ONLY DSC00002 and DSC00003!
        r2 = self.run_cli("run", "--json")
        self.assertEqual(r2.returncode, ps.EXIT_OK, r2.stderr + r2.stdout)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["plan"]["adopt_files"], 1)
        self.assertEqual(d2["plan"]["copy_files"], 2)
        self.assertEqual(d2["results"]["adopted_files"], 1)
        self.assertEqual(d2["results"]["copied_files"], 2)
        self.assertEqual(
            sorted(p.name for p in dest_dir.iterdir()),
            ["DSC00001.ARW", "DSC00002.ARW", "DSC00003.ARW"],
        )

    def test_verify_failure_records_verify_failed_exits_1_and_never_auto_adopts(self):
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.ARW", b"AAAA1234")
        # Stub rsync writes corrupted bytes of the SAME size!
        corrupt_rsync = self.write_exec(
            self.stub_bin / "corrupt-rsync",
            """#!/usr/bin/env python3
import os, sys
files_from = [a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--files-from=")][0]
dst_dir = sys.argv[-1]
for name in [ln.strip() for ln in open(files_from) if ln.strip()]:
    with open(os.path.join(dst_dir, name), "wb") as fh:
        fh.write(b"ZZZZ9999")
sys.exit(0)
""",
        )
        r1 = self.run_cli("run", "--json", env_extra={"PHOTO_SYNC_RSYNC_BIN": str(corrupt_rsync)})
        self.assertEqual(r1.returncode, ps.EXIT_ERROR, r1.stderr + r1.stdout)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["results"]["verify_failed_files"], 1)
        self.assertEqual(self.db_rows()[("t7", "2026/2026-12-04/DSC00001.ARW")]["status"], "verify_failed")

        # Next run MUST NOT silently adopt the corrupt same-size NAS file!
        r2 = self.run_cli("plan", "--json")
        self.assertEqual(r2.returncode, ps.EXIT_CONFLICT, r2.stderr + r2.stdout)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["plan"]["adopt_files"], 0)
        self.assertEqual(d2["plan"]["conflict_files"], 1)

    def test_already_running_lock_exits_4_for_check_plan_and_run(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / "photo-sync.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, b"pid=99999 started_at=2026-12-06T00:00:00+00:00\n")

        for sub in ("check", "plan", "run"):
            r = self.run_cli(sub, "--json")
            self.assertEqual(r.returncode, ps.EXIT_ALREADY_RUNNING, f"{sub}: {r.stdout} {r.stderr}")
            data = json.loads(r.stdout)
            self.assertFalse(data["checks"]["items"]["not_running"]["ok"])

        # status still exits 0 and reports running=True
        rs = self.run_cli("status", "--json")
        self.assertEqual(rs.returncode, ps.EXIT_OK)
        self.assertTrue(json.loads(rs.stdout)["running"])

    def test_source_folder_and_verify_size_flags(self):
        self.add_photo(self.t7_root, "2026", "2026-12-04", "A.ARW", b"aaa")
        self.add_photo(self.t7_root, "2026", "2026-12-05", "B.ARW", b"bbb")
        self.add_photo(self.mac_root, "2026", "2026-06-09", "C.ARW", b"ccc")

        # Filter to --source t7 --folder 2026-12-04 --verify size
        r = self.run_cli("run", "--source", "t7", "--folder", "2026-12-04", "--verify", "size", "--json")
        self.assertEqual(r.returncode, ps.EXIT_OK, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        self.assertEqual(d["results"]["copied_files"], 1)
        self.assertTrue((self.dest_root / "2026" / "2026-12-04" / "A.ARW").exists())
        self.assertFalse((self.dest_root / "2026" / "2026-12-05").exists())
        self.assertFalse((self.dest_root / "2026" / "2026-06-09").exists())
        self.assertIsNone(self.db_rows()[("t7", "2026/2026-12-04/A.ARW")]["sha256"])

        # Status reports recorded totals
        rs = self.run_cli("status", "--json")
        self.assertEqual(rs.returncode, ps.EXIT_OK)
        sd = json.loads(rs.stdout)
        self.assertEqual(sd["totals"]["files"], 1)
        self.assertEqual(sd["totals"]["runs"], 1)
        self.assertEqual(sd["totals"]["by_status"]["copied"]["files"], 1)

    def test_rsync_command_never_uses_a_or_partial(self):
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00001.ARW", b"hello")
        args_log = self.root / "rsync_args.txt"
        real_rsync = os.environ.get("PHOTO_SYNC_RSYNC_BIN", "/usr/bin/rsync" if os.access("/usr/bin/rsync", os.X_OK) else "rsync")
        spy = self.write_exec(
            self.stub_bin / "spy-rsync",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {args_log}\nexec {real_rsync} \"$@\"\n",
        )
        r = self.run_cli("run", env_extra={"PHOTO_SYNC_RSYNC_BIN": str(spy)})
        self.assertEqual(r.returncode, ps.EXIT_OK, r.stderr + r.stdout)
        argv = args_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("-rt", argv)
        self.assertIn("--ignore-existing", argv)
        self.assertIn("--exclude=._*", argv)
        self.assertIn("--exclude=.DS_Store", argv)
        self.assertIn("--timeout=120", argv)
        self.assertTrue(any(a.startswith("--files-from=") for a in argv))
        self.assertNotIn("-a", argv)
        self.assertNotIn("--partial", argv)

    def test_insufficient_free_space_stops_plan_and_run_and_preserves_last_ok(self):
        self.add_photo(self.t7_root, "2026", "2026-12-04", "A.ARW", b"x" * 500)
        # First run succeeds
        r_ok = self.run_cli("run", "--json")
        self.assertEqual(r_ok.returncode, ps.EXIT_OK)
        ok_data = json.loads(r_ok.stdout)
        self.assertIsNotNone(ok_data["last_ok_at"])
        self.assertIsNotNone(ok_data["last_file_at"])

        # Add another file, simulate low free space
        self.add_photo(self.t7_root, "2026", "2026-12-05", "B.ARW", b"y" * 2000)
        r_plan = self.run_cli("plan", "--json", env_extra={"PHOTO_SYNC_STUB_FREE_BYTES": "2500"})
        self.assertEqual(r_plan.returncode, ps.EXIT_CHECKS_FAILED)
        self.assertFalse(json.loads(r_plan.stdout)["checks"]["items"]["free_space"]["ok"])

        r_run = self.run_cli("run", "--json", env_extra={"PHOTO_SYNC_STUB_FREE_BYTES": "2500"})
        self.assertEqual(r_run.returncode, ps.EXIT_CHECKS_FAILED)
        self.assertFalse((self.dest_root / "2026" / "2026-12-05").exists())
        run_data = json.loads(r_run.stdout)
        self.assertEqual(run_data["state"], "skipped")
        self.assertEqual(run_data["last_ok_at"], ok_data["last_ok_at"])
        self.assertEqual(run_data["last_file_at"], ok_data["last_file_at"])

    def test_status_on_fresh_state_dir_writes_nothing(self):
        r = self.run_cli("status", "--json")
        self.assertEqual(r.returncode, ps.EXIT_OK)
        data = json.loads(r.stdout)
        self.assertFalse(data["running"])
        self.assertEqual(data["totals"]["files"], 0)
        self.assertIsNone(data["last_run"])
        self.assertFalse(self.state_dir.exists())

    def test_repeatable_folder_filter_and_case_insensitive_conflict(self):
        self.add_photo(self.mac_root, "2026", "2026-06-09", "DSC00001.ARW", b"123456")
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00002.ARW", b"abcdef")
        self.add_photo(self.t7_root, "2026", "2026-12-05", "DSC00003.ARW", b"zzzzzz")
        # Case-only collision on NAS with different size -> conflict, not copy!
        self.add_photo(self.dest_root, "2026", "2026-12-04", "dsc00002.arw", b"ab")

        r = self.run_cli("plan", "--folder", "2026-06-09", "--folder", "2026-12-04", "--json")
        self.assertEqual(r.returncode, ps.EXIT_CONFLICT, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        self.assertEqual(d["plan"]["copy_files"], 1)
        self.assertEqual(d["plan"]["conflict_files"], 1)
        self.assertEqual([f["folder"] for f in d["plan"]["folders"]], ["2026-06-09", "2026-12-04"])

    def test_per_folder_report_printed_in_run_and_status(self):
        self.add_photo(self.mac_root, "2026", "2026-06-09", "A.ARW", b"1" * 100)
        self.add_photo(self.mac_root, "2026", "2026-10-01", "B.ARW", b"2" * 50)
        self.add_photo(self.dest_root, "2026", "2026-10-01", "B.ARW", b"2" * 50)
        self.add_photo(self.t7_root, "2026", "2026-12-05", "C.ARW", b"3" * 80)
        self.add_photo(self.dest_root, "2026", "2026-12-05", "C.ARW", b"")  # 0-byte conflict

        r_run = self.run_cli("run")
        self.assertEqual(r_run.returncode, ps.EXIT_CONFLICT, r_run.stderr + r_run.stdout)
        self.assertIn("[CLEAN] 2026/2026-06-09 (mac): 1 copied (100 B, sha256)", r_run.stdout)
        self.assertIn("[CLEAN] 2026/2026-10-01 (mac): 1 adopted (50 B, size-only)", r_run.stdout)
        self.assertIn("[ISSUE] 2026/2026-12-05 (t7): 1 conflict", r_run.stdout)

        r_status = self.run_cli("status")
        self.assertEqual(r_status.returncode, ps.EXIT_OK, r_status.stderr + r_status.stdout)
        self.assertIn("Folders recorded:", r_status.stdout)
        self.assertIn("[CLEAN] 2026/2026-06-09 (mac): 1 sha256-verified (100 B)", r_status.stdout)
        self.assertIn("[CLEAN] 2026/2026-10-01 (mac): 1 adopted/size-only (50 B)", r_status.stdout)
        self.assertIn("[ISSUE] 2026/2026-12-05 (t7): 1 issue(s)", r_status.stdout)

        r_status_json = self.run_cli("status", "--json")
        self.assertEqual(r_status_json.returncode, ps.EXIT_OK)
        folders = json.loads(r_status_json.stdout)["totals"]["folders"]
        self.assertEqual([(f["rel_folder"], f["clean"]) for f in folders], [
            ("2026/2026-06-09", True),
            ("2026/2026-10-01", True),
            ("2026/2026-12-05", False),
        ])


class TransferProgressTests(PhotoSyncCase):
    def test_run_reports_transfer_counters_equal_to_plan(self):
        self.add_photo(self.mac_root, "2026", "2026-06-09", "DSC00001.ARW", b"a" * 1000)
        self.add_photo(self.mac_root, "2026", "2026-06-09", "DSC00002.ARW", b"b" * 500)
        self.add_photo(self.t7_root, "2026", "2026-12-04", "DSC00003.ARW", b"c" * 300)
        r = self.run_cli("run", "--json")
        self.assertEqual(r.returncode, ps.EXIT_OK, r.stderr + r.stdout)
        d = json.loads(r.stdout)
        res = d["results"]
        self.assertEqual(res["transferred_files"], d["plan"]["copy_files"])
        self.assertEqual(res["transferred_bytes"], d["plan"]["copy_bytes"])
        self.assertEqual(res["transferred_files"], 3)
        self.assertEqual(res["transferred_bytes"], 1800)
        self.assertGreaterEqual(res["transferred_files"], res["copied_files"])
        self.assertGreaterEqual(res["transferred_bytes"], res["copied_bytes"])
        self.assertIsInstance(res["transfer_seconds"], float)
        self.assertGreaterEqual(res["transfer_seconds"], 0.0)
        for fr in res["folders"]:
            self.assertEqual(fr["transferred_files"], fr["copied_files"])
            self.assertEqual(fr["transferred_bytes"], fr["copied_bytes"])
            self.assertIn("transfer_seconds", fr)
        live = json.loads((self.state_dir / "last-run.json").read_text())
        self.assertEqual(live["results"]["transferred_files"], 3)

    def test_measure_helper_completed_partial_and_missing(self):
        d = self.root / "dest"
        d.mkdir()
        (d / "DONE.ARW").write_bytes(b"x" * 100)
        (d / ".PART.ARW.Ab12Cd").write_bytes(b"y" * 40)
        (d / ".other.ARW.Zz9999").write_bytes(b"z" * 77)  # not in the copy list
        sizes = {"DONE.ARW": 100, "PART.ARW": 200, "MISSING.ARW": 300}
        files, nbytes = ps.measure_transfer_progress(d, sizes)
        self.assertEqual(files, 1)
        self.assertEqual(nbytes, 140)
        # Unrecognised temp naming counts as zero partial bytes.
        (d / ".PART.ARW.Ab12Cd").rename(d / "weird-tmp-name")
        self.assertEqual(ps.measure_transfer_progress(d, sizes), (1, 100))

    def test_listdir_oserror_keeps_last_values_and_copy_succeeds(self):
        src = self.root / "src"
        dst = self.root / "dst"
        src.mkdir()
        (src / "A.ARW").write_bytes(b"a" * 64)
        slow = self.write_exec(
            self.stub_bin / "slow-rsync",
            "#!/usr/bin/env python3\nimport sys, time, shutil, os\ntime.sleep(0.6)\n"
            "shutil.copy2(sys.argv[-2].rstrip('/') + '/A.ARW', sys.argv[-1].rstrip('/') + '/A.ARW')\n",
        )
        cfg = self.make_config(rsync_bin=str(slow))
        tp = ps.TransferProgress()
        tp.begin_folder(dst, {"A.ARW": 64})
        tp.cur_files, tp.cur_bytes = 0, 5
        ticks = []

        def on_tick():
            tp.tick()
            ticks.append((tp.cur_files, tp.cur_bytes))

        with mock.patch.object(ps, "STATUS_UPDATE_INTERVAL_S", 0.1), \
                mock.patch.object(ps.os, "listdir", side_effect=OSError(errno.EIO, "SMB gone")):
            rc, err = ps.copy_folder_rsync(
                cfg, src, dst, ["A.ARW"], ps.ActiveChildTracker(), on_tick=on_tick
            )
        self.assertEqual(rc, 0, err)
        self.assertTrue(ticks)
        self.assertEqual(set(ticks), {(0, 5)})
        tp.end_folder(ok=True)
        results = {}
        tp.export(results)
        self.assertEqual((results["transferred_files"], results["transferred_bytes"]), (1, 64))


if __name__ == "__main__":
    unittest.main()
