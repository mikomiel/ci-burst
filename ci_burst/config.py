"""Strict TOML configuration for one bounded deployment.

The configuration is product input, not a deployment record: it names no
private host, credential or account. Every value is validated once, here, so a
typo cannot silently widen scope. Unknown keys and sections are refused rather
than ignored -- an unrecognized setting is far more likely to be a mistake than
an extension point.

Placement is configured as an ordered list of availability-zone candidates. The
original single-zone key remains supported and is normalized to a one-candidate
list, so no consumer chooses between two placement shapes. An optional ordered
instance-type list multiplies those candidates into one pool per type; the same
type-major order is the priority the controller falls back through.
"""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigRefusal
from .money import parse_money

#: Contracts whose response shapes this source validates. A contract is a
#: declared interface, not proof of live semantics: see ``qualification``.
SUPPORTED_CONTRACTS = {
    "forgejo-17.0.1-runners-jobs": (
        "GET /api/v1/repos/{owner}/{repo}/actions/runners/jobs returns a JSON "
        "array of ActionRunJob records; a record is eligible demand when its "
        "status is waiting and its complete runs_on set is supported by the "
        "configured worker labels; status blocked is dependency-blocked work, "
        "and needs is metadata that never decides eligibility."
    ),
}

QUALIFICATIONS = ("fixtures-only", "live-verified")

#: The largest ``controller.max_instances``. ``report`` holds its history records to the same bound.
MAX_INSTANCES = 16

_DEPLOYMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$")
#: ``https``, a host name, IPv4 or bracketed IPv6 address, an optional port and an optional path.
_BASE_URL = re.compile(
    r"https://(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)*"
)
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_TEMPLATE_NAME = re.compile(r"^[A-Za-z0-9()\\./_ -]{3,128}$")
#: EC2 subnet identifiers are ``subnet-`` followed by exactly 8 or 17
#: hexadecimal characters. Any other length would reach the provider as a
#: malformed identifier instead of being refused here.
_SUBNET = re.compile(r"^subnet-(?:[0-9a-f]{8}|[0-9a-f]{17})$")

#: EC2 instance identifiers have the same two lengths.
_INSTANCE = re.compile(r"^i-(?:[0-9a-f]{8}|[0-9a-f]{17})$")

#: Keys accepted inside one ``[[aws.availability_zones]]`` table.
_ZONE_CANDIDATE_KEYS = ("zone", "subnet_id", "launch_template_version")

#: One EC2 instance type name: a family and a size, such as ``m7g.xlarge``.
#: Both parts may carry a hyphen, as ``u-6tb1.112xlarge`` and
#: ``m7i.metal-24xl`` do; a leading, trailing or doubled hyphen is refused.
#: The list is validated here because every configured type multiplies the
#: placement pools an admission prices.
INSTANCE_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_INSTANCE_TYPE_LENGTH = 64

#: How many instance types one deployment may list. Every admission prices
#: every configured type in every configured zone, so the bound keeps those
#: synchronous provider reads predictable.
_MAX_INSTANCE_TYPES = 4
#: ``export`` reads the watched types in the same request as the listed ones.
MAX_WATCHED_TYPES = 8
DEFAULT_WATCH_SAVING_PERCENT = 5
#: The worker's own lifetime. ``deploy/runner/bootstrap.sh`` arms its shutdown with this literal and ends
#: its job earlier; a test compares the two. ``apply`` admits only under it (``Config.require_worker_lifetime``, #138).
WORKER_LIFETIME_SECONDS = 3600

#: EC2 takes 16384 bytes of user data and ``deploy/runner/bootstrap.sh`` uses most of them. This bounds what is
#: filled into it, the URL and the comma-joined labels, and leaves the script room to grow; a test compares them.
MAX_BOOTSTRAP_VALUE_BYTES = 256

#: The queue-wait record, beside the scaling ledger (``Controller._queue_wait`` owns its format). The ledger may
#: not have this name while ``controller.min_queue_wait_seconds`` is above zero: ``apply`` would replace it.
#: The exact name is refused here; the run refuses any path that is the same file as the ledger.
QUEUE_SEEN_FILE = "queue-seen.json"

