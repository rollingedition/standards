"""Run every example in a book's pinned runtime and compare its output: the first check on every book pull request.

The pinned runtime is two files in the book repo, and a third for a book whose examples load open models:

    examples/.python-version     an exact Python version, such as 3.12.15
    examples/requirements.txt    exact pins, such as pandas==2.2.3
    examples/models.toml         open model files, each at a full commit with its SHA-256 (models.py)

Backends build that runtime differently:

    venv       local: uv builds a virtual environment with a managed CPython, its bytecode compiled as it installs;
               the network is blocked with `unshare -rn`. Where the kernel won't allow that, it refuses to run rather
               than run online, unless RE_EXAMPLES_ALLOW_NETWORK=1 says so, and the runtime then records the network
               as open. Built once and kept; `fresh` builds it in a new folder, for a check that nothing a runtime
               gathered over earlier runs makes an example pass
    container  CI and Cloud Run: the image built from runtime/Dockerfile on the pinned base (base_image.py), run
               with --network none; with RE_EXAMPLES_REGISTRY set, pulled from that registry, or built and pushed
               there once
    host       tests only: the current interpreter, nothing installed

Before a backend that installs the pins builds the runtime, a resolver reads them (resolve.py). Pins that can't be
installed together stop the run with UnsatisfiablePins, which names the conflict in plain words, so it's never
reported as an example's failure or as a build's last lines.

Each example runs in a scratch copy of examples/, so it can't change the repo and its output never
contains repository paths. Only stdout is compared, after trimming trailing spaces and blank lines.

Every backend starts it the same way (RUN_FLAGS, _clean_env): `python -B -P -s .re_harness.py EXAMPLE.py`, in a clean
environment that the interpreter honours, with the hash seed, no bytecode written and every numeric library's threads
fixed ([run] in data/examples.toml). So a run never changes the runtime, and the machine's CPUs never change an output.
With more than one seed (`seeds`), each example runs under each, and passes only when every run prints the same.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import base_image, models as model_files, resolve
from .bookfmt import Book

HARNESS = Path(__file__).with_name("harness.py")
DOCKERFILE = Path(__file__).resolve().parent.parent / "runtime" / "Dockerfile"
MODELS_DOCKERFILE = DOCKERFILE.with_name("models.Dockerfile")
WITH_MODELS_DOCKERFILE = DOCKERFILE.with_name("with-models.Dockerfile")
FETCH_MODELS = Path(__file__).with_name("fetch_models.py")
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)")
INDEX = re.compile(r"^--extra-index-url\s+(\S+)$")     # an index beside PyPI, from [runtime] extra_indexes only
BEST_MATCH = ["--index-strategy", "unsafe-best-match"]   # with an extra index, uv reads all of them, as pip does


def _examples_data() -> dict:
    import tomllib
    from . import data_path
    return tomllib.loads(data_path("examples.toml").read_text(encoding="utf-8"))


def extra_indexes_allowed() -> list[str]:
    return _examples_data()["runtime"]["extra_indexes"]


def run_settings() -> dict:
    """[run]: how every runner starts an example (data/examples.toml)."""
    return _examples_data()["run"]


# How every runner starts Python for an example, the platform's too: -B writes no bytecode, so a run never changes the
# runtime; -P keeps the script's own folder off the path and -s the user's site-packages, as -I would. Unlike -I, the
# environment is read, and it's _clean_env's alone, so its PYTHONHASHSEED takes effect.
RUN_FLAGS = ("-B", "-P", "-s")


class ExamplesError(RuntimeError):
    """The pinned runtime is missing, unpinned or can't be built."""


class UnsatisfiablePins(ExamplesError):
    """The resolver says the pins can't be installed together: the runtime wasn't built and no example ran."""

    def __init__(self, resolution: resolve.Resolution):
        self.resolution = resolution
        super().__init__(resolution.explanation)


@dataclass
class Runtime:
    python: str
    requirements: str
    models: str = ""            # examples/models.toml's text, or "" for a book that loads no model

    @property
    def key(self) -> str:
        """The pins' hash, and the models' too when there are any: a runtime without models keeps the key it had."""
        text = f"{self.python}\n{self.requirements}"
        if self.models:
            text += "\n" + model_files.canonical(self.model_list())
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def model_list(self) -> list[model_files.Model]:
        return model_files.parse(self.models) if self.models else []

    def indexes(self) -> list[str]:
        """The package indexes the pins add beside PyPI."""
        return [m.group(1) for line in self.requirements.splitlines() if (m := INDEX.match(line.split("#")[0].strip()))]

    def pins(self) -> dict[str, str]:
        out = {}
        for line in self.requirements.splitlines():
            m = PIN.match(line.strip())
            if m:
                out[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2)
        return out


def read_runtime(book_root: Path) -> Runtime:
    ex = Path(book_root) / "examples"
    pv, req = ex / ".python-version", ex / "requirements.txt"
    if not pv.exists():
        raise ExamplesError("examples/.python-version is missing: pin an exact Python version, such as 3.12.15")
    python = pv.read_text().strip()
    if not re.fullmatch(r"3\.\d+\.\d+", python):
        raise ExamplesError(f"examples/.python-version must be an exact version like 3.12.15, not {python!r}")
    requirements = req.read_text() if req.exists() else ""
    allowed = None
    for line in requirements.splitlines():
        line = line.split("#")[0].strip()
        index = INDEX.match(line)
        if index:
            allowed = allowed if allowed is not None else extra_indexes_allowed()
            if index.group(1).rstrip("/") not in [a.rstrip("/") for a in allowed]:
                raise ExamplesError(f"examples/requirements.txt: {index.group(1)} isn't an index a book may use; "
                                    f"allowed: {', '.join(allowed)}")
            continue
        if line and not PIN.match(line):
            raise ExamplesError(f"examples/requirements.txt: {line!r} is not pinned to an exact version (name==version)")
    pinned = Path(book_root) / model_files.MODELS
    models = pinned.read_text(encoding="utf-8") if pinned.exists() else ""
    if models:
        try:
            model_files.parse(models)
        except model_files.ModelsError as e:
            raise ExamplesError(str(e)) from None
    return Runtime(python, requirements, models)


