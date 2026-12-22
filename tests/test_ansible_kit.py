"""TDD suite for the generic Endora Ansible kit (r397).

stdlib unittest + Ansible's own Templar/yaml + ansible-playbook.
Run: python3 -B -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'
"""
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

KIT = Path(__file__).resolve().parent.parent
PREFIX = "r397-"
EXPECTED_FILES = [
    "ansible.cfg", "inventory.example.yml", "site.yml", "Makefile", ".gitignore",
    "playbooks/lab-worker.yml", "playbooks/endora-service.yml", "README.md",
    "roles/lab_worker/defaults/main.yml", "roles/lab_worker/tasks/main.yml",
    "roles/lab_worker/tasks/validate.yml", "roles/lab_worker/handlers/main.yml",
    "roles/lab_worker/templates/offload-env.sh.j2",
    "roles/endora_service/defaults/main.yml", "roles/endora_service/tasks/main.yml",
    "roles/endora_service/tasks/validate.yml", "roles/endora_service/handlers/main.yml",
    "roles/endora_service/templates/endora-core-trust.service.j2",
    "roles/endora_service/templates/endora-unified-phone.service.j2",
    "roles/endora_service/templates/pre-upgrade-backup.sh.j2",
]
# Real endora_app.py boolean opt-in flags (verified against parse_cli_args, read-only).
FLAGS = {
    "endora_allow_readonly_live": "--allow-readonly-live",
    "endora_allow_gvisor_sandbox": "--allow-gvisor-sandbox",
    "endora_allow_weather_live": "--allow-weather-live",
    "endora_allow_media_live": "--allow-media-live",
    "endora_enable_scheduler": "--enable-scheduler",
    "endora_enable_local_embeddings": "--enable-local-embeddings",
    "endora_core_supports_readonly_recovery": "--core-supports-readonly-recovery",
}
# External connectors have NO CLI flag; they are policy/vault controlled inside Endora.
CONNECTOR_FLAGS = ["--enable-portal", "--enable-caldav", "--enable-imap", "--enable-ha",
                   "--enable-outbound-mail", "--allow-ha-live", "--allow-outbound-mail-live",
                   "--enable-portal-live", "--enable-caldav-live", "--enable-imap-live"]
CONNECTOR_VARS = ["portal", "caldav", "imap", "ha", "outbound_mail"]
APP_VALUE_FLAGS = {"--host", "--port", "--db", "--core-url"}
GOOD_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExamplePlaceholderKeyOnly lab@example.com"

_TMP = tempfile.TemporaryDirectory(prefix=PREFIX)
_RESULTS = {}


def tearDownModule():
    _TMP.cleanup()
    left = [p for p in Path(tempfile.gettempdir()).glob(PREFIX + "*")]
    assert not left, left


# ---------------------------------------------------------------- helpers
def defaults(role):
    return yaml.safe_load((KIT / "roles" / role / "defaults" / "main.yml").read_text())


def templar_for(role, overrides=None):
    v = defaults(role)
    v.update(overrides or {})
    return Templar(loader=DataLoader(), variables=v)


def render(role, name, overrides=None):
    text = (KIT / "roles" / role / "templates" / name).read_text()
    return templar_for(role, overrides).template(text)


def exec_line(text):
    lines = [l for l in text.splitlines() if l.startswith("ExecStart=")]
    assert len(lines) == 1, lines
    return lines[0]


def argv_of(text):
    return shlex.split(exec_line(text)[len("ExecStart="):])


def failed_asserts(role, overrides=None):
    """Evaluate every assert `that` condition of validate.yml; return the failing ones."""
    tasks = yaml.safe_load((KIT / "roles" / role / "tasks" / "validate.yml").read_text())
    t = templar_for(role, overrides)
    bad = []
    for task in tasks:
        that = task["ansible.builtin.assert"]["that"]
        for cond in [that] if isinstance(that, str) else that:
            try:
                out = t.template("{% if (" + cond + ") %}1{% else %}0{% endif %}")
            except AnsibleError:
                out = "error"
            if out != "1":
                bad.append(cond)
                break
    return bad