#: The prune's state file, beside the scaling ledger (``registration_prune.py`` owns its format). The ledger may
#: not have this name: the prune would replace the database with JSON.
REGISTRATION_STATE_FILE = "registrations.json"


@dataclass(frozen=True)
class ForgejoConfig:
    base_url: str
    repository: str
    token_env: str | None
    token_file: Path | None
    contract: str
    qualification: str
    timeout_seconds: int
    max_response_bytes: int


@dataclass(frozen=True)
class WorkerConfig:
    labels: tuple


@dataclass(frozen=True)
class ControllerConfig:
    """How many owned workers one deployment may run at once, and for how long.

    The default of one preserves the original single-slot behaviour; the
    supported range is small on purpose, because every slot is a separate
    reservation against the same allowance.

    ``pass_deadline_seconds`` bounds one ``apply`` pass, including its provider
    reads. Its accepted range is 30..290. The default leaves room below the
    shipped unit's ``TimeoutStartSec=300`` for a call in flight; a value near
    290 does not (docs/scheduling.md). ``reap``, ``status`` and ``export`` keep their own behaviour
    and do not take it.

    ``claim_grace_seconds`` is how long a launch that is still booting or
    running covers one waiting job, so that the next pass does not launch
    another worker for the same job. Its default equals the claim window of the
    published bootstrap; there is no off value, because a grace of zero would
    remove the protection against a repeat launch.

    ``min_queue_wait_seconds`` is how long a waiting job must have been in the
    queue before a launch may cover it; Forgejo reports no queued-at time, so the
    controller measures it from the pass that first saw the job. The default of
    zero turns the hold off.
    """

    max_instances: int
    pass_deadline_seconds: int
    claim_grace_seconds: int
    min_queue_wait_seconds: int


@dataclass(frozen=True)
class ZoneCandidate:
    """One entry in the ordered placement list.

    ``subnet_id`` is ``None`` only for the legacy single-zone form, where the
    network choice stays in the launch template. A configured candidate list
    always names a subnet, because the fallback needs a placement the template
    does not already pin.
    """

    availability_zone: str
    subnet_id: str | None
    launch_template_version: int


@dataclass(frozen=True)
class AwsConfig:
    """One Region, an ordered zone list, and an ordered instance-type list.

    ``instance_types`` is empty for the original single-type form: the launch
    template's own ``InstanceType`` is then the only pool per candidate. A
    non-empty tuple multiplies every candidate into one pool per type, in
    type-major order, and the template's type is no longer launched on its own.
    """

    region: str
    zones: tuple
    instance_types: tuple
    launch_template_name: str
    launch_template_version: int
    max_spot_price: int
    max_lifetime_seconds: int
    price_max_age_seconds: int
    profile: str | None
    #: ``None`` when the key is absent: ``export`` reads and publishes nothing about a router.
    router_instance_id: str | None = None
    #: A listed type this many percent cheaper than the first goes first; 0 keeps the listed order.
    prefer_cheaper_by_percent: int = 0
    #: Types whose price ``export`` compares with the listed ones; none of them is a candidate of a new launch.
    watch_instance_types: tuple = ()
    watch_saving_percent: int = DEFAULT_WATCH_SAVING_PERCENT


@dataclass(frozen=True)
class BudgetConfig:
    window_seconds: int
    allowance: int
    non_compute_allowance: int
    #: Estimated non-compute cost of one instance-hour (public IPv4 and EBS),
    #: added to tracked cost. Zero keeps a deployment that never configured it
    #: tracking compute only.
    incidental_per_hour: int


@dataclass(frozen=True)
class StateConfig:
    database: Path


@dataclass(frozen=True)
class RegistrationCleanupConfig:
    """The optional prune of ended workers' runner registrations; docs/observation.md owns the keys."""

    token_env: str | None
    token_file: Path | None
    cap: int
    margin_seconds: int


