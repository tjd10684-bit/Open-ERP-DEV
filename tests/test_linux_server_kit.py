"""The Linux server install kit (packaging/linux) must match the code it installs.

server-requirements.txt installs exactly the suite packages the API needs, none of the desktop's,
and server-constraints.txt locks every package downloaded from PyPI (including the Linux-only
ones and setuptools, which packages the suite's own folders) to the version the tests run with.
The systemd units must run commands that exist, with settings api.env.example defines, and every
kit file must have Linux line endings. The certificate script must make a certificate that
desktops accept for the server's address only, from a shop CA that cannot vouch for public
addresses or websites, and print the connection code new PCs use to find and trust the server.
"""

import codecs
import functools
import hashlib
import importlib.metadata as metadata
import importlib.util
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from erp_api.connection_code import ConnectionCode, parse_connection_code

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "packaging" / "linux"
VENV_PYTHON = "/opt/open-erp/venv/bin/python"
DESKTOP = {"master-front-end", "open-erp-qt"}
# The shop server: Ubuntu Server 24.04 (Python 3.12.3) on x86-64.
LINUX = {
    **default_environment(),
    "os_name": "posix", "sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64",
    "implementation_name": "cpython", "platform_python_implementation": "CPython",
    "python_version": "3.12", "python_full_version": "3.12.3",
}


@functools.cache
def suite_projects():
    spec = importlib.util.spec_from_file_location("generate_notices", REPO / "packaging" / "generate_notices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.suite_projects(REPO)


def server_needs(environment):
    """Canonical names of every distribution the API needs on a computer with this marker environment.

    The same walk as packaging/generate_notices.py, for any platform. A package that is not installed
    here (a Linux-only one, seen from Windows) adds no dependencies of its own.
    """
    projects = suite_projects()
    queue = [("open-erp-api", {""})]
    expanded = {}
    while queue:
        dependency, extras = queue.pop()
        requirement = Requirement(dependency)
        name = canonicalize_name(requirement.name)
        if requirement.marker is not None and not any(
            requirement.marker.evaluate({**environment, "extra": extra}) for extra in extras
        ):
            continue
        new = ({""} | requirement.extras) - expanded.get(name, set())
        if not new:
            continue
        expanded.setdefault(name, set()).update(new)
        if name in projects:
            project = tomllib.loads(projects[name].read_text(encoding="utf-8"))["project"]
            children = list(project.get("dependencies", [])) if "" in new else []
            for extra in new - {""}:
                children += project.get("optional-dependencies", {}).get(extra, [])
            queue += [(child, {""}) for child in children]
        else:
            try:
                requires = metadata.distribution(name).requires or []
            except metadata.PackageNotFoundError:
                requires = []
            queue += [(child, new) for child in requires]
    return set(expanded)


@functools.cache
def needed():
    # This computer's platform too, so the same files also install a Windows test copy.
    return server_needs(LINUX) | server_needs(default_environment())


def kit_lines(name):
    lines = (KIT / name).read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip() and not line.startswith("#")]


def test_requirements_install_the_api_and_none_of_the_desktop():
    lines = kit_lines("server-requirements.txt")
    assert lines[0] == "-c server-constraints.txt"
    assert all(line.startswith("-e ./") for line in lines[1:]), lines
    assert not needed() & DESKTOP, "The server must not need the desktop app."
    projects = suite_projects()
    listed = {(REPO / line.removeprefix("-e ")).resolve() for line in lines[1:]}
    assert listed == {projects[name].parent.resolve() for name in needed() if name in projects}