@dataclass
class ExampleResult:
    example_id: str
    passing: bool
    exit_code: int
    stdout: str
    expected: str | None
    diff: str = ""
    stderr_tail: str = ""
    versions: dict = field(default_factory=dict)
    direct: list = field(default_factory=list)
    seconds: float = 0.0
    seeds: list = field(default_factory=list)      # the hash seeds it ran under, the first one's output kept here
    seed_diff: str = ""                            # how another seed's output differed from the first's, if it did
    # the figures it wrote (figures.py), each {name, file, sha256, passing}, and how one that fails differs: in its report
    # only when it wrote one
    figures: list = field(default_factory=list)
    svgs: dict = field(default_factory=dict, repr=False, compare=False)   # name -> the SVG it wrote; never reported

    def manifest_entry(self) -> dict:
        return {"passing": self.passing, "versions": self.versions, "direct": self.direct}

    def report_entry(self) -> dict:
        """The result as a run's report has it: its figures only when it wrote some, so a book without figures reports
        what it always did."""
        out = asdict(self)
        out.pop("svgs")
        if not out["figures"]:
            out.pop("figures")
        return out


def normalize_output(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def compare(example_id: str, stdout: str, expected: str | None) -> tuple[bool, str]:
    if expected is None:
        return False, "no expected output recorded"
    a, b = normalize_output(expected), normalize_output(stdout)
    if a == b:
        return True, ""
    diff = difflib.unified_diff(a.splitlines(), b.splitlines(), f"{example_id}.out (expected)", f"{example_id} (actual)", lineterm="")
    return False, "\n".join(diff)


# ---------------------------------------------------------------- backends


def _uv() -> list[str]:
    found = shutil.which("uv") or (str(Path(sys.executable).with_name("uv")) if Path(sys.executable).with_name("uv").exists() else None)
    return [found] if found else [sys.executable, "-m", "uv"]


def env_root() -> Path:
    env = os.environ.get("RE_EXAMPLES_ENV_DIR")
    base = Path(env) if env else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "rolling-edition" / "examples"
    return base


def can_block_network() -> bool:
    if not shutil.which("unshare"):
        return False
    return subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode == 0


class Backend:
    name = "base"
    installs = True                 # builds the runtime from the pins, so the resolver reads them first

    def ready(self, runtime: Runtime) -> bool:
        """Whether this runtime is already built here: then its pins installed together, and needn't be read again."""
        return False

    def prepare(self, runtime: Runtime) -> None:
        pass

    def cleanup(self) -> None:
        """What a run leaves behind once it's done: nothing, but for a fresh venv's folder."""

    def command(self, runtime: Runtime, workdir: Path, example: str, seed: int | None = None) -> tuple[list[str], dict]:
        raise NotImplementedError

    def describe(self, runtime: Runtime) -> dict:
        out = {"backend": self.name, "python": runtime.python, "key": runtime.key,
               "requirements_sha256": hashlib.sha256(runtime.requirements.encode()).hexdigest(),
               "threads": int(run_settings()["threads"])}
        if runtime.models:
            out["models_sha256"] = model_files.digest(runtime.model_list())
        return out


# Each numeric library's own thread count: OpenMP's (PyTorch's intra-op threads and LightGBM's follow it, and Arrow's
# pool), OpenBLAS's, MKL's, Polars' and Rayon's (tokenizers, Delta Lake).
THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "POLARS_MAX_THREADS", "RAYON_NUM_THREADS")
KERNEL_VARS = {"openblas_coretype": "OPENBLAS_CORETYPE", "mkl_cbwr": "MKL_CBWR"}


def thread_env(settings: dict | None = None) -> dict:
    """Every numeric library's threads at [run] threads, whatever the machine has, and the BLAS kernels where [run] pins
    them: a sum split across a different number of threads, or done by another CPU's kernel, rounds differently. On fewer
    CPUs than that, an example runs slower and prints the same."""
    s = settings or run_settings()
    threads = int(s["threads"])
    if threads < 1:
        raise ExamplesError("[run] threads in data/examples.toml must be 1 or more")
    env = {name: str(threads) for name in THREAD_VARS}
    env.update({var: str(s[key]) for key, var in KERNEL_VARS.items() if s.get(key)})
    return env


def _clean_env(extra: dict, seed: int | None = None) -> dict:
    """The only environment an example sees: nothing from the caller's, so no user name, home folder or tokens; the
    hash seed ([run] seed unless `seed` says), and the threads (thread_env)."""
    s = run_settings()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC",
           "PYTHONHASHSEED": str(int(s["seed"] if seed is None else seed)), "PYTHONIOENCODING": "utf-8",
           "PYTHONDONTWRITEBYTECODE": "1", **thread_env(s)}
    env.update(extra)
    return env