@dataclass(frozen=True)
class Config:
    deployment: str
    path: Path
    forgejo: ForgejoConfig
    worker: WorkerConfig
    controller: ControllerConfig
    aws: AwsConfig
    budget: BudgetConfig
    state: StateConfig
    #: ``None`` when the ``[registration_cleanup]`` table is absent: no prune.
    registration_cleanup: RegistrationCleanupConfig | None = None
    #: The files of each configured channel, or ``None`` when ``[notify]`` is absent: no message.
    notify: dict | None = None

    @property
    def forge_timeout_seconds(self):
        """The timeout of one request to the forge."""
        return self.forgejo.timeout_seconds

    @property
    def hourly_ceiling(self):
        """The micros for one hour of all workers at the highest price."""
        return (self.aws.max_spot_price + self.budget.incidental_per_hour) * self.controller.max_instances

    def require_worker_lifetime(self):
        """Refuse admission unless ``aws.max_lifetime_seconds`` is the lifetime the worker bootstrap arms.

        The expiry tag and the cost reservation of a new worker come from the configured value, its shutdown and its
        job bound from the bootstrap's literal: one clock, not two (#138). Only admission refuses, so ``reap``,
        ``status``, ``export`` and ``plan`` keep working on a file that still holds another value.
        """
        if self.aws.max_lifetime_seconds != WORKER_LIFETIME_SECONDS:
            raise ConfigRefusal(
                "WORKER_LIFETIME_MISMATCH",
                f"aws.max_lifetime_seconds must be {WORKER_LIFETIME_SECONDS}, the lifetime that the worker bootstrap "
                "arms on the instance; apply admits nothing until it is",
            )

    def require_live_contract(self):
        """Refuse live admission until the operator declares live evidence."""
        if self.forgejo.qualification != "live-verified":
            raise ConfigRefusal(
                "FORGEJO_CONTRACT_UNQUALIFIED",
                "forgejo.qualification is fixtures-only; live provisioning needs "
                "an operator-qualified API contract",
            )


def _fail(where, message):
    raise ConfigRefusal("CONFIG_INVALID", f"{where}: {message}")


def _table(value, where, allowed):
    if not isinstance(value, dict):
        _fail(where, "must be a table")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        _fail(where, f"unknown key(s) {', '.join(unknown)}")
    return value


def _string(table, key, where, *, required=True, pattern=None, pattern_name=""):
    value = table.get(key)
    if value is None:
        if required:
            _fail(f"{where}.{key}", "is required")
        return None
    if not isinstance(value, str) or not value:
        _fail(f"{where}.{key}", "must be a non-empty string")
    if pattern is not None and not pattern.fullmatch(value):
        _fail(f"{where}.{key}", f"must match {pattern_name or pattern.pattern}")
    return value


def _integer(table, key, where, *, minimum, maximum, required=True):
    value = table.get(key)
    if value is None:
        if required:
            _fail(f"{where}.{key}", "is required")
        return None
    if type(value) is not int:
        _fail(f"{where}.{key}", "must be an integer")
    if not minimum <= value <= maximum:
        _fail(f"{where}.{key}", f"must be between {minimum} and {maximum}")
    return value


def _money(table, key, where, *, required=True):
    value = table.get(key)
    if value is None:
        if required:
            _fail(f"{where}.{key}", "is required")
        return None
    try:
        return parse_money(value, f"{where}.{key}")
    except ValueError as error:
        _fail(f"{where}.{key}", str(error).split(": ", 1)[-1])


def _https_url(table, where):
    value = _string(table, "base_url", where)
    if not _BASE_URL.fullmatch(value):
        _fail(
            f"{where}.base_url",
            "must be an https URL of a host, an optional port and an optional path (letters, digits and ._~- "
            "between slashes), without a trailing slash",
        )
    return value


def _labels(table, where):
    value = table.get("labels")
    if not isinstance(value, list) or not value:
        _fail(f"{where}.labels", "must be a non-empty array")
    seen = set()
    for index, label in enumerate(value):
        if not isinstance(label, str) or not _LABEL.fullmatch(label):
            _fail(f"{where}.labels[{index}]", "must be a plain runner label such as \"example:host\"")
        if label in seen:
            _fail(f"{where}.labels[{index}]", "must be unique")
        seen.add(label)
    return tuple(value)


