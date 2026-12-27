"""Both wallet scripts, run with fake age, age-plugin-se and pass commands.

PATH holds only the fakes and the system directories, and every path points into
tmp_path, so a real wallet or password store is never touched.
"""
import base64
import os
import re
import subprocess
from pathlib import Path

import pytest
import workstation as w

REPO = Path(__file__).resolve().parents[2]
WALLET = REPO / "wallet"

# "Encrypts" by reversing the text, so a test can tell the file from plaintext.
FAKE_AGE = r"""#!/bin/sh
[ -z "$FAKE_AGE_FAIL" ] || { echo "fake failure" >&2; exit 1; }
mode=$1; shift
while [ $# -gt 0 ]; do
  case $1 in -i|-r) shift 2 ;; -o) out=$2; shift 2 ;; *) in=$1; shift ;; esac
done
case $mode in
  --encrypt) rev > "$out" ;;
  --decrypt) echo touch >> "$TOUCHES"; rev < "$in" ;;
esac
"""
FAKE_PLUGIN = r"""#!/bin/sh
echo "$*" >> "$KEYGEN_ARGS"
while [ $# -gt 0 ]; do case $1 in -o) out=$2; shift 2 ;; *) shift ;; esac; done
printf '# public key: age1se1fake\nAGE-PLUGIN-SE-1FAKE\n' > "$out"
"""
FAKE_PASS = r"""#!/bin/sh
[ "$1" = show ] || exit 2
echo "$2" >> "$TOUCHES"
cat "$PASSWORD_STORE_DIR/$2.gpg"
[ -z "$FAKE_PASS_FAIL" ]
"""


@pytest.fixture
def env(tmp_path):
    fakes = tmp_path / "bin"
    fakes.mkdir()
    for name, text in {"age": FAKE_AGE, "age-plugin-se": FAKE_PLUGIN, "pass": FAKE_PASS}.items():
        (fakes / name).write_text(text)
        (fakes / name).chmod(0o755)
    for d in ("wallet", "store/agent-workstation", "home", "tmp"):
        (tmp_path / d).mkdir(parents=True)
    return {"PATH": f"{fakes}:/usr/bin:/bin", "HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path / "tmp"),
            "AGENT_WALLET_DIR": str(tmp_path / "wallet"), "PASSWORD_STORE_DIR": str(tmp_path / "store"),
            "AGENT_WALLET_SYNC_LIST": str(tmp_path / "list.txt"),
            "TOUCHES": str(tmp_path / "touches"), "KEYGEN_ARGS": str(tmp_path / "keygen")}


def run(env, script, *args, stdin="", ok=True):
    # /bin/bash is 3.2 on macOS, the oldest version the scripts support.
    r = subprocess.run(["/bin/bash", str(WALLET / script), *args], env=env, input=stdin.encode(), capture_output=True,
                       timeout=60)
    assert (r.returncode == 0) == ok, r.stderr.decode()
    return r


def allow(env, text):
    Path(env["AGENT_WALLET_SYNC_LIST"]).write_text(text)


def touches(env):
    path = Path(env["TOUCHES"])
    return path.read_text().splitlines() if path.exists() else []


def parsed(output):
    lines = [line.split(b"\t") for line in output.splitlines()]
    return {name.decode(): base64.b64decode(value, validate=True) for name, value in lines}


@pytest.fixture
def wallet(env):
    run(env, "wallet.sh", "init")
    return env


# --- wallet.sh ------------------------------------------------------------------------------