# What may hold a credential, by its variable's name: a word of the name (split at underscores), a prefix, or a whole
# name. A URL with a user name or password in it counts too, whatever its variable is called.
CREDENTIAL_WORDS = {"KEY", "KEYS", "APIKEY", "TOKEN", "TOKENS", "SECRET", "SECRETS", "PASSWORD", "PASSWORDS", "PASSWD",
                    "PASS", "CREDENTIAL", "CREDENTIALS", "CREDS", "AUTH", "COOKIE", "COOKIES", "PRIVATE"}
CREDENTIAL_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "AWS_", "AZURE_", "GOOGLE_", "GCLOUD_", "CLOUDSDK_", "GCP_", "GH_",
                       "GITHUB_", "GITLAB_", "OPENAI_", "STRIPE_", "FIREBASE_", "HF_", "HUGGING_FACE_", "NPM_", "TWINE_",
                       "PYPI_", "GPG_", "SSH_", "VAULT_", "RE_GCP_", "RE_GITHUB_")
CREDENTIAL_NAMES = {"NETRC", "KRB5CCNAME", "PGPASSFILE", "BOTO_CONFIG"}
URL_WITH_USER = re.compile(r"://[^/\s@]+@")


def holds_credential(name: str, value: str) -> bool:
    upper = name.upper()
    return (upper in CREDENTIAL_NAMES or upper.startswith(CREDENTIAL_PREFIXES)
            or bool(CREDENTIAL_WORDS & set(upper.split("_"))) or bool(URL_WITH_USER.search(value or "")))


def credential_free_env(environ: dict | None = None) -> dict[str, str]:
    """The caller's environment without any variable that is, or may hold, a credential: what the venv backend builds a
    runtime with and the resolver reads the pins with. Both install from the package index, and a package that has no
    wheel runs its own build code, which never needs a key, a token or a password. An example itself never sees the
    caller's environment at all (_clean_env)."""
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if not holds_credential(k, v)}


# How the venv backend builds a runtime: its .ready file names it, and one built another way is built again. 2: the
# packages' bytecode compiled as uv installs them, and the standard library's once (Nov 12, 2026).
VENV_BUILD = 2
COMPILE_STDLIB = ("import compileall, re, sysconfig; compileall.compile_dir(sysconfig.get_path('stdlib'), quiet=1, "
                  "workers=0, rx=re.compile('bad_coding|badsyntax|site-packages|lib2to3/tests/data'))")   # as the image's


def read_only_cache(cache: Path) -> None:
    """A runtime's model cache made read-only, as Release's container holds it (`/opt/re/hf`, root's): an example that
    writes into HF_HOME fails here too, with the same PermissionError. On Dec 7, 2026 two examples made a folder there,
    which a pre-flight on a writable cache passed and Release's container refused, so no edition was cut. What isn't
    the models (`hub/`, as fetch_models.py writes it) is removed first, so a cache an earlier run wrote into is caught
    again. Root can still write; the release's machine runs examples as the writer's user. A cache another user owns
    is left as it is: its modes are theirs to set."""
    if not cache.is_dir() or cache.stat().st_uid != os.geteuid():
        return
    cache.chmod(cache.stat().st_mode | 0o700)
    for entry in cache.iterdir():
        if entry.name != "hub":
            remove_tree(entry)
    for path in [cache, *cache.rglob("*")]:
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o222)