def _zone_candidate_refusal(where, message):
    """Refuse a malformed ordered placement list with its own stable reason."""
    raise ConfigRefusal("ZONE_CANDIDATES_INVALID", f"{where}: {message}")


def _zone_candidates(aws_table, region, default_version):
    """Return the ordered launch candidates for either supported input form.

    ``aws.availability_zone`` (the original setting) becomes one candidate with
    no subnet override. ``aws.availability_zones`` is an ordered array of
    tables; each entry needs a zone and a subnet and may pin its own template
    version. The two forms are mutually exclusive because one deployment cannot
    have both an implicit and an explicit order.
    """
    listed = aws_table.get("availability_zones")
    single = aws_table.get("availability_zone")
    if listed is not None and single is not None:
        _zone_candidate_refusal(
            "aws",
            "availability_zone and availability_zones are mutually exclusive; "
            "use the ordered list to configure fallback",
        )
    if listed is None:
        if single is None:
            _fail("aws", "availability_zone or availability_zones is required")
        zone = _string(aws_table, "availability_zone", "aws")
        if not re.fullmatch(re.escape(region) + r"[a-z]", zone):
            _fail("aws.availability_zone", "must be a zone letter suffix of the configured Region")
        return (ZoneCandidate(availability_zone=zone, subnet_id=None, launch_template_version=default_version),)
    if not isinstance(listed, list):
        _zone_candidate_refusal("aws.availability_zones", "must be an array of tables")
    if not listed:
        _zone_candidate_refusal("aws.availability_zones", "must contain at least one candidate")
    seen = set()
    candidates = []
    for index, entry in enumerate(listed):
        where = f"aws.availability_zones[{index}]"
        if not isinstance(entry, dict):
            _zone_candidate_refusal(where, "must be a table")
        unknown = sorted(set(entry) - set(_ZONE_CANDIDATE_KEYS))
        if unknown:
            _zone_candidate_refusal(where, "unknown key(s) " + ", ".join(unknown))
        zone = entry.get("zone")
        if not isinstance(zone, str) or not zone:
            _zone_candidate_refusal(f"{where}.zone", "must be a non-empty string")
        if not re.fullmatch(re.escape(region) + r"[a-z]", zone):
            _zone_candidate_refusal(f"{where}.zone", "must be a zone letter suffix of the configured Region")
        if zone in seen:
            _zone_candidate_refusal(f"{where}.zone", "must be unique across candidates")
        seen.add(zone)
        subnet = entry.get("subnet_id")
        if not isinstance(subnet, str) or not _SUBNET.fullmatch(subnet):
            _zone_candidate_refusal(
                f"{where}.subnet_id",
                'must be a subnet id: "subnet-" followed by 8 or 17 hexadecimal characters',
            )
        version = entry.get("launch_template_version", default_version)
        if type(version) is not int or not 1 <= version <= 10_000:
            _zone_candidate_refusal(
                f"{where}.launch_template_version", "must be an integer between 1 and 10000"
            )
        candidates.append(
            ZoneCandidate(
                availability_zone=zone,
                subnet_id=subnet,
                launch_template_version=version,
            )
        )
    return tuple(candidates)


def _instance_types_refusal(where, message):
    """Refuse a malformed instance-type list with its own stable reason."""
    raise ConfigRefusal("INSTANCE_TYPES_INVALID", f"{where}: {message}")


def _instance_types(aws_table):
    """Return the ordered instance types, or an empty tuple for the template.

    ``aws.instance_types`` is optional and authoritative when present: every
    configured type becomes one pool in every configured zone, and the launch
    template's own ``InstanceType`` is only the reference type the operator
    check compares against. An absent key keeps the original single-type
    behaviour instead of guessing a list from the provider.
    """
    where = "aws.instance_types"
    listed = aws_table.get("instance_types")
    if listed is None:
        return ()
    return _type_names(listed, where, _MAX_INSTANCE_TYPES)