def test_wallet_round_trip(wallet):
    assert "current-biometry" in Path(wallet["KEYGEN_ARGS"]).read_text()
    run(wallet, "wallet.sh", "set", "B_KEY", stdin="value-b\n")
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="tab\there $HOME `x` \\n")
    run(wallet, "wallet.sh", "set", "B_KEY", stdin="newer")
    assert run(wallet, "wallet.sh", "get", "A_KEY").stdout == b"tab\there $HOME `x` \\n"
    assert run(wallet, "wallet.sh", "get", "B_KEY").stdout == b"newer"
    before = len(touches(wallet))
    assert run(wallet, "wallet.sh", "list").stdout == b"A_KEY\nB_KEY\n"
    assert len(touches(wallet)) == before  # the list needs no fingerprint
    run(wallet, "wallet.sh", "delete", "B_KEY")
    assert run(wallet, "wallet.sh", "list").stdout == b"A_KEY\n"
    run(wallet, "wallet.sh", "get", "B_KEY", ok=False)
    run(wallet, "wallet.sh", "delete", "B_KEY", ok=False)


def test_wallet_files_are_private_and_hold_no_plaintext(wallet):
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="s3cr3t")
    encoded = base64.b64encode(b"s3cr3t")
    files = list(Path(wallet["AGENT_WALLET_DIR"]).iterdir())
    assert sorted(f.name for f in files) == ["identity.txt", "names.txt", "recipient.txt", "wallet.age"]
    for f in files:
        assert f.stat().st_mode & 0o077 == 0
        assert b"s3cr3t" not in f.read_bytes() and encoded not in f.read_bytes()
    assert not list(Path(wallet["TMPDIR"]).iterdir())


def test_multi_line_value_keeps_its_last_line_break(wallet):
    key = "-----BEGIN KEY-----\nabc\n-----END KEY-----\n"
    run(wallet, "wallet.sh", "set", "KEY", stdin=key)
    assert run(wallet, "wallet.sh", "get", "KEY").stdout == key.encode()


def test_wallet_sync_export_prints_only_listed_names_with_one_touch(wallet):
    for name in ("A_KEY", "B_KEY", "PRIVATE_KEY"):
        run(wallet, "wallet.sh", "set", name, stdin=f"value of {name}")
    allow(wallet, "# comment\n\n B_KEY \r\nA_KEY  # why\nA_KEY")
    before = len(touches(wallet))
    r = run(wallet, "wallet.sh", "sync-export")
    assert len(touches(wallet)) == before + 1
    assert parsed(r.stdout) == {"A_KEY": b"value of A_KEY", "B_KEY": b"value of B_KEY"}
    assert r.stderr == b"" and w.export_problem(r.stdout.decode()) == ""


def test_wallet_sync_export_fails_on_a_missing_entry(wallet):
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="s3cr3t")
    allow(wallet, "A_KEY\nB_KEY\nC_KEY\n")
    r = run(wallet, "wallet.sh", "sync-export", ok=False)
    assert r.stdout == b"" and b"B_KEY C_KEY" in r.stderr and b"s3cr3t" not in r.stderr


def test_a_failed_decryption_changes_nothing(wallet):
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="v")
    allow(wallet, "A_KEY")
    before = (Path(wallet["AGENT_WALLET_DIR"]) / "wallet.age").read_bytes()
    broken = {**wallet, "FAKE_AGE_FAIL": "1"}
    for args in (["set", "B_KEY"], ["delete", "A_KEY"], ["get", "A_KEY"], ["sync-export"]):
        assert run(broken, "wallet.sh", *args, stdin="x", ok=False).stdout == b""
    assert (Path(wallet["AGENT_WALLET_DIR"]) / "wallet.age").read_bytes() == before


def test_wallet_refuses_bad_input(wallet):
    for name in ("../x", "a b", "", "x" * 65, "-x"):
        run(wallet, "wallet.sh", "set", name, stdin="v", ok=False)
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="", ok=False)
    r = run(wallet, "wallet.sh", "set", "A_KEY", "s3cr3t", ok=False)
    assert b"shell history" in r.stderr and b"s3cr3t" not in r.stderr
    run(wallet, "wallet.sh", ok=False)
    run(wallet, "wallet.sh", "push", ok=False)


def test_init_replaces_a_wallet_only_when_confirmed(wallet):
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="v")
    run(wallet, "wallet.sh", "init", stdin="yes\n", ok=False)
    assert run(wallet, "wallet.sh", "get", "A_KEY").stdout == b"v"
    run(wallet, "wallet.sh", "init", stdin="reset\n")
    assert run(wallet, "wallet.sh", "list").stdout == b""