def remove_tree(path: Path) -> None:
    """A file or folder removed, its read-only folders (a model cache, read_only_cache) made writable first."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    if not path.is_dir():
        return
    for folder in [path, *path.rglob("*")]:
        if folder.is_dir() and not folder.is_symlink():
            try:
                folder.chmod(folder.stat().st_mode | 0o700)
            except OSError:
                pass                                  # not ours: rmtree leaves what it can't remove, as it always did
    shutil.rmtree(path, ignore_errors=True)


class VenvBackend(Backend):
    name = "venv"

    def __init__(self, block_network: bool = True, fresh: bool = False):
        allow = os.environ.get("RE_EXAMPLES_ALLOW_NETWORK") == "1"
        self.block_network = block_network and not (allow and not can_block_network())
        self.fresh: Path | None = None
        if fresh:                                   # a new folder, so nothing an earlier run left is in the runtime
            env_root().mkdir(parents=True, exist_ok=True)
            self.fresh = Path(tempfile.mkdtemp(prefix="fresh-", dir=env_root()))

    def env_dir(self, runtime: Runtime) -> Path:
        return (self.fresh or env_root()) / f"py{runtime.python}-{runtime.key}"

    def ready(self, runtime: Runtime) -> bool:
        marker = self.env_dir(runtime) / ".ready"
        try:
            return json.loads(marker.read_text()).get("build") == VENV_BUILD
        except (OSError, ValueError, AttributeError):
            return False

    def cleanup(self) -> None:
        if self.fresh:
            remove_tree(self.fresh)

    def prepare(self, runtime: Runtime) -> None:
        target = self.env_dir(runtime)
        if self.ready(runtime):
            if runtime.models:
                read_only_cache(self.models_dir(runtime))
            return
        remove_tree(target)                           # a half-built runtime, or one built another way, is built again
        target.parent.mkdir(parents=True, exist_ok=True)
        uv, python = _uv(), str(target / "bin" / "python")
        steps = [uv + ["venv", "--quiet", "--python", runtime.python, "--python-preference", "only-managed", str(target)]]
        if runtime.pins():
            req = target.parent / f"{target.name}.requirements.txt"
            req.write_text(runtime.requirements)
            # Compiled as installed, as pip does in the image: a run that compiled a package itself would print its
            # warnings (torchao's SyntaxWarning, Nov 12, 2026) and take seconds longer, and only on a runtime's first run
            steps.append(uv + ["pip", "install", "--quiet", "--compile-bytecode", "--python", python, "-r", str(req),
                               *(BEST_MATCH if runtime.indexes() else [])])
        for step in steps:
            r = subprocess.run(step, capture_output=True, text=True, env=credential_free_env())
            if r.returncode != 0:
                raise ExamplesError(f"could not build the pinned runtime: {r.stderr.strip()[-2000:]}")
        self.compile_stdlib(python)
        if runtime.models:
            # fetched once into a folder of their own, named by the models alone, so new pins or a fresh runtime copy
            # them rather than download them again; the copy's every hash is checked, and a file that differs is fetched
            shared = self.shared_models_dir(runtime)
            try:
                model_files.fetch(runtime.model_list(), shared)
                if shared.is_dir():
                    shutil.copytree(shared, self.models_dir(runtime), dirs_exist_ok=True)
                model_files.fetch(runtime.model_list(), self.models_dir(runtime))
            except (OSError, ValueError) as e:
                raise ExamplesError(f"could not fetch the pinned model files: {e}") from None
            read_only_cache(self.models_dir(runtime))
        # written last: the runtime is complete, and built this way
        (target / ".ready").write_text(json.dumps(dict(self.describe(runtime), build=VENV_BUILD)))

    @staticmethod
    def compile_stdlib(python: str) -> None:
        """The managed CPython's standard library compiled, which uv's install leaves to the first import. Shared by
        every runtime on its Python and maybe not ours to write, so a failure only leaves it to compile in memory."""
        subprocess.run([python, "-I", "-c", COMPILE_STDLIB], capture_output=True, text=True, env=credential_free_env())

    def models_dir(self, runtime: Runtime) -> Path:
        """The runtime's Hugging Face cache, beside its venv: where its examples find their models offline."""
        return self.env_dir(runtime) / "hf"

    @staticmethod
    def shared_models_dir(runtime: Runtime) -> Path:
        """The models' files kept once on this machine, for every runtime that loads them, fresh ones too."""
        return env_root() / "models" / model_files.digest(runtime.model_list())[:16]

    def command(self, runtime: Runtime, workdir: Path, example: str, seed: int | None = None) -> tuple[list[str], dict]:
        python = self.env_dir(runtime) / "bin" / "python"
        cmd = [str(python), *RUN_FLAGS, ".re_harness.py", example]
        if self.block_network:
            if not can_block_network():                 # fail closed: never run an example online by accident
                raise ExamplesError("the network can't be blocked here: `unshare -rn` isn't allowed (on Ubuntu 24.04, "
                                    "unprivileged user namespaces are restricted). Use the container backend, or set "
                                    "RE_EXAMPLES_ALLOW_NETWORK=1 to run with the network open, for local use only")
            cmd = ["unshare", "-rn"] + cmd
        extra = model_files.env(self.models_dir(runtime)) if runtime.models else {}
        return cmd, _clean_env({"HOME": str(workdir), "RE_EXAMPLE_REPORT": str(workdir / ".re_report.json"), **extra},
                               seed)

    def describe(self, runtime: Runtime) -> dict:
        return dict(super().describe(runtime), network="blocked" if self.block_network else "open",
                    **({"fresh": True} if self.fresh else {}))


class HostBackend(Backend):
    """Tests only: the current interpreter, so tiny examples run without installing anything."""
    name = "host"
    installs = False

    def command(self, runtime: Runtime, workdir: Path, example: str, seed: int | None = None) -> tuple[list[str], dict]:
        return [sys.executable, *RUN_FLAGS, ".re_harness.py", example], \
            _clean_env({"HOME": str(workdir), "RE_EXAMPLE_REPORT": str(workdir / ".re_report.json")}, seed)


def base_for(python: str) -> dict:
    """runtime/Dockerfile's base for this Python, by digest, and its packages at their versions (base_image.entry)."""
    try:
        return base_image.entry(python)
    except base_image.BaseImageError as e:
        raise ExamplesError(str(e)) from None


def _base_key(python: str) -> bytes:
    return json.dumps(base_for(python), sort_keys=True).encode()


def dockerfile_key(python: str) -> str:
    """The image definition's hash: the runtime Dockerfile and the base it's built on for this Python, by digest, with
    its packages' versions (base_image.py). An image is built from them as well as from the pins, so a changed
    Dockerfile or a new base gets new images rather than a cached one built from the old."""
    return hashlib.sha256(DOCKERFILE.read_bytes() + b"\0" + _base_key(python)).hexdigest()[:8]


def models_dockerfile_key(python: str) -> str:
    """For a runtime with models: the hash of every image definition that builds its image: the base, the pins', the
    models' own image and the one that puts them together."""
    h = hashlib.sha256(_base_key(python) + b"\0")
    for path in (DOCKERFILE, MODELS_DOCKERFILE, FETCH_MODELS, WITH_MODELS_DOCKERFILE):
        h.update(path.read_bytes() + b"\0")
    return h.hexdigest()[:8]


def models_image_key(python: str) -> str:
    """The models' own image's definition: the base it fetches on and the fetch. Never the pins, so a book's new pins
    find the models' image already built."""
    h = hashlib.sha256(_base_key(python) + b"\0")
    for path in (MODELS_DOCKERFILE, FETCH_MODELS):
        h.update(path.read_bytes() + b"\0")
    return h.hexdigest()[:8]


# Every image a runtime with models builds sets it (SOURCE_DATE_EPOCH, which BuildKit reads), so the folders a COPY
# makes carry this time, not the build's: the models' layer is then the same blob on every pin bump, and a registry
# keeps it once
EPOCH = "0"