def test_constraints_lock_every_download_at_the_tested_version():
    pins = {}
    for line in kit_lines("server-constraints.txt"):
        requirement = Requirement(line)
        specifiers = list(requirement.specifier)
        assert len(specifiers) == 1 and specifiers[0].operator == "==" and requirement.marker is None, line
        pins[canonicalize_name(requirement.name)] = specifiers[0].version
    projects = suite_projects()
    # The tools that package the suite's own folders: installed first, then used with --no-build-isolation.
    build_tools = {}
    for name in needed() & projects.keys():
        for tool in tomllib.loads(projects[name].read_text(encoding="utf-8"))["build-system"]["requires"]:
            requirement = Requirement(tool)
            build_tools.setdefault(canonicalize_name(requirement.name), []).append((name, requirement.specifier))
    downloads = (needed() - projects.keys()) | build_tools.keys()
    assert sorted(downloads - pins.keys()) == [], "Pin these in server-constraints.txt."
    for tool, wanted in build_tools.items():
        for project, specifier in wanted:
            assert specifier.contains(pins[tool]), f"{project} needs {tool}{specifier}; the pin is {pins[tool]}."
    for name, version in pins.items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue  # Only used on another platform; pip chose its version there (see the file).
        assert name in downloads, f"The server no longer needs {name}; remove its pin."
        assert installed == version, f"The tests run with {name} {installed}; pin that version."


def test_kit_files_have_linux_line_endings():
    # bash and systemd would read a Windows line ending as part of a command or value.
    for path in sorted(KIT.iterdir()):
        data = path.read_bytes()
        assert b"\r" not in data and data.endswith(b"\n") and not data.startswith(codecs.BOM_UTF8), path.name


def example_settings():
    settings = {}
    for line in kit_lines("api.env.example"):
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*=[^\s\"'#]+", line), f"Write settings as NAME=value: {line}"
        name, value = line.split("=", 1)
        settings[name] = value
    return settings


def exec_start(unit, settings):
    line = next(line for line in (KIT / unit).read_text(encoding="utf-8").splitlines() if line.startswith("ExecStart="))
    return shlex.split(re.sub(r"\$\{(\w+)\}", lambda match: settings[match.group(1)], line.removeprefix("ExecStart=")))


def test_services_run_commands_that_exist_with_the_example_settings():
    from uvicorn.importer import import_from_string
    from uvicorn.main import main as uvicorn_command

    from erp_api.server_pilot import create_pilot_app

    settings = example_settings()
    units = ("open-erp-api.service", "open-erp-backup.service")
    used = {name for unit in units for name in re.findall(r"\$\{(\w+)\}", (KIT / unit).read_text(encoding="utf-8"))}
    assert sorted(used - settings.keys()) == [], "Define these in api.env.example."
    source = "\n".join(
        path.read_text(encoding="utf-8-sig") for folder in ("libs", "packages") for path in REPO.glob(f"{folder}/*/src/**/*.py")
    )
    assert sorted(name for name in settings if name not in used and name not in source) == [], "Nothing reads these."

    api = exec_start("open-erp-api.service", settings)
    assert api[:3] == [VENV_PYTHON, "-m", "uvicorn"]
    options = uvicorn_command.make_context("uvicorn", api[3:]).params
    assert import_from_string(options["app"]) is create_pilot_app
    assert options["factory"] and not options["proxy_headers"]

    backup = exec_start("open-erp-backup.service", settings)
    assert backup[:4] == [VENV_PYTHON, "-m", "qms_common.postgresql_backup", "--connection"]
    help_text = subprocess.run(
        [sys.executable, "-m", backup[2], "--help"], capture_output=True, text=True, timeout=120,
    ).stdout
    assert "--connection" in help_text


def find_bash():
    if os.name == "nt":
        # Git for Windows' bash. System32's bash.exe is WSL, which reads Windows paths differently.
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        return str(git_bash) if git_bash.is_file() else None
    return shutil.which("bash")


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    """Runs make-certificates.sh against a scratch folder instead of /etc/open-erp."""
    bash = find_bash()
    if bash is None or subprocess.run([bash, "-c", "command -v openssl"], capture_output=True).returncode:
        pytest.skip("The certificate script needs bash and openssl.")
    folder = tmp_path_factory.mktemp("open-erp-config")
    environment = dict(os.environ, OPEN_ERP_CONFIG_DIR=folder.as_posix())

    def run(script, *arguments):
        return subprocess.run(
            [bash, "-c", 'OPEN_ERP_GROUP=$(id -g) exec bash "$@"', "bash", Path(script).as_posix(), *arguments],
            capture_output=True, text=True, env=environment, timeout=300,
        )

    return folder, run