def _type_names(listed, where, maximum):
    """Return a non-empty, bounded list of unique instance type names as a tuple."""
    if not isinstance(listed, list) or not listed:
        _instance_types_refusal(where, "must be a non-empty array of instance type names")
    if len(listed) > maximum:
        _instance_types_refusal(where, f"must list at most {maximum} instance types")
    seen = set()
    for index, entry in enumerate(listed):
        if not isinstance(entry, str) or not INSTANCE_TYPE_PATTERN.fullmatch(entry) or len(entry) > MAX_INSTANCE_TYPE_LENGTH:
            _instance_types_refusal(
                f"{where}[{index}]",
                'must be an instance type name such as "m7g.xlarge"',
            )
        if entry in seen:
            _instance_types_refusal(f"{where}[{index}]", "must be unique")
        seen.add(entry)
    return tuple(listed)


def _default(value, fallback):
    return fallback if value is None else value


def _token_source(table, where, config_path):
    """Return ``(token_env, token_file)`` with exactly one configured."""
    has_env = "token_env" in table
    has_file = "token_file" in table
    if has_env and has_file:
        _fail(f"{where}.token_file", f"must not be set together with {where}.token_env")
    if not has_env and not has_file:
        _fail(f"{where}.token_env or {where}.token_file", "exactly one is required")
    if has_env:
        return _string(table, "token_env", where, pattern=_ENV_NAME, pattern_name="ENV_NAME"), None
    value = _string(table, "token_file", where)
    # Keep the lexical path without following a final symbolic link: the token
    # loader opens it with O_NOFOLLOW so a link at the path is refused there.
    return None, Path(os.path.abspath(config_path.parent / value))