def named_user(workdir: Path) -> list[str]:
    """The container's list of users, written beside the harness and mounted over the image's: root, nobody and the
    caller's ID as `reader`, the image's own user's name. A program that looks up the user it runs as needs a name:
    PostgreSQL's initdb stops without one (Vector Search's first edition, Jan 1, 2027: GitHub's runner is user 1001,
    and the image lists 1000). The machine's own list never goes in: it names whoever owns the machine."""
    uid, gid = os.getuid(), os.getgid()
    lines = ["root:x:0:0:root:/root:/usr/sbin/nologin", "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin"]
    if uid not in (0, 65534):
        lines.append(f"reader:x:{uid}:{gid}:reader:/work:/usr/sbin/nologin")
    users = Path(workdir) / ".re_passwd"
    users.write_text("\n".join(lines) + "\n", encoding="utf-8")
    users.chmod(0o644)
    return ["-v", f"{users}:/etc/passwd:ro"]


class ContainerBackend(Backend):
    """CI and Cloud Run: an image per runtime, built from runtime/Dockerfile and run without a network.

    The image is tagged by its pins and its definition: `re-examples:py{python}-{runtime key}-{definition hash}`, the
    definition being the Dockerfile and its pinned base (dockerfile_key).
    With a registry (`registry`, or RE_EXAMPLES_REGISTRY, such as `{region}-docker.pkg.dev/{project}/runtime`),
    images are a cache every run shares: `prepare` pulls `{registry}/{tag}` and only when that fails builds it and
    pushes it, so each runtime is built once. The caller signs the engine in to the registry first. A failed push
    only costs the next run a build, so it warns rather than failing the examples. Without a registry, as in a
    book repository's own checks, the image is built on the runner every time and nothing is pushed.

    Inside the container an example sees what the venv backend gives it: the same clean environment, HOME in its
    scratch folder, and the caller's user and group, so it can write its report into the mounted folder. That user has
    a name there too (named_user): the image knows only its own.
    """
    name = "container"

    def __init__(self, engine: str = "docker", repository: str = "re-examples", registry: str | None = None,
                 models_repository: str = "re-models"):
        self.engine = engine
        self.repository = repository
        self.models_repository = models_repository
        self.registry = (os.environ.get("RE_EXAMPLES_REGISTRY", "") if registry is None else registry).strip().rstrip("/")

    def tag(self, runtime: Runtime) -> str:
        """The image's name without a registry: the same locally and in CI, so it's what a description records. Its
        last part is the image definition's hash, which affected.py compares between runs."""
        definition = models_dockerfile_key(runtime.python) if runtime.models else dockerfile_key(runtime.python)
        return f"{self.repository}:py{runtime.python}-{runtime.key}-{definition}"

    def image(self, runtime: Runtime) -> str:
        """The image as the engine names it: pulled from, pushed to and run from the registry when there is one."""
        return f"{self.registry}/{self.tag(runtime)}" if self.registry else self.tag(runtime)

    def build_command(self, runtime: Runtime, context: Path) -> list[str]:
        """The pins' image. For a runtime with models, the base that models_build_command's layer goes on."""
        target = self.base_image(runtime) if runtime.models else self.image(runtime)
        base = base_for(runtime.python)
        return [self.engine, "build", "--quiet", "-f", str(DOCKERFILE), "--build-arg", f"BASE={base['image']}",
                "--build-arg", f"PACKAGES={' '.join(base['packages'])}", "-t", target, str(context)]

    def base_image(self, runtime: Runtime) -> str:
        """A local name for the pins' image under a runtime with models: built, never pushed."""
        return f"{self.repository}-base:py{runtime.python}-{runtime.key}-{dockerfile_key(runtime.python)}"

    def models_tag(self, runtime: Runtime) -> str:
        """The models' own image (models.Dockerfile), without a registry: named by the models and its definition alone,
        so every runtime with the same models, whatever its pins, shares it."""
        return (f"{self.models_repository}:{model_files.digest(runtime.model_list())[:16]}-"
                f"{models_image_key(runtime.python)}")

    def models_image(self, runtime: Runtime) -> str:
        return f"{self.registry}/{self.models_tag(runtime)}" if self.registry else self.models_tag(runtime)

    def models_build_command(self, runtime: Runtime, context: Path) -> list[str]:
        """The models' own image: fetched on the pinned Python image, then on their own (FROM scratch)."""
        return [self.engine, "build", "--quiet", "-f", str(MODELS_DOCKERFILE),
                "--build-arg", f"BASE={base_for(runtime.python)['image']}",
                "--build-arg", f"BASE_URL={model_files.settings()['base_url']}",
                "--build-arg", f"CACHE={model_files.settings()['image_cache']}",
                "--build-arg", f"SOURCE_DATE_EPOCH={EPOCH}", "-t", self.models_image(runtime), str(context)]

    def with_models_build_command(self, runtime: Runtime, context: Path) -> list[str]:
        """The runtime's image: the pins' image with the models' layer copied on (with-models.Dockerfile)."""
        return [self.engine, "build", "--quiet", "-f", str(WITH_MODELS_DOCKERFILE),
                "--build-arg", f"PINS={self.base_image(runtime)}", "--build-arg", f"MODELS={self.models_image(runtime)}",
                "--build-arg", f"CACHE={model_files.settings()['image_cache']}",
                "--build-arg", f"SOURCE_DATE_EPOCH={EPOCH}", "-t", self.image(runtime), str(context)]

    def _pulled(self, image: str) -> bool:
        return subprocess.run([self.engine, "pull", "--quiet", image], capture_output=True, text=True).returncode == 0

    def _push(self, image: str) -> None:
        """A failed push only costs the next run a build, so it warns rather than failing the examples."""
        r = subprocess.run([self.engine, "push", "--quiet", image], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"warning: could not push {image}, so the next run builds it again: {r.stderr.strip()[-500:]}",
                  file=sys.stderr)

    def prepare(self, runtime: Runtime, context: Path | None = None) -> None:
        if self.registry and self._pulled(self.image(runtime)):
            return                                  # an earlier run built it
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "requirements.txt").write_text(runtime.requirements)
            r = subprocess.run(self.build_command(runtime, Path(tmp)), capture_output=True, text=True)
            if r.returncode != 0:
                raise ExamplesError(f"could not build the example image: {build_failure(r.stderr)}")
        if runtime.models:
            # the models' own image, built once for every runtime that loads them: pulled when a registry has it
            if not (self.registry and self._pulled(self.models_image(runtime))):
                with tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "models.json").write_text(json.dumps([m.as_json() for m in runtime.model_list()]))
                    shutil.copy(FETCH_MODELS, Path(tmp) / "fetch_models.py")
                    r = subprocess.run(self.models_build_command(runtime, Path(tmp)), capture_output=True, text=True)
                    if r.returncode != 0:
                        raise ExamplesError(f"could not fetch the pinned model files: {r.stderr.strip()[-2000:]}")
                if self.registry:
                    self._push(self.models_image(runtime))
            with tempfile.TemporaryDirectory() as tmp:          # nothing to send: both parts are images
                r = subprocess.run(self.with_models_build_command(runtime, Path(tmp)), capture_output=True, text=True)
                if r.returncode != 0:
                    raise ExamplesError(f"could not add the pinned model files to the example image: {r.stderr.strip()[-2000:]}")
        if self.registry:
            self._push(self.image(runtime))

    def command(self, runtime: Runtime, workdir: Path, example: str, seed: int | None = None) -> tuple[list[str], dict]:
        extra = model_files.env(model_files.settings()["image_cache"]) if runtime.models else {}
        inside = {k: v for k, v in _clean_env({"HOME": "/work", "RE_EXAMPLE_REPORT": "/work/.re_report.json", **extra},
                                              seed).items()
                  if k != "PATH"}               # the image's own PATH finds its Python
        user = ["--user", f"{os.getuid()}:{os.getgid()}", *named_user(workdir)] if hasattr(os, "getuid") else []
        return [self.engine, "run", "--rm", "--network", "none", *user, "-v", f"{workdir}:/work", "-w", "/work",
                *[x for k, v in sorted(inside.items()) for x in ("-e", f"{k}={v}")], self.image(runtime),
                "python", *RUN_FLAGS, ".re_harness.py", example], _clean_env({})

    def describe(self, runtime: Runtime) -> dict:
        return dict(super().describe(runtime), image=self.tag(runtime), network="none",
                    base=base_for(runtime.python)["image"])