def rejection(folder, address, name="server"):
    """Why a desktop that trusts the shop CA refuses this certificate for the address, or None if it accepts it."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(folder / "tls" / f"{name}.pem", folder / "tls" / f"{name}-key.pem")
    client_context = ssl.create_default_context(cafile=str(folder / "tls" / "shop-ca.crt"))
    client_context.verify_flags |= ssl.VERIFY_X509_STRICT
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=address)
    server = server_context.wrap_bio(to_server, to_client, server_side=True)
    for _ in range(5):
        try:
            client.do_handshake()
            return None
        except ssl.SSLWantReadError:
            pass
        except ssl.SSLCertVerificationError as error:
            return error.verify_message
        try:
            server.do_handshake()
        except ssl.SSLWantReadError:
            pass
    raise AssertionError("The TLS handshake did not finish.")


def test_certificate_script_makes_a_certificate_desktops_accept_only_for_its_address(certificates):
    folder, run = certificates
    script = KIT / "make-certificates.sh"
    refused = run(script, "8.8.8.8")
    assert refused.returncode == 1 and "not a private network address" in refused.stderr
    first = run(script, "192.168.001.050")
    assert first.returncode == 0, first.stderr
    assert rejection(folder, "192.168.1.50") is None
    assert "mismatch" in rejection(folder, "192.168.1.51")
    shop_ca = (folder / "tls" / "shop-ca.crt").read_bytes()
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(shop_ca.decode("ascii"))).hexdigest()
    assert printed_code(first.stdout) == ConnectionCode("https://192.168.1.50:8443", fingerprint)

    (folder / "api.env").write_text("OPEN_ERP_PORT=9443\n", encoding="utf-8", newline="\n")
    second = run(script, "10.0.0.7")
    assert second.returncode == 0, second.stderr
    assert (folder / "tls" / "shop-ca.crt").read_bytes() == shop_ca, "A new address must not need a new CA on every PC."
    assert rejection(folder, "10.0.0.7") is None
    assert "mismatch" in rejection(folder, "192.168.1.50")
    assert printed_code(second.stdout) == ConnectionCode("https://10.0.0.7:9443", fingerprint)


def printed_code(output):
    found = re.findall(r"open-erp://\S+", output)
    assert len(found) == 1, output
    return parse_connection_code(found[0])


# A certificate valid in every way but its name: only the shop CA's name constraints can refuse it.
ROGUE = """\
set -e
cd "$OPEN_ERP_CONFIG_DIR"
printf '[req]\\ndistinguished_name = s\\nprompt = no\\n[s]\\nCN = rogue\\n[x]\\nsubjectAltName = %s\\n' "$1" > rogue.cnf
cat >> rogue.cnf <<EOF
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
EOF
openssl req -new -newkey rsa:2048 -noenc -config rogue.cnf -keyout tls/rogue-key.pem -out rogue.csr 2>/dev/null
openssl x509 -req -days 30 -in rogue.csr -CA ca/shop-ca.crt -CAkey ca/shop-ca-key.pem -CAserial ca/shop-ca.srl \\
    -extfile rogue.cnf -extensions x -out tls/rogue.pem 2>/dev/null
"""


@pytest.mark.parametrize(("alternative_name", "address"), [("IP:8.8.8.8", "8.8.8.8"), ("DNS:example.com", "example.com")])
def test_the_shop_ca_cannot_vouch_for_public_addresses_or_websites(certificates, alternative_name, address):
    folder, run = certificates
    if not (folder / "ca" / "shop-ca-key.pem").is_file():
        assert run(KIT / "make-certificates.sh", "192.168.1.50").returncode == 0
    script = folder / "rogue.sh"
    script.write_text(ROGUE, encoding="utf-8", newline="\n")
    # As if someone stole the CA's key and signed a certificate of their own.
    made = run(script, alternative_name)
    assert made.returncode == 0, made.stderr
    assert rejection(folder, address, "rogue") == "permitted subtree violation"