def count_asserts(role):
    tasks = yaml.safe_load((KIT / "roles" / role / "tasks" / "validate.yml").read_text())
    return sum(len(x["ansible.builtin.assert"]["that"]) for x in tasks)


def _env():
    base = Path(_TMP.name)
    env = dict(os.environ)
    env.update({
        "ANSIBLE_CONFIG": str(KIT / "ansible.cfg"),
        "ANSIBLE_HOME": str(base / "ahome"),
        "ANSIBLE_LOCAL_TEMP": str(base / "altmp"),
        "ANSIBLE_REMOTE_TEMP": str(base / "artmp"),
        "ANSIBLE_NOCOLOR": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _inventory():
    p = Path(_TMP.name) / "inv.yml"
    if not p.exists():
        host = {"localhost": {"ansible_connection": "local"}}
        p.write_text(yaml.safe_dump({"all": {"children": {
            "lab_workers": {"hosts": host}, "endora_hosts": {"hosts": host}}}}))
    return p


def _run(args, extra=None):
    cmd = ["ansible-playbook"] + args
    if extra is not None:
        f = Path(_TMP.name) / ("x%d.json" % abs(hash(json.dumps(extra, sort_keys=True))))
        f.write_text(json.dumps(extra))
        cmd += ["-e", "@" + str(f)]
    r = subprocess.run(cmd, cwd=KIT, env=_env(), capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout + r.stderr


def ansible_results():
    if _RESULTS:
        return _RESULTS
    inv = str(_inventory())
    ex = "ansible_become=false"
    val = ["-i", inv, "--tags", "validate", "-e", ex]
    jobs = {
        "syn": (["--syntax-check", "-i", "inventory.example.yml", "site.yml",
                 "playbooks/lab-worker.yml", "playbooks/endora-service.yml"], None),
        "ok": (val + ["playbooks/lab-worker.yml", "playbooks/endora-service.yml"], None),
        "bad_key": (val + ["playbooks/lab-worker.yml"],
                    {"lab_worker_authorized_keys": ["-----BEGIN " + "OPENSSH PRIVATE KEY-----"]}),
        "bad_root": (val + ["playbooks/lab-worker.yml"], {"lab_worker_workspace_dir": "/"}),
        "bad_bind": (val + ["playbooks/endora-service.yml"], {"endora_core_bind_host": "0.0.0.0"}),
    }
    with ThreadPoolExecutor(max_workers=5) as ex_:
        futs = {k: ex_.submit(_run, a, e) for k, (a, e) in jobs.items()}
        for k, f in futs.items():
            _RESULTS[k] = f.result()
    return _RESULTS


# ---------------------------------------------------------------- tests
class StructureTests(unittest.TestCase):
    def test_expected_files_exist(self):
        for rel in EXPECTED_FILES:
            self.assertTrue((KIT / rel).is_file(), rel)

    def test_all_yaml_parses(self):
        files = [p for p in KIT.rglob("*.yml")]
        self.assertGreaterEqual(len(files), 10)
        for p in files:
            self.assertIsNotNone(yaml.safe_load(p.read_text()), p.name)

    def test_no_external_collections(self):
        for p in KIT.rglob("*.yml"):
            self.assertNotIn("ansible.posix", p.read_text(), p.name)
            self.assertNotIn("community.", p.read_text(), p.name)


class SyntaxCheckTests(unittest.TestCase):
    def test_syntax_checks_exit_zero(self):
        res = ansible_results()
        rc, out = res["syn"]
        self.assertEqual(rc, 0, out)
        for name in ("site.yml", "playbooks/lab-worker.yml", "playbooks/endora-service.yml"):
            self.assertIn("playbook: " + name, out)


class RealValidateRunTests(unittest.TestCase):
    def test_defaults_pass_validation(self):
        res = ansible_results()
        rc, out = res["ok"]
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("ok=") , 2, out)

    def test_private_key_rejected(self):
        rc, out = ansible_results()["bad_key"]
        self.assertNotEqual(rc, 0)
        self.assertIn("PRIVATE KEY", out)

    def test_root_workspace_rejected(self):
        rc, out = ansible_results()["bad_root"]
        self.assertNotEqual(rc, 0)
        self.assertIn("workspace", out.lower())

    def test_core_wildcard_bind_rejected(self):
        rc, out = ansible_results()["bad_bind"]
        self.assertNotEqual(rc, 0)
        self.assertIn("loopback", out.lower())


class LabWorkerTests(unittest.TestCase):
    R = "lab_worker"

    def test_defaults_lean_and_valid(self):
        d = defaults(self.R)
        self.assertIs(d["lab_worker_install_node"], False)
        self.assertIs(d["lab_worker_install_rust_toolchain"], False)
        self.assertIs(d["lab_worker_manage_packages"], True)
        for pkg in ("python3", "git", "sqlite3", "rsync", "ca-certificates"):
            self.assertIn(pkg, d["lab_worker_base_packages"])
        self.assertGreaterEqual(count_asserts(self.R), 8)
        self.assertEqual(failed_asserts(self.R), [])

    def test_example_key_accepted(self):
        self.assertEqual(failed_asserts(self.R, {"lab_worker_authorized_keys": [GOOD_KEY]}), [])

    def test_private_key_rejected(self):
        for bad in ("-----BEGIN " + "OPENSSH PRIVATE KEY-----",
                    GOOD_KEY + " PRIVATE KEY", "not a key"):
            self.assertNotEqual(failed_asserts(self.R, {"lab_worker_authorized_keys": [bad]}), [], bad)

    def test_workspace_rejected(self):
        for bad in ("/", "//", "", "relative/dir"):
            self.assertNotEqual(failed_asserts(self.R, {"lab_worker_workspace_dir": bad}), [], repr(bad))

    def test_empty_user_rejected(self):
        self.assertNotEqual(failed_asserts(self.R, {"lab_worker_user": ""}), [])

    def test_string_toggles_rejected(self):
        for k in ("lab_worker_manage_packages", "lab_worker_install_node", "lab_worker_install_rust_toolchain"):
            self.assertNotEqual(failed_asserts(self.R, {k: "false"}), [], k)

    def test_env_template(self):
        out = render(self.R, "offload-env.sh.j2")
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", out)
        self.assertIn("labuser", out)
        r = subprocess.run(["bash", "-n"], input=out, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class EndoraTemplateTests(unittest.TestCase):
    R = "endora_service"

    def phone(self, **kw):
        return render(self.R, "endora-unified-phone.service.j2", kw)

    def core(self, **kw):
        return render(self.R, "endora-core-trust.service.j2", kw)

    def test_defaults_all_off(self):
        d = defaults(self.R)
        for k in FLAGS:
            self.assertIs(d[k], False, k)
        for k in d:
            toks = set(k.split("_"))
            self.assertFalse(toks & {"portal", "caldav", "imap", "ha", "outbound"}, k)
        self.assertEqual(d["endora_core_bind_host"], "127.0.0.1")
        self.assertEqual(d["endora_core_bind_port"], 8797)
        self.assertEqual(d["endora_app_bind_port"], 10004)
        self.assertGreaterEqual(count_asserts(self.R), 10)
        self.assertEqual(failed_asserts(self.R), [])

    def test_a1_core_uses_real_endora_desk_flags(self):
        argv = argv_of(self.core())
        self.assertEqual(argv[0], "/home/labuser/endora/bin/endora-desk")
        self.assertEqual(argv[1:], ["--config", "/home/labuser/endora-data/desk.conf",
                                    "--listen", "127.0.0.1:8797"])
        for bad in ("--bind", "--db", "--supports-readonly-recovery", "--core-supports-readonly-recovery"):
            self.assertNotIn(bad, argv)

    def test_a1_app_uses_real_endora_app_flags(self):
        argv = argv_of(self.phone())
        self.assertEqual(argv[1:], [
            "--host", "127.0.0.1", "--port", "10004",
            "--db", "/home/labuser/endora-data/endora-app.sqlite3",
            "--core-url", "http://127.0.0.1:8797/api/v1/trust"])
        for bad in ("--bind", "--data-dir"):
            self.assertNotIn(bad, argv)

    def test_a1_no_connector_flags_ever(self):
        everything = {k: True for k in FLAGS}
        for kw in ({}, everything):
            argv = argv_of(self.phone(**kw)) + argv_of(self.core(**kw))
            for flag in CONNECTOR_FLAGS:
                self.assertNotIn(flag, argv, flag)
        text = self.phone(**everything)
        for flag in CONNECTOR_FLAGS:
            self.assertNotIn(flag, exec_line(text))
        # Only flags that endora_app.py really parses may appear.
        allowed = set(FLAGS.values()) | APP_VALUE_FLAGS
        flags = {t for t in argv_of(text) if t.startswith("--")}
        self.assertLessEqual(flags, allowed)

    def test_default_phone_has_no_flags(self):
        argv = argv_of(self.phone())
        for flag in FLAGS.values():
            self.assertNotIn(flag, argv)
        self.assertIn("127.0.0.1", argv)

    def test_default_core_loopback_no_flags(self):
        text = self.core()
        self.assertIn("127.0.0.1:8797", exec_line(text))
        self.assertNotIn("0.0.0.0", text)

    def test_non_boolean_never_enables(self):
        for var, flag in FLAGS.items():
            for val in ("false", "true", "yes", 1):
                self.assertNotIn(flag, argv_of(self.phone(**{var: val})), (var, val))
            self.assertNotEqual(failed_asserts(self.R, {var: "false"}), [], var)

    def test_single_boolean_emits_only_that_flag(self):
        for var, flag in FLAGS.items():
            argv = argv_of(self.phone(**{var: True}))
            self.assertEqual([t for t in argv if t in FLAGS.values()], [flag], var)
            self.assertEqual(failed_asserts(self.R, {var: True}), [])

    def test_core_wildcard_bind_rejected(self):
        for bad in ("0.0.0.0", "::", "", "192.0.2.20", "localhost", "::1"):
            self.assertNotEqual(failed_asserts(self.R, {"endora_core_bind_host": bad}), [], bad)
        self.assertEqual(failed_asserts(self.R, {"endora_core_bind_host": "127.0.0.1"}), [])

    def test_app_bind_loopback_only(self):
        argv = argv_of(self.phone(endora_app_bind_port=12345))
        self.assertEqual(argv[argv.index("--port") + 1], "12345")
        for bad in ("192.0.2.20", "0.0.0.0", "::1", "localhost", ""):
            self.assertNotEqual(failed_asserts(self.R, {"endora_app_bind_host": bad}), [], bad)
        self.assertNotEqual(failed_asserts(self.R, {"endora_app_bind_port": "abc"}), [])

    def test_secrets_in_env_rejected(self):
        fake = "AK" + "IA" + "A" * 16
        for env in ({"API_TOKEN": "x"}, {"DB_PASSWORD": "x"}, {"MAIL_SECRET": "x"},
                    {"HARMLESS": fake}, {"HARMLESS": "-----BEGIN " + "RSA PRIVATE KEY-----"}):
            self.assertNotEqual(failed_asserts(self.R, {"endora_service_env": env}), [], env)
        self.assertEqual(failed_asserts(self.R, {"endora_service_env": {"RUST_LOG": "info"}}), [])

    def test_system_scope_and_unit_sections(self):
        for text in (self.phone(), self.core()):
            for sec in ("[Unit]", "[Service]", "[Install]"):
                self.assertIn(sec, text)
            self.assertIn("UMask=0077", text)
            self.assertIn("NoNewPrivileges=yes", text)
        self.assertIn("default.target", self.core())
        self.assertIn("multi-user.target", self.core(endora_systemd_scope="system"))
        self.assertNotEqual(failed_asserts(self.R, {"endora_systemd_scope": "bogus"}), [])


class SystemdQuotingTests(unittest.TestCase):
    """A2: ExecStart quoting, env injection, endora_user validation."""
    R = "endora_service"

    def test_paths_with_spaces_stay_single_args(self):
        ov = {"endora_install_dir": "/opt/my endora", "endora_data_dir": "/srv/my data"}
        for name in ("endora-core-trust.service.j2", "endora-unified-phone.service.j2"):
            text = render(self.R, name, ov)
            argv = argv_of(text)
            self.assertEqual(argv[0], "/opt/my endora/bin/" + (
                "endora-desk" if "core" in name else "endora-unified-phone"))
            self.assertIn("/srv/my data/" + ("desk.conf" if "core" in name else "endora-app.sqlite3"), argv)
            self.assertEqual(failed_asserts(self.R, ov), [])

    def test_unsafe_paths_rejected(self):
        for var in ("endora_install_dir", "endora_data_dir", "endora_backup_dir", "endora_db_path"):
            for bad in ('/opt/x"y', "/opt/x\\y", "/opt/x\ny", "/opt/x\ry", "/opt/x%hy", "/opt/x$HOME",
                        "/opt/x'y", "relative/path", "/opt/x;y"):
                self.assertNotEqual(failed_asserts(self.R, {var: bad}), [], (var, bad))

    def test_env_key_and_value_injection_rejected(self):
        bad_envs = [{"A B": "x"}, {"1A": "x"}, {"A=B": "x"}, {"A\nB": "x"}, {"": "x"},
                    {"A": 'x"\nExecStartPre=/bin/true'}, {"A": "x\nB=1"}, {"A": "x\ry"},
                    {"A": 'x"y'}, {"A": "x\\y"}, {"A": "x%hy"}]
        for env in bad_envs:
            self.assertNotEqual(failed_asserts(self.R, {"endora_service_env": env}), [], env)
        self.assertEqual(failed_asserts(self.R, {"endora_service_env": {"RUST_LOG": "info", "A_1": "a b/c"}}), [])

    def test_endora_user_validated_like_lab_worker(self):
        for bad in ("", "Root", "a b", "a;b", "1abc", "a\nb", "-x", 5, "a$(id)"):
            self.assertNotEqual(failed_asserts(self.R, {"endora_user": bad}), [], repr(bad))
        for good in ("labuser", "_svc", "a-b_1"):
            self.assertEqual(failed_asserts(self.R, {"endora_user": good}), [], good)
        self.assertNotEqual(failed_asserts(self.R, {"endora_user_uid": "1000"}), [])

    def test_unit_has_no_injected_directive_lines(self):
        text = render(self.R, "endora-unified-phone.service.j2", {"endora_service_env": {"RUST_LOG": "info"}})
        self.assertEqual([l for l in text.splitlines() if l.startswith("Environment=")],
                         ['Environment="RUST_LOG=info"'])


class BackupScriptTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix=PREFIX + "bk-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, ignore_errors=True))
        self.script = self.d / "backup.sh"
        self.script.write_text(render("endora_service", "pre-upgrade-backup.sh.j2"))
        self.db = self.d / "core.sqlite3"
        self.out = self.d / "backups"

    def mkdb(self, rows=5):
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, body TEXT)")
        c.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        c.executemany("INSERT INTO events (body) VALUES (?)", [("e%d" % i,) for i in range(rows)])
        c.executemany("INSERT INTO notes (body) VALUES (?)", [("n%d" % i,) for i in range(rows)])
        c.commit()
        c.close()

    def run_script(self):
        return subprocess.run(["bash", str(self.script), str(self.db), str(self.out)],
                              capture_output=True, text=True, timeout=60)

    def backups(self):
        return sorted(self.out.glob("*")) if self.out.exists() else []

    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", str(self.script)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_end_to_end_backup(self):
        self.mkdb(5)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        files = self.backups()
        self.assertEqual(len(files), 1, files)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        c = sqlite3.connect(files[0])
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(c.execute("SELECT count(*) FROM events").fetchone()[0], 5)
        self.assertEqual(c.execute("SELECT count(*) FROM notes").fetchone()[0], 5)
        c.close()
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("SELECT count(*) FROM events").fetchone()[0], 5)
        c.close()

    def test_fails_closed_on_row_drop(self):
        self.mkdb(5)
        self.assertEqual(self.run_script().returncode, 0)
        c = sqlite3.connect(self.db)
        c.execute("DELETE FROM events WHERE id > 2")
        c.commit()
        c.close()
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.backups()), 1, self.backups())

    def test_a3_bracket_backup_dir_still_checks_row_drop(self):
        self.out = self.d / "[test]"
        self.mkdb(5)
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(len(self.backups()), 1)
        c = sqlite3.connect(self.db)
        c.execute("DELETE FROM events WHERE id > 2")
        c.commit()
        c.close()
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("row count dropped", r.stderr)
        self.assertEqual(len(self.backups()), 1, self.backups())

    def test_fails_closed_on_garbage_db(self):
        self.db.write_bytes(b"this is not a database " * 200)
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.backups(), [])

    def test_fails_closed_on_corrupted_pages(self):
        self.mkdb(3000)
        raw = bytearray(self.db.read_bytes())
        self.assertGreater(len(raw), 8192)
        raw[4096:] = b"\xff" * (len(raw) - 4096)
        self.db.write_bytes(bytes(raw))
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.backups(), [])

    def test_fails_closed_on_missing_db(self):
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.backups(), [])