def build_failure(stderr: str) -> str:
    """Why an image didn't build. The build's last lines name only the Dockerfile's step, so pip's own errors from the
    step that failed come first: "ERROR: Cannot install ...", and what it says the conflict is caused by."""
    lines = [re.sub(r"^\s*(?:#\d+ )?\d+\.\d+ ", "", line).rstrip() for line in stderr.splitlines()]   # BuildKit's step and time
    pip, keep = [], False
    for line in lines:
        if re.match(r"^(ERROR|error):", line) and "failed to solve" not in line:
            keep = True
        if keep and line.strip() and not line.startswith(("--------", "Dockerfile:")):
            pip.append(line.strip())
        if keep and not line.strip():
            keep = False
    tail = stderr.strip()[-1200:]
    return ("\n".join(pip[:30]) + "\n" + tail) if pip else stderr.strip()[-2000:]


def backend_named(name: str, block_network: bool = True, fresh: bool = False) -> Backend:
    if name == "venv":
        return VenvBackend(block_network, fresh=fresh)
    if fresh:
        raise ValueError("only the venv backend builds a fresh runtime: a container's image is the same on every run")
    if name == "container":
        return ContainerBackend()
    if name == "host":
        return HostBackend()
    raise ValueError(f"unknown examples backend {name!r}: use venv, container or host")


# ---------------------------------------------------------------- running


def check_pins(runtime: Runtime, backend: Backend) -> resolve.Resolution | None:
    """The resolver's reading of the pins, when this backend is about to install them; None when it isn't."""
    if not backend.installs or not runtime.pins() or backend.ready(runtime):
        return None
    found = resolve.check(runtime.python, runtime.requirements, runtime.pins(), env=credential_free_env(),
                          extra_args=BEST_MATCH if runtime.indexes() else None)
    if found.outcome == "unsatisfiable":
        raise UnsatisfiablePins(found)
    return found


def parse_seeds(text: str | None) -> list[int]:
    """`0,1` as [0, 1]: the hash seeds a run uses, each once, in order. None or empty: [run] seed alone."""
    if not text:
        return [int(run_settings()["seed"])]
    try:
        seeds = [int(x) for x in text.split(",") if x.strip()]
    except ValueError:
        raise ExamplesError(f"--seeds takes whole numbers separated by commas, such as 0,1, not {text!r}") from None
    if not seeds or any(not 0 <= x <= 4294967295 for x in seeds) or len(set(seeds)) != len(seeds):
        raise ExamplesError(f"--seeds takes different whole numbers from 0 to 4294967295, such as 0,1, not {text!r}")
    return seeds