def test_init_explains_a_missing_directory(env):
    os.rmdir(env["AGENT_WALLET_DIR"])
    assert b"sudo install -d" in run(env, "wallet.sh", "init", ok=False).stderr


# --- pass-export.sh -------------------------------------------------------------------------------


def entry(env, name, text, prefix="agent-workstation"):
    path = Path(env["PASSWORD_STORE_DIR"]) / prefix / f"{name}.gpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_pass_export(env):
    key = "-----BEGIN KEY-----\nabc\n-----END KEY-----\n"
    entry(env, "A_KEY", "value\nuser: me\n")
    entry(env, "SSH_KEY", key)
    entry(env, "PRIVATE_KEY", "not listed")
    allow(env, "A_KEY\nSSH_KEY\n")
    r = run(env, "pass-export.sh")
    assert parsed(r.stdout) == {"A_KEY": b"value", "SSH_KEY": key.encode()}
    assert touches(env) == ["agent-workstation/A_KEY", "agent-workstation/SSH_KEY"]
    assert r.stderr == b"" and w.export_problem(r.stdout.decode()) == ""
    assert not list(Path(env["TMPDIR"]).iterdir())


@pytest.mark.parametrize("prefix", ["work/keys", "work/keys/"])
def test_pass_prefix(env, prefix):
    entry(env, "A_KEY", "value\n", "work/keys")
    allow(env, "A_KEY")
    assert parsed(run({**env, "AGENT_PASS_PREFIX": prefix}, "pass-export.sh").stdout) == {"A_KEY": b"value"}


def test_pass_export_fails_on_missing_entries_before_decrypting(env):
    entry(env, "A_KEY", "s3cr3t\n")
    entry(env, "C_KEY/inner", "x")  # a folder with the name of the secret
    allow(env, "A_KEY\nB_KEY\nC_KEY\n")
    r = run(env, "pass-export.sh", ok=False)
    assert r.stdout == b"" and touches(env) == []
    assert b"agent-workstation/B_KEY agent-workstation/C_KEY" in r.stderr


def test_pass_export_prints_nothing_when_one_entry_fails(env):
    entry(env, "A_KEY", "s3cr3t\n")
    entry(env, "B_KEY", "\nnotes: s3cr3t\n")
    allow(env, "A_KEY\nB_KEY\n")
    r = run(env, "pass-export.sh", ok=False)
    assert r.stdout == b"" and b"B_KEY is empty" in r.stderr and b"s3cr3t" not in r.stderr
    r = run({**env, "FAKE_PASS_FAIL": "1"}, "pass-export.sh", ok=False)
    assert r.stdout == b"" and b"s3cr3t" not in r.stderr


# --- The list of names ------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [("wallet.sh", "sync-export"), ("pass-export.sh",)])
def test_a_missing_or_bad_list_exports_nothing(wallet, command):
    run(wallet, "wallet.sh", "set", "A_KEY", stdin="v")
    entry(wallet, "A_KEY", "v")
    r = run(wallet, *command, ok=False)
    assert r.stdout == b"" and b"workstation-secrets.example.txt" in r.stderr
    for text in ("", "# nothing\n", "A_KEY\n../s3cr3t\n", "A_KEY=s3cr3t\n"):
        allow(wallet, text)
        r = run(wallet, *command, ok=False)
        assert r.stdout == b"" and b"s3cr3t" not in r.stderr


def test_the_example_list_matches_the_example_settings():
    names = {line for line in (WALLET / "workstation-secrets.example.txt").read_text().splitlines()
             if line and not line.startswith("#")}
    settings = (REPO / "ansible" / "settings.example.yml").read_text()
    generated = re.search(r"^vault_github_ssh_key: (\w+)", settings, re.M).group(1)
    declared = set(re.findall(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b", settings.split("vault_secrets:")[1]))
    assert names == declared - {generated}