class BrandingAndUxTests(unittest.TestCase):
    def read(self, rel):
        return (KIT / rel).read_text()

    def test_branding(self):
        for rel in ("README.md", "inventory.example.yml"):
            self.assertIn("ansible-lab", self.read(rel), rel)
        self.assertTrue(self.read("README.md").startswith("# ansible-lab"))

    def test_gitignore(self):
        lines = self.read(".gitignore").splitlines()
        for want in ("inventories/local/", "inventory.local.yml", "vault.yml", ".vault_pass", "__pycache__/"):
            self.assertIn(want, lines)

    def test_makefile_targets(self):
        mk = self.read("Makefile")
        for t in ("check", "dry-run", "test", "apply"):
            self.assertRegex(mk, r"(?m)^%s:" % re.escape(t))
        self.assertIn("--syntax-check", mk)
        self.assertIn("--check --diff", mk)
        self.assertIn("python3 -B -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'", mk)
        self.assertRegex(mk, r"(?m)^INVENTORY \?=\s*inventory\.local\.yml")
        self.assertIn(".PHONY", mk)

    def _make(self, *args, cwd=KIT):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(["make", "-n"] + list(args), cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=30)

    def test_apply_refuses_without_local_inventory(self):
        self.assertFalse((KIT / "inventory.local.yml").exists())
        out = subprocess.run(["make", "apply"], cwd=KIT, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("ansible-playbook", out.stdout)
        self.assertIn("inventory.local.yml", out.stdout + out.stderr)

    def test_apply_refuses_example_inventory(self):
        out = subprocess.run(["make", "apply", "INVENTORY=inventory.example.yml"], cwd=KIT,
                             capture_output=True, text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("refus", (out.stdout + out.stderr).lower())

    def test_dry_run_plan_uses_check_diff_and_local_inventory(self):
        with tempfile.TemporaryDirectory(prefix=PREFIX + "mk-") as d:
            inv = Path(d) / "inv.yml"
            inv.write_text("all: {}\n")
            r = self._make("dry-run", "INVENTORY=" + str(inv))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("--check --diff", r.stdout)
            self.assertIn(str(inv), r.stdout)

    def test_semaphore_section(self):
        t = self.read("README.md")
        self.assertIn("Semaphore UI", t)
        for want in ("site.yml", "playbooks/lab-worker.yml", "playbooks/endora-service.yml", "--check --diff"):
            self.assertIn(want, t)

    def test_readme_documents_connector_policy(self):
        t = self.read("README.md")
        self.assertIn("--listen", t)
        self.assertIn("--core-supports-readonly-recovery", t)
        self.assertRegex(t, r"(?i)no cli flag")


# ---------------------------------------------------------------- hygiene
def _patterns():
    return {
        "em_dash": re.compile(chr(0x2014)),
        "en_dash": re.compile(chr(0x2013)),
        "private_lan": re.compile(re.escape("192." + "168.")),
        "cgnat_100": re.compile(r"\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
        "real_user": re.compile("rus" + "tic|battag" + "l", re.I),
        "aws_key": re.compile("AK" + r"IA[0-9A-Z]{16}"),
        "token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[bp]-[A-Za-z0-9-]{10,}"),
        "pem_block": re.compile("-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        "foreign_ssh_key": re.compile(r"ssh-(?:ed25519|rsa) AAAA[A-Za-z0-9+/=]+"),
    }


def scan_text(text):
    found = set()
    for name, rx in _patterns().items():
        for m in rx.finditer(text):
            if name == "foreign_ssh_key" and m.group(0) == GOOD_KEY.split(" lab@")[0]:
                continue
            found.add(name)
    return found


class HygieneTests(unittest.TestCase):
    def test_kit_is_clean(self):
        files = [p for p in KIT.rglob("*") if p.is_file()]
        self.assertGreaterEqual(len(files), 18)
        files = [p for p in files if not p.name.startswith("REVIEW-")]
        for p in files:
            self.assertEqual(scan_text(p.read_text()), set(), str(p.relative_to(KIT)))

    def test_scanner_negative_control(self):
        samples = {
            "em_dash": "a " + chr(0x2014) + " b",
            "en_dash": "1" + chr(0x2013) + "2",
            "private_lan": "host 192." + "168.3.201",
            "cgnat_100": "peer 100" + ".64.1.2",
            "real_user": "user rus" + "tic",
            "aws_key": "AK" + "IA" + "B" * 16,
            "token": "gh" + "p_" + "a" * 30,
            "pem_block": "-----BEGIN " + "RSA PRIVATE KEY-----",
            "foreign_ssh_key": "ssh-ed25519 AA" + "AAC3NzaC1lZDI1NTE5AAAAIReal",
        }
        self.assertEqual(set(samples), set(_patterns()))
        for name, s in samples.items():
            self.assertIn(name, scan_text(s), name)
        self.assertEqual(scan_text(GOOD_KEY + " 192.0.2.10 endora-worker.example.internal"), set())

    def test_no_bytecode_anywhere(self):
        bad = [p for p in KIT.rglob("*") if p.name == "__pycache__" or p.suffix == ".pyc"]
        self.assertEqual(bad, [])

    def test_templates_enumerated(self):
        names = sorted(p.name for p in KIT.rglob("*.j2"))
        self.assertEqual(names, [
            "endora-core-trust.service.j2", "endora-unified-phone.service.j2",
            "offload-env.sh.j2", "pre-upgrade-backup.sh.j2"])
        for p in KIT.rglob("*.j2"):
            role = p.parts[len(KIT.parts) + 1]
            self.assertTrue(render(role, p.name).strip(), p.name)


if __name__ == "__main__":
    unittest.main()