def run_examples(book: Book, backend: Backend, timeout: float = 120, only: list[str] | None = None,
                 prepared: bool = False, seeds: list[int] | None = None, jobs: int = 1,
                 seconds: dict[str, float] | None = None) -> tuple[list[ExampleResult], dict]:
    """Every example, or those in `only`, in the pinned runtime. `prepared` says the caller has already read the pins and
    built the runtime (as the choice of affected examples does, to read what it installs). With `seeds`, each example
    runs once under each hash seed, the first one's output compared with the book's, and passes only when every
    seed's output is the same as that one's (same_under_seeds). With `jobs` above 1, up to that many run side by side,
    packed by `seconds`, each one's time in the last run (side_by_side)."""
    runtime = read_runtime(book.root)
    if not prepared:
        check_pins(runtime, backend)
        backend.prepare(runtime)
    seeds = list(seeds) if seeds else [int(run_settings()["seed"])]

    def one(eid: str) -> ExampleResult:
        first = run_one(book, eid, runtime, backend, timeout, seeds[0])
        return same_under_seeds(first, [run_one(book, eid, runtime, backend, timeout, seed) for seed in seeds[1:]])

    ids = [eid for eid in sorted(book.examples) if not only or eid in only]
    results = side_by_side(ids, one, jobs, seconds or {}, timeout)
    described = backend.describe(runtime)
    return results, (dict(described, seeds=seeds) if len(seeds) > 1 else described)


def same_under_seeds(first: ExampleResult, others: list[ExampleResult]) -> ExampleResult:
    """`first` fails when another seed's run ended differently or printed anything else: Python's string hashing, and so
    the order of a set or of a dict built from one, changes with the seed, and a reader's own Python picks a random
    seed for every run. Its seed_diff says how."""
    for other in others:
        first.seeds.extend(other.seeds)
        if first.seed_diff:
            continue
        a, b = normalize_output(first.stdout), normalize_output(other.stdout)
        drawn = sorted(n for n in set(first.svgs) | set(other.svgs) if first.svgs.get(n) != other.svgs.get(n))
        if drawn and a == b and first.exit_code == other.exit_code:
            first.seed_diff = (f"the figure depends on the hash seed: {', '.join(f'figures/{n}.svg' for n in drawn)} "
                               f"differs under seeds {first.seeds[0]} and {other.seeds[0]}")
            first.passing = False
            continue
        if a != b or first.exit_code != other.exit_code:
            seed_a, seed_b = first.seeds[0], other.seeds[0]
            diff = "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(),
                                                  f"{first.example_id} (PYTHONHASHSEED={seed_a})",
                                                  f"{first.example_id} (PYTHONHASHSEED={seed_b})", lineterm=""))
            ended = "" if first.exit_code == other.exit_code else \
                f"exit code {first.exit_code} under seed {seed_a}, {other.exit_code} under seed {seed_b}\n"
            first.seed_diff = f"the output depends on the hash seed:\n{ended}{diff}".rstrip()
            first.passing = False
    return first


def installed(runtime: Runtime, backend: Backend, timeout: float = 120) -> dict:
    """What the runtime has installed, read inside it by the harness (`--metadata`), with the network blocked as for an
    example: each distribution's version, the names it can be imported as and what it requires, and the standard
    library's module names. Only metadata is read: no package's code runs. The runtime must already be prepared."""
    with tempfile.TemporaryDirectory(prefix="re-metadata-") as tmp:
        work = Path(tmp) / "examples"
        work.mkdir()
        shutil.copy(HARNESS, work / ".re_harness.py")
        cmd, env = backend.command(runtime, work, "--metadata")
        try:
            r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ExamplesError(f"reading the runtime's installed packages took more than {timeout:g} seconds") from None
        report = work / ".re_report.json"
        if r.returncode != 0 or not report.exists():
            raise ExamplesError(f"could not read the runtime's installed packages: {r.stderr.strip()[-500:] or r.returncode}")
        return json.loads(report.read_text(encoding="utf-8"))


def run_one(book: Book, eid: str, runtime: Runtime, backend: Backend, timeout: float,
            seed: int | None = None) -> ExampleResult:
    example = book.examples[eid]
    seed = int(run_settings()["seed"]) if seed is None else seed
    with tempfile.TemporaryDirectory(prefix="re-example-") as tmp:
        # "work", as the container mounts it at /work: a path out of the folder and back into examples/ fails here too
        work = Path(tmp) / "work"
        shutil.copytree(book.root / "examples", work, ignore=shutil.ignore_patterns("*.out", "__pycache__", ".python-version", "requirements.txt"))
        drawn = work / drawn_folder()
        shutil.rmtree(drawn, ignore_errors=True)        # the committed figures stay out, so what's here after is drawn
        shutil.copy(HARNESS, work / ".re_harness.py")
        cmd, env = backend.command(runtime, work, f"{eid}.py", seed)
        start = time.monotonic()
        try:
            r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout)
            code, stdout, stderr = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired as e:
            code, stdout, stderr = 124, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), f"timed out after {timeout:g} seconds"
        seconds = round(time.monotonic() - start, 2)
        report = {}
        if (work / ".re_report.json").exists():
            report = json.loads((work / ".re_report.json").read_text())
        svgs = {p.stem: p.read_text(encoding="utf-8", errors="replace")
                for p in sorted(drawn.glob("*.svg"))} if drawn.is_dir() else {}
    same, diff = compare(eid, stdout, example.expected)
    found, differences = compare_figures(book, svgs)
    versions = dict({"python": report.get("python", runtime.python)}, **dict(sorted(report.get("loaded", {}).items())))
    tail = "\n".join(stderr.strip().splitlines()[-15:])
    if code == 0 and differences:
        diff = "\n".join(filter(None, [diff, *differences]))
    return ExampleResult(eid, passing=(code == 0 and same and not differences), exit_code=code, stdout=stdout,
                         expected=example.expected, diff=diff if code == 0 else "", stderr_tail=tail, versions=versions,
                         direct=report.get("direct", []), seconds=seconds, seeds=[seed], figures=found, svgs=svgs)


