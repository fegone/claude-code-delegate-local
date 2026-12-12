"""The HTTP agent must not read or write secret files inside its workdir (phase C pilot, 2026-12-12):
their content would return to the host model (Codex). Synthetic values only."""
import pytest

import gemini_jobs
import server

SECRET_NAMES = (".env", ".env.local", "config/.ENV", "certs/server.pem", "tls.key", "store.p12", "a.pfx",
                "id_rsa", "keys/id_ed25519.pub", "id_neola_vps", "phi.env", "config/edgar.env", ".envrc", ".netrc",
                ".pgpass", ".git-credentials", "credentials.json", "app.tfvars", "release.jks")
PLAIN_NAMES = ("src/settings.py", "env.py", "docs/keys.md", "README.environment", "monkey.txt", "environment.py",
               "docs/credentials.md")


@pytest.mark.parametrize("name", SECRET_NAMES)
@pytest.mark.asyncio
async def test_read_and_write_of_secret_names_are_refused(tmp_path, name):
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SYNTHETIC_SECRET=canary-0000\n")
    read = await server._execute_tool(str(tmp_path), "read_file", {"path": name})
    assert read.startswith("ERROR") and "canary-0000" not in read
    write = await server._execute_tool(str(tmp_path), "write_file", {"path": name, "content": "x"})
    assert write.startswith("ERROR")
    assert target.read_text() == "SYNTHETIC_SECRET=canary-0000\n"


@pytest.mark.parametrize("name", PLAIN_NAMES)
@pytest.mark.asyncio
async def test_plain_names_still_readable(tmp_path, name):
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("plain-ok\n")
    assert "plain-ok" in await server._execute_tool(str(tmp_path), "read_file", {"path": name})


def test_shell_profile_denies_secret_names_after_the_workdir_allow(tmp_path):
    profile = gemini_jobs.build_profile(str(tmp_path), tmp_dirs=(str(tmp_path / "t"),), shell=True,
                                        secret_regexes=server.HTTP_SECRET_SB_REGEXES)
    last_allow = profile.rindex("(allow ")
    for pattern in server.HTTP_SECRET_SB_REGEXES:
        rule = f'(deny file-read* file-write* (regex #"{pattern}"))'
        assert rule in profile
        assert profile.rindex(rule) > last_allow
    assert profile.rstrip().endswith("(deny file-link)\n(deny file-clone)")


def test_profile_without_secret_regexes_is_unchanged(tmp_path):
    assert "regex #\"/\\.[Ee][Nn][Vv]" not in gemini_jobs.build_profile(str(tmp_path), tmp_dirs=(), shell=True)