def _same_token_file(first, second):
    """Whether two token paths resolve to one file, including links and hard links."""
    if os.path.realpath(first) == os.path.realpath(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _registration_cleanup(raw, forgejo, ledger, config_path):
    """Return the validated prune configuration, or ``None`` when its table is absent."""
    if "registration_cleanup" not in raw:
        return None
    where = "registration_cleanup"
    table = _table(raw[where], where, ("token_env", "token_file", "cap", "margin_seconds"))
    token_env, token_file = _token_source(table, where, config_path)
    if token_env is not None and token_env == forgejo.token_env:
        _fail(f"{where}.token_env", "must differ from forgejo.token_env: the prune never uses the queue token")
    if token_file is not None and forgejo.token_file is not None and _same_token_file(token_file, forgejo.token_file):
        _fail(f"{where}.token_file", "must differ from forgejo.token_file: the prune never uses the queue token file")
    cap = _integer(table, "cap", where, minimum=1, maximum=100, required=False)
    # The worker lifetime only schedules the start of the shutdown, so the margin must cover the shutdown.
    margin_seconds = _integer(table, "margin_seconds", where, minimum=300, maximum=3600, required=False)
    if ledger.name == REGISTRATION_STATE_FILE:
        _fail(
            "state.database",
            f"must not be named {REGISTRATION_STATE_FILE} while [{where}] is set: the prune writes its state there",
        )
    return RegistrationCleanupConfig(
        token_env=token_env,
        token_file=token_file,
        cap=_default(cap, 20),
        margin_seconds=_default(margin_seconds, 600),
    )


#: The files of each notification channel: the required keys, then the optional ones.
_NOTIFY_KEYS = {
    "apprise": (("url_file",), ()),
    "ntfy": (("url_file",), ("token_file",)),
    "pushover": (("token_file", "user_file"), ()),
}


def _notify(raw):
    """Return ``{channel: {key: path}}``, or ``None`` when the ``[notify]`` table is absent."""
    if "notify" not in raw:
        return None
    table = _table(raw["notify"], "notify", _NOTIFY_KEYS)
    if not table:
        _fail("notify", "needs at least one channel table")
    channels = {}
    for channel, value in table.items():
        where = f"notify.{channel}"
        required, optional = _NOTIFY_KEYS[channel]
        value = _table(value, where, required + optional)
        channels[channel] = {}
        for key in required + optional:
            path = _string(value, key, where, required=key in required)
            if path is None:
                continue
            if not os.path.isabs(path):
                _fail(f"{where}.{key}", "must be an absolute path")
            channels[channel][key] = Path(path)
    return channels


def load(path):
    """Load and validate a configuration file, or raise ``ConfigRefusal``."""
    config_path = Path(path)
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigRefusal("CONFIG_MISSING", str(config_path)) from None
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigRefusal("CONFIG_UNREADABLE", f"{config_path}: {error}") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigRefusal("CONFIG_INVALID", f"TOML: {error}") from None

    _table(
        raw,
        "config",
        ("deployment", "controller", "forgejo", "worker", "aws", "budget", "state", "registration_cleanup", "notify"),
    )

    deployment = _string(raw, "deployment", "config", pattern=_DEPLOYMENT, pattern_name="a tag-safe name")

    controller_table = _table(
        raw.get("controller", {}),
        "controller",
        ("max_instances", "pass_deadline_seconds", "claim_grace_seconds", "min_queue_wait_seconds"),
    )
    max_instances = _integer(
        controller_table, "max_instances", "controller", minimum=1, maximum=MAX_INSTANCES, required=False
    )
    pass_deadline_seconds = _integer(
        controller_table,
        "pass_deadline_seconds",
        "controller",
        minimum=30,
        maximum=290,
        required=False,
    )
    claim_grace_seconds = _integer(
        controller_table,
        "claim_grace_seconds",
        "controller",
        minimum=60,
        maximum=1800,
        required=False,
    )
    min_queue_wait_seconds = _integer(
        controller_table,
        "min_queue_wait_seconds",
        "controller",
        minimum=0,
        maximum=3600,
        required=False,
    )
    controller = ControllerConfig(
        max_instances=1 if max_instances is None else max_instances,
        pass_deadline_seconds=240 if pass_deadline_seconds is None else pass_deadline_seconds,
        claim_grace_seconds=300 if claim_grace_seconds is None else claim_grace_seconds,
        min_queue_wait_seconds=0 if min_queue_wait_seconds is None else min_queue_wait_seconds,
    )

    forgejo_table = _table(
        raw.get("forgejo", {}),
        "forgejo",
        (
            "base_url",
            "repository",
            "token_env",
            "token_file",
            "contract",
            "qualification",
            "timeout_seconds",
            "max_response_bytes",
        ),
    )
    contract = _string(forgejo_table, "contract", "forgejo")
    if contract not in SUPPORTED_CONTRACTS:
        _fail("forgejo.contract", "must name a supported contract: " + ", ".join(sorted(SUPPORTED_CONTRACTS)))
    qualification = _string(forgejo_table, "qualification", "forgejo")
    if qualification not in QUALIFICATIONS:
        _fail("forgejo.qualification", "must be one of: " + ", ".join(QUALIFICATIONS))
    repository = _string(forgejo_table, "repository", "forgejo", pattern=_REPOSITORY, pattern_name="owner/name")
    token_env, token_file = _token_source(forgejo_table, "forgejo", config_path)
    forgejo = ForgejoConfig(
        base_url=_https_url(forgejo_table, "forgejo"),
        repository=repository,
        token_env=token_env,
        token_file=token_file,
        contract=contract,
        qualification=qualification,
        timeout_seconds=_integer(forgejo_table, "timeout_seconds", "forgejo", minimum=1, maximum=60, required=False) or 10,
        max_response_bytes=_integer(
            forgejo_table, "max_response_bytes", "forgejo", minimum=1024, maximum=64_000_000, required=False
        )
        or 2_000_000,
    )

    worker_table = _table(raw.get("worker", {}), "worker", ("labels",))
    worker = WorkerConfig(labels=_labels(worker_table, "worker"))

    if len(forgejo.base_url) + len(",".join(worker.labels)) > MAX_BOOTSTRAP_VALUE_BYTES:
        _fail(
            "worker.labels",
            f"joined with commas, plus forgejo.base_url, must be at most {MAX_BOOTSTRAP_VALUE_BYTES} bytes, "
            "because both are filled into the worker user data",
        )

    aws_table = _table(
        raw.get("aws", {}),
        "aws",
        (
            "region",
            "availability_zone",
            "availability_zones",
            "instance_types",
            "prefer_cheaper_by_percent",
            "watch_instance_types",
            "watch_saving_percent",
            "launch_template_name",
            "launch_template_version",
            "max_spot_price",
            "max_lifetime_seconds",
            "price_max_age_seconds",
            "profile",
            "router_instance_id",
        ),
    )
    region = _string(aws_table, "region", "aws", pattern=_REGION, pattern_name="an AWS Region name")
    launch_template_version = _integer(aws_table, "launch_template_version", "aws", minimum=1, maximum=10_000)
    zones = _zone_candidates(aws_table, region, launch_template_version)
    instance_types = _instance_types(aws_table)
    prefer_cheaper = _integer(aws_table, "prefer_cheaper_by_percent", "aws", minimum=0, maximum=99, required=False) or 0
    if prefer_cheaper and len(instance_types) < 2:
        _fail("aws.prefer_cheaper_by_percent", "above 0 needs aws.instance_types with at least two types")
    watched = aws_table.get("watch_instance_types", [])
    watched = () if watched == [] else _type_names(watched, "aws.watch_instance_types", MAX_WATCHED_TYPES)
    if watched and not instance_types:
        _fail("aws.watch_instance_types", "needs a non-empty aws.instance_types to compare with")
    if set(watched) & set(instance_types):
        _fail("aws.watch_instance_types", "must not name a type of aws.instance_types")
    watch_saving = _integer(aws_table, "watch_saving_percent", "aws", minimum=1, maximum=99, required=False)
    if watch_saving is not None and not watched:
        _fail("aws.watch_saving_percent", "needs aws.watch_instance_types")
    profile = aws_table.get("profile")
    if profile is not None and (not isinstance(profile, str) or not profile):
        _fail("aws.profile", "must be a non-empty string when set")
    aws = AwsConfig(
        region=region,
        zones=zones,
        instance_types=instance_types,
        launch_template_name=_string(
            aws_table, "launch_template_name", "aws", pattern=_TEMPLATE_NAME, pattern_name="a launch template name"
        ),
        launch_template_version=launch_template_version,
        max_spot_price=_money(aws_table, "max_spot_price", "aws"),
        max_lifetime_seconds=_integer(aws_table, "max_lifetime_seconds", "aws", minimum=60, maximum=86_400),
        price_max_age_seconds=_integer(
            aws_table, "price_max_age_seconds", "aws", minimum=60, maximum=86_400, required=False
        )
        or 900,
        profile=profile,
        router_instance_id=_string(
            aws_table,
            "router_instance_id",
            "aws",
            required=False,
            pattern=_INSTANCE,
            pattern_name="an EC2 instance id",
        ),
        prefer_cheaper_by_percent=prefer_cheaper,
        watch_instance_types=watched,
        watch_saving_percent=DEFAULT_WATCH_SAVING_PERCENT if watch_saving is None else watch_saving,
    )

    budget_table = _table(
        raw.get("budget", {}),
        "budget",
        ("window_seconds", "allowance", "non_compute_allowance", "incidental_per_hour"),
    )
    budget = BudgetConfig(
        window_seconds=_integer(budget_table, "window_seconds", "budget", minimum=60, maximum=31_536_000),
        allowance=_money(budget_table, "allowance", "budget"),
        non_compute_allowance=_money(budget_table, "non_compute_allowance", "budget", required=False) or 0,
        incidental_per_hour=_money(budget_table, "incidental_per_hour", "budget", required=False) or 0,
    )

    state_table = _table(raw.get("state", {}), "state", ("database",))
    database = Path(_string(state_table, "database", "state"))
    if not database.is_absolute():
        database = (config_path.parent / database).resolve()
    if controller.min_queue_wait_seconds and database.name == QUEUE_SEEN_FILE:
        _fail(
            "state.database",
            f"must not be named {QUEUE_SEEN_FILE} while controller.min_queue_wait_seconds is above 0: "
            "the queue wait writes its record there",
        )
    state = StateConfig(database=database)

    return Config(
        deployment=deployment,
        path=config_path,
        forgejo=forgejo,
        worker=worker,
        controller=controller,
        aws=aws,
        budget=budget,
        state=state,
        registration_cleanup=_registration_cleanup(raw, forgejo, database, config_path),
        notify=_notify(raw),
    )