def drawn_folder() -> str:
    """Where in examples/ an example's figures go: data/figures.toml's [format] folder, inside the examples' copy."""
    from . import figures
    return Path(figures.folder()).relative_to("examples").as_posix()


def compare_figures(book: Book, svgs: dict[str, str]) -> tuple[list[dict], list[str]]:
    """Each figure an example wrote, compared with the book's (figures.compare): its report entry, and how each one
    that fails differs. One the book doesn't have yet fails until it's recorded."""
    from . import figures
    entries, differences = [], []
    for name, text in sorted(svgs.items()):
        rel = f"{figures.folder()}/{name}.svg"
        committed = book.root / rel
        if not committed.is_file():
            why = [f"{rel} isn't in the book yet: record it with re-check examples --record"]
        else:
            why = figures.compare(committed.read_text(encoding="utf-8", errors="replace"), text)
        entry = {"name": name, "file": rel, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "passing": not why}
        if why:
            entry["differences"] = why
            differences += [f"{rel}: {w}" for w in why]
        entries.append(entry)
    return entries, differences


def record_figures(book: Book, result: ExampleResult) -> list[str]:
    """What `--record` writes for an example besides its output: each figure it drew, and the removal of each one its
    recorded output named before that it no longer draws. The files written, relative to the book."""
    from . import figures
    folder = book.root / figures.folder()
    written = []
    for name, text in sorted(result.svgs.items()):
        path = folder / f"{name}.svg"
        if not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != text:
            folder.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(f"{figures.folder()}/{name}.svg")
    for name in figures.printed(result.expected):
        path = folder / f"{name}.svg"
        if name not in result.svgs and path.is_file():
            path.unlink()
            written.append(f"{figures.folder()}/{name}.svg (removed)")
    return written


def results_json(results: list[ExampleResult], runtime: dict, outcome: str | None = None) -> dict:
    """The report: each example's result. With `outcome`, the check's verdict too: passed, failed (an example ran and
    didn't match), unsatisfiable (the pins can't be installed together, so nothing ran) or error (the runtime couldn't
    be built for another reason)."""
    out = {"outcome": outcome} if outcome else {}
    return {**out, "runtime": runtime, "passing": sum(r.passing for r in results), "total": len(results),
            "examples": [r.report_entry() for r in results]}


def describe_versions(versions: dict, direct: list[str]) -> str:
    """'Python 3.12.15 · pandas 2.2.3': the Python version and every library the example imports directly."""
    parts = [f"Python {versions['python']}"] if "python" in versions else []
    parts += [f"{d} {versions[d]}" for d in direct if d in versions]
    return " · ".join(parts)


# ---------------------------------------------------------------- side by side


# The share of the limit an example's last time may take, multiplied by the examples running beside it, for it to share
# the machine: each starts its numeric libraries' threads as if the machine were its own, so beside N others a busy one
# may take up to N times as long. Half leaves the limit twice that worst case.
SHARE_OF_LIMIT = 0.5


def plan_side_by_side(ids: list[str], seconds: dict[str, float], jobs: int, timeout: float) -> tuple[list[str], list[str]]:
    """Which examples share the machine, longest first so the last to start are the shortest, and which run alone after
    them: one with no recorded time, and one whose time beside `jobs` - 1 others could near the limit."""
    shared, alone = [], []
    for eid in ids:
        t = seconds.get(eid)
        fits = isinstance(t, (int, float)) and not isinstance(t, bool) and 0 <= t and t * jobs <= timeout * SHARE_OF_LIMIT
        (shared if fits else alone).append(eid)
    shared.sort(key=lambda eid: (-seconds[eid], eid))
    return shared, alone


def side_by_side(ids: list[str], run, jobs: int, seconds: dict[str, float], timeout: float) -> list:
    """`run` for each example, `jobs` at a time where plan_side_by_side lets them share, the rest one at a time after,
    in `ids`' order either way. Each run is a process of its own, in a scratch folder of its own, so only the time it
    takes can change with what runs beside it. One job runs every example in turn, as before."""
    if jobs <= 1 or len(ids) < 2:
        return [run(eid) for eid in ids]
    from concurrent.futures import ThreadPoolExecutor
    shared, alone = plan_side_by_side(ids, seconds, jobs, timeout)
    done = {}
    if shared:
        with ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="re-example") as pool:
            for eid, result in zip(shared, pool.map(run, shared)):
                done[eid] = result
    for eid in alone:
        done[eid] = run(eid)
    return [done[eid] for eid in ids]


def recorded_seconds(report: dict | None) -> dict[str, float]:
    """Each example's time from a run's report: a --report file, or an edition's examples.json, whose examples that
    didn't run keep the time of the run that did."""
    out = {}
    for e in (report or {}).get("examples") or []:
        if isinstance(e, dict) and isinstance(e.get("example_id"), str) and isinstance(e.get("seconds"), (int, float)) \
                and not isinstance(e.get("seconds"), bool) and e["seconds"] > 0:
            out[e["example_id"]] = float(e["seconds"])
    return out
