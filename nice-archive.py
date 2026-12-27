#!/usr/bin/env python3
"""Manage NICE Archive cases, tests, virtual machines, and reports."""

import sys
import subprocess
import json
import re
import argparse
import shlex
import os
import fcntl
import select
import shutil
import signal
import keyword
import shutil
from contextlib import contextmanager
from pathlib import Path
from string import Template
import time
import pexpect
from InquirerPy import inquirer
import questionary

# ANSI color codes
RED = '\033[0;31m'
GREEN = '\033[0;32m'
YELLOW = '\033[1;33m'
BLUE = '\033[0;34m'
NC = '\033[0m'  # No Color

# Directories
USER_DIR = Path.cwd()
REPORT_DIR = USER_DIR / "cves"

if sys.platform.startswith("linux"):
    systemStr = "x86_64-linux"
elif sys.platform == "darwin":
    systemStr = "aarch64-darwin"
else:
    print(f"{RED}❌{NC} Unsupported platform: {sys.platform}", file=sys.stderr)
    sys.exit(1)

def info(msg: str):
    """Print info message"""
    print(f"{BLUE}ℹ️{NC} {msg}")


def success(msg: str):
    """Print success message"""
    print(f"{GREEN}✅{NC} {msg}")


def error(msg: str):
    """Print error message and exit"""
    print(f"{RED}❌{NC} {msg}", file=sys.stderr)
    sys.exit(1)


def warning(msg: str):
    """Print warning message"""
    print(f"{YELLOW}⚠️{NC} {msg}")

ALL_CASES = "__all_cases__"
DEFAULT_TEST_LOG_TAIL_LINES = 100
DEFAULT_SCENARIO_RESPONSE_CHARS = 8000
DEFAULT_SCENARIO_COMMAND_TIMEOUT_SECONDS = 300
MAX_SCENARIO_DURATION_SECONDS = 10 * 60
SCENARIO_SHUTDOWN_SECONDS = 30
MANUAL_PHASE_SECONDS = 40 * 60
AUTOMATED_TEST_PHASE_SECONDS = 40 * 60
PHASE_BUDGET_ENV = "NICE_ARCHIVE_PHASE_BUDGET_FILE"
LOG_LIVE = "live"
LOG_FILE = "file"
LOG_NONE = "none"
LOG_MODES = {LOG_LIVE, LOG_FILE, LOG_NONE}
SCENARIO_LOCK_ENV = "NICE_ARCHIVE_SCENARIO_LOCK"
# Seconds for all scenario VMs to boot; GitLab needs 200 to 300
SCENARIO_BOOT_TIMEOUT = 600
DEFAULT_SCENARIO_LOCK_PATH = USER_DIR / ".nice-archive-scenario.lock"
DISABLED_SCENARIO_LOCK_VALUES = {"", "0", "false", "off", "none", "disabled"}
TEST_DRIVER_READY_TEXT = "additionally exposed symbols:"
INTERACTIVE_TEST_PASSED = "__NICE_INTERACTIVE_TEST_PASSED__"
INTERACTIVE_TEST_FAILED = "__NICE_INTERACTIVE_TEST_FAILED__"
RECIPE_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates" / "recipe"
RECIPE_GENERATORS = ("testsGenerator", "oldKernelTestsGenerator")
RECIPE_VARIANTS = ("package", "system", "invariant")
RECIPE_TOPOLOGIES = {
    "One VM (local flaw)": ("target",),
    "Attacker and target": ("attacker", "target"),
    "Client and server": ("client", "server"),
    "Proxy services (client, proxy, server)": ("client", "proxy", "server"),
    "Custom": (),
}
RESERVED_MACHINE_NAMES = {
    "ab", "driver", "machines", "retry", "run_tests", "start_all", "subtest", "test_script",
    "inherit", "let", "rec", "then",  # Nix keywords not already rejected by Python.
}


def validate_recipe_name(value: str) -> bool | str:
    """Keep a new recipe in a single, conventionally named case directory."""
    if re.fullmatch(r"cve-[0-9]{4}-[0-9]{4,}-[a-z0-9]+(?:-[a-z0-9]+)*", value):
        return True
    return "Use cve-yyyy-nnnn-short-lowercase-description (no paths)."


def validate_machine_name(value: str) -> bool | str:
    """Names are also used as Python variables by the interactive driver."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        return "Use 1–63 lowercase letters, digits, or underscores, starting with a letter."
    if keyword.iskeyword(value) or value in RESERVED_MACHINE_NAMES:
        return "This name is reserved by Python, Nix, or the test driver."
    return True


def render_recipe_files(
    case_name: str,
    generator: str,
    machines: dict[str, str],
    topology: str,
    old_kernel_machines: list[str] | None = None,
    old_kernel_vulnerable: bool = True,
) -> dict[str, str]:
    """Render an unfinished recipe without fetching pins or running software."""
    validation = validate_recipe_name(case_name)
    if validation is not True:
        raise ValueError(validation)
    if generator not in RECIPE_GENERATORS:
        raise ValueError(f"Unknown test generator: {generator}")
    if not machines:
        raise ValueError("At least one machine is required.")
    for name, variant in machines.items():
        validation = validate_machine_name(name)
        if validation is not True:
            raise ValueError(f"Invalid machine name {name!r}: {validation}")
        if variant not in RECIPE_VARIANTS:
            raise ValueError(f"Unknown variant for {name}: {variant}")

    old_kernel_machines = old_kernel_machines or []
    if generator == "oldKernelTestsGenerator":
        if not old_kernel_machines or not set(old_kernel_machines) <= machines.keys():
            raise ValueError("Choose at least one defined machine for the old kernel.")
    elif old_kernel_machines:
        raise ValueError("Old-kernel machines require oldKernelTestsGenerator.")

    extra_inputs = []
    output_args = []
    if "system" in machines.values():
        extra_inputs.extend([
            '    nixpkgs-vulnerable.url = "github:NixOS/nixpkgs/<vulnerable-nixpkgs-revision>";',
            '    nixpkgs-fixed.url = "github:NixOS/nixpkgs/<fixed-nixpkgs-revision>";',
        ])
        output_args.extend(["nixpkgs-vulnerable", "nixpkgs-fixed"])
    old_kernel_settings = []
    if generator == "oldKernelTestsGenerator":
        extra_inputs.extend([
            '    nixpkgs-old.url = "github:NixOS/nixpkgs/<old-kernel-nixpkgs-revision>";',
        ])
        output_args.append("nixpkgs-old")
        old_kernel_settings = [
            "      oldKernelNixpkgs = nixpkgs-old;",
            f"      isVulnerable = {str(old_kernel_vulnerable).lower()};",
        ]

    vm_definitions = []
    for name, variant in machines.items():
        vm_definitions.extend([
            f"        {name} = {{",
            f"          configPath = ./vm-{name}.nix;",
            f'          variant = "{variant}";',
        ])
        if variant == "system":
            vm_definitions.extend([
                "          nixpkgs = {",
                "            vulnerable = nixpkgs-vulnerable;",
                "            fixed = nixpkgs-fixed;",
                "          };",
            ])
        if name in old_kernel_machines:
            vm_definitions.extend([
                "          isOldKernel = true;",
                "          oldKernelGraphics = false;",
                "          oldKernelRestrictNetwork = null;",
            ])
        vm_definitions.append("        };")

    target_machine = next((name for name, variant in machines.items() if variant != "invariant"), next(iter(machines)))
    trigger_machine = next((name for name, variant in machines.items() if variant == "invariant"), target_machine)
    values = {
        "case_name": case_name,
        "cve_id": "-".join(case_name.split("-")[:3]).upper(),
        "generator": generator,
        "topology": topology,
        "extra_inputs": "\n".join(extra_inputs),
        "extra_output_args": "".join(f", {name}" for name in output_args),
        "old_kernel_settings": "\n".join(old_kernel_settings),
        "vm_definitions": "\n".join(vm_definitions),
        "readiness_checks": "\n".join(
            f'{name}.wait_for_unit("multi-user.target", timeout=120)' for name in machines
        ),
        "target_machine": target_machine,
        "trigger_machine": trigger_machine,
        "machine_table": "\n".join(
            f"| `{name}` | `{variant}` | {'yes' if name in old_kernel_machines else 'no'} | TODO: role |"
            for name, variant in machines.items()
        ),
        "old_kernel_note": (
            f"Old kernel: {'vulnerable' if old_kernel_vulnerable else 'fixed'} scenario "
            f"({', '.join(old_kernel_machines)})."
            if old_kernel_machines else ""
        ),
    }

    def render(filename: str, **extra_values: str) -> str:
        template = (RECIPE_TEMPLATE_DIR / f"{filename}.tmpl").read_text(encoding="utf-8")
        return Template(template).substitute(values, **extra_values)

    files = {name: render(name) for name in ("flake.nix", "test.py", "README.md")}
    for name, variant in machines.items():
        files[f"vm-{name}.nix"] = render(f"vm-{variant}.nix", machine_name=name)
    return files


class RecipeInitCancelled(Exception):
    """Leave the wizard before any recipe files are created."""


def recipe_answer(prompt):
    answer = prompt.ask()
    if answer is None:
        raise RecipeInitCancelled
    return answer


def initialize_recipe(case_name: str | None = None) -> bool:
    """Ask for a recipe's topology and generate editable templates."""
    try:
        if case_name is None:
            case_name = recipe_answer(questionary.text(
                "Recipe directory name (cve-yyyy-nnnn-short-description):",
                validate=validate_recipe_name,
            ))
        validation = validate_recipe_name(case_name)
        if validation is not True:
            raise ValueError(validation)
        case_dir = REPORT_DIR / case_name
        if case_dir.exists() or case_dir.is_symlink():
            raise ValueError(f"Recipe path already exists: {case_dir}")

        topology = recipe_answer(questionary.select(
            "Choose the topology (use the fewest machines that preserve the security boundary):",
            choices=list(RECIPE_TOPOLOGIES),
        ))
        default_names = RECIPE_TOPOLOGIES[topology]
        if not default_names:
            count = recipe_answer(questionary.text(
                "How many machines are needed?",
                default="2",
                validate=lambda value: True if re.fullmatch(r"[1-9][0-9]*", value)
                else "Enter a positive whole number.",
            ))
            default_names = tuple(f"machine{index + 1}" for index in range(int(count)))

        generator = recipe_answer(questionary.select(
            "Which test generator should the recipe use?",
            choices=[
                questionary.Choice("testsGenerator — package or system variants (recommended)", value="testsGenerator"),
                questionary.Choice("oldKernelTestsGenerator — selected guests need a historical kernel", value="oldKernelTestsGenerator"),
            ],
        ))
        machines = {}
        for index, default_name in enumerate(default_names):
            def validate_unique_name(value: str) -> bool | str:
                validation = validate_machine_name(value)
                if validation is not True:
                    return validation
                return "Each machine needs a unique name." if value in machines else True

            name = recipe_answer(questionary.text(
                f"Name of machine {index + 1}/{len(default_names)}:",
                default=default_name,
                validate=validate_unique_name,
            ))
            default_variant = "package" if default_name in {"target", "server", "machine1"} else "invariant"
            machines[name] = recipe_answer(questionary.select(
                f"Variant for {name}:",
                choices=[
                    questionary.Choice("package — switch only the affected package", value="package"),
                    questionary.Choice("system — switch the whole NixOS pin", value="system"),
                    questionary.Choice("invariant — identical helper in both variants", value="invariant"),
                ],
                default=default_variant,
            ))

        old_kernel_machines = []
        old_kernel_vulnerable = True
        if generator == "oldKernelTestsGenerator":
            old_kernel_machines = recipe_answer(questionary.checkbox(
                "Which machines need the old kernel? (Space to select, Enter to continue)",
                choices=[
                    questionary.Choice(name, checked=variant != "invariant")
                    for name, variant in machines.items()
                ],
                validate=lambda selected: bool(selected) or "Select at least one machine.",
            ))
            old_kernel_vulnerable = recipe_answer(questionary.select(
                "Which scenario should use the old-kernel machines?",
                choices=[
                    questionary.Choice("Vulnerable", value=True),
                    questionary.Choice("Fixed", value=False),
                ],
            ))

        files = render_recipe_files(
            case_name, generator, machines, topology, old_kernel_machines, old_kernel_vulnerable,
        )
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        case_dir.mkdir()
        try:
            for filename, content in files.items():
                (case_dir / filename).write_text(content, encoding="utf-8")
        except (OSError, KeyboardInterrupt):
            shutil.rmtree(case_dir)
            raise
    except (RecipeInitCancelled, KeyboardInterrupt, EOFError):
        info("Recipe initialization cancelled.")
        return True
    except (OSError, ValueError) as exc:
        error(f"Could not initialize recipe: {exc}")

    success(f"Created recipe template: {case_dir}")
    for filename in files:
        print(f"  {filename}")
    info("Fill in the pins and TODOs; test.py fails until completed.")
    return True


class ScenarioDeadlineExceeded(BaseException):
    """Interrupt scenario work even when a helper catches ordinary errors."""


def start_phase_budget(phase: str) -> float | None:
    """Start or inspect one per-attempt clock shared by CLI invocations."""
    location = os.environ.get(PHASE_BUDGET_ENV)
    if not location:
        return None
    path = Path(location)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = "manual_started" if phase == "manual" else "test_started"
    limit = MANUAL_PHASE_SECONDS if phase == "manual" else AUTOMATED_TEST_PHASE_SECONDS
    with path.with_suffix(".lock").open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                record = {}
            if phase == "manual" and "test_started" in record:
                return 0.0
            if key not in record:
                record[key] = time.monotonic()
                temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                temporary.replace(path)
            return max(0.0, limit - (time.monotonic() - float(record[key])))
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

def resolve_scenario_lock_path() -> Path | None:
    lock_value = os.environ.get(SCENARIO_LOCK_ENV)
    if lock_value is not None:
        if lock_value.strip().casefold() in DISABLED_SCENARIO_LOCK_VALUES:
            return None
        lock_path = Path(lock_value).expanduser()
    else:
        lock_path = DEFAULT_SCENARIO_LOCK_PATH

    if not lock_path.is_absolute():
        lock_path = USER_DIR / lock_path
    return lock_path

@contextmanager
def scenario_lock():
    """Serialize interactive scenarios with a repo-local lock by default."""
    lock_path = resolve_scenario_lock_path()
    if lock_path is None:
        yield
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        info(f"Waiting for scenario lock: {lock_path}")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        info(f"Acquired scenario lock: {lock_path}")
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            info(f"Released scenario lock: {lock_path}")

def wait_for_enter():
    """Pause when returning to the interactive menu."""
    try:
        input("\nPress Enter to return to menu...")
    except EOFError:
        pass

def has_nix_entry(case_dir: Path) -> bool:
    """Return whether a case has a flake.nix or default.nix entry point."""
    return (case_dir / "flake.nix").exists() or (case_dir / "default.nix").exists()

def list_case_dirs(require_nix_entry: bool = False) -> list[Path]:
    """List report case directories."""
    if not REPORT_DIR.exists():
        return []

    cases = [d for d in REPORT_DIR.iterdir() if d.is_dir()]

    if require_nix_entry:
        cases = [d for d in cases if has_nix_entry(d)]

    return sorted(cases)

def resolve_case(case: str, require_nix_entry: bool = False) -> Path:
    """Resolve a case name or path to a case directory."""
    candidate = Path(case).expanduser()

    if not candidate.is_absolute():
        report_candidate = REPORT_DIR / case
        if report_candidate.exists():
            candidate = report_candidate

    if candidate.exists():
        if not candidate.is_dir():
            error(f"Case path is not a directory: {candidate}")
        if require_nix_entry and not has_nix_entry(candidate):
            error(f"No flake.nix or default.nix found in case directory: {candidate}")
        return candidate

    cases = list_case_dirs(require_nix_entry=require_nix_entry)
    exact_matches = [d for d in cases if d.name == case]
    casefold_matches = [d for d in cases if d.name.casefold() == case.casefold()]
    partial_matches = [d for d in cases if case.casefold() in d.name.casefold()]

    matches = exact_matches or casefold_matches or partial_matches

    if not matches:
        error(f"Could not find case: {case}")

    if len(matches) > 1:
        names = ", ".join(d.name for d in matches)
        error(f"Case name is ambiguous: {case}. Matches: {names}")

    return matches[0]

def resolve_named_choice(name: str, choices: list[str], label: str) -> str:
    """Resolve an exact, case-insensitive, or unique partial name."""
    if name in choices:
        return name

    casefold_matches = [choice for choice in choices if choice.casefold() == name.casefold()]
    partial_matches = [choice for choice in choices if name.casefold() in choice.casefold()]
    matches = casefold_matches or partial_matches

    if not matches:
        error(f"Could not find {label}: {name}")

    if len(matches) > 1:
        error(f"{label.capitalize()} name is ambiguous: {name}. Matches: {', '.join(matches)}")

    return matches[0]

def prompt_case(message: str, include_all: bool = False, require_nix_entry: bool = False) -> Path | str | None:
    """Prompt for a case, optionally including an all-cases choice."""
    cases = [d.name for d in list_case_dirs(require_nix_entry=require_nix_entry)]

    if not cases:
        error("No valid report cases found")

    choices = cases[:]
    if include_all:
        choices.append("All cases")
    choices.append("Cancel")

    selected = inquirer.fuzzy(
        message=message,
        choices=choices,
        multiselect=True,
        match_exact=False,
    ).execute()

    selected_case = selected[0] if selected else "Cancel"

    if selected_case == "Cancel":
        return None

    if selected_case == "All cases":
        return ALL_CASES

    return resolve_case(selected_case, require_nix_entry=require_nix_entry)

def prompt_vulnerability() -> bool | None:
    """Prompt for vulnerable or non-vulnerable scenario."""
    choice = questionary.select(
        message="Vulnerable or non-vulnerable scenario?",
        choices=[
            "Vulnerable",
            "Non-Vulnerable",
            "Cancel"
        ],
        qmark="?",
        pointer="→",
        default="Vulnerable"
    ).ask()

    if choice == "Cancel":
        return None

    return choice == "Vulnerable"

def prompt_interactive_test() -> bool | None:
    """Prompt for a headless or interactive run of a graphical case's test."""
    choice = questionary.select(
        message="This case has a graphical VM. Run the test headless or with VM displays?",
        choices=[
            "Headless",
            "Show VM displays",
            "Cancel",
        ],
        qmark="?",
        pointer="→",
        default="Headless",
    ).ask()

    if choice is None or choice == "Cancel":
        return None

    return choice != "Headless"

def get_start_point(case_dir: Path) -> str:
    """Return the Nix entry point type for a case."""
    if (case_dir / "flake.nix").exists():
        return "flake"
    if (case_dir / "default.nix").exists():
        return "default"
    error("No flake.nix or default.nix found in case directory")

def print_command_tail(result: subprocess.CompletedProcess):
    """Print the useful tail of a captured failed command."""
    output = result.stderr or result.stdout or ""
    if output:
        print_log_tail(output)

def test_log_path(
    case_dir: Path,
    isVulnerable: bool,
    system: str,
    filename: str | None = None,
    kind: str = "test",
) -> Path:
    """Return the path where a test log should be saved."""
    if filename:
        path = Path(filename).expanduser()
        return path if path.is_absolute() else case_dir / path

    vulnerable_str = "true" if isVulnerable else "false"
    safe_system = system.replace("/", "-")
    return case_dir / f"{kind}-vulnerable-{vulnerable_str}-{safe_system}.log"

def format_command(command: list[str | Path]) -> str:
    """Return a shell-readable command string for logs."""
    return shlex.join(str(part) for part in command)

def append_command_log(log_parts: list[str], command: list[str | Path], result: subprocess.CompletedProcess):
    """Append a command and its combined output to the full test log."""
    log_parts.append(f"$ {format_command(command)}\n")
    log_parts.append(result.stdout or "")
    if log_parts[-1] and not log_parts[-1].endswith("\n"):
        log_parts.append("\n")
    log_parts.append(f"[exit code: {result.returncode}]\n")

def run_logged_command(
    command: list[str | Path],
    cwd: Path,
    log_parts: list[str],
    log_mode: str,
) -> subprocess.CompletedProcess:
    """Run a command using the selected logging mode."""
    info(f"Running command: {format_command(command)}")

    if log_mode == LOG_LIVE:
        return subprocess.run(
            command,
            cwd=cwd,
        )

    if log_mode == LOG_NONE:
        return subprocess.run(
            command,
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

    result = subprocess.run(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    append_command_log(log_parts, command, result)
    return result

def save_test_log(log_path: Path, log_text: str):
    """Persist the full captured test log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(log_text, encoding="utf-8")

def tail_lines(output: str, line_count: int = DEFAULT_TEST_LOG_TAIL_LINES) -> str:
    """Return the last line_count lines from output."""
    lines = output.splitlines()
    if len(lines) <= line_count:
        return output

    tail = "\n".join(lines[-line_count:])
    if output.endswith("\n"):
        tail += "\n"
    return tail

def print_log_tail(log_text: str):
    """Print the configured tail of a captured log."""
    output = tail_lines(log_text)
    if output:
        print(output, end="" if output.endswith("\n") else "\n")

def clean_output(case_dir: Path, *, keep_logs: bool = False):
    """Remove generated artifacts below a case, without following symlinks."""
    if case_dir.is_symlink() or not case_dir.is_dir():
        warning(f"Case directory is missing or is a symlink: {case_dir}")
        return None

    def raise_walk_error(exc: OSError):
        raise exc

    removed = 0
    try:
        for directory, subdirs, files in os.walk(
            case_dir, followlinks=False, onerror=raise_walk_error
        ):
            for name in subdirs + files:
                path = Path(directory) / name
                if path.is_symlink():
                    should_remove = name.endswith("result")
                else:
                    should_remove = path.is_file() and (
                        name.endswith(".qcow2")
                        or name == ".nixos-test-history"
                        or (
                            name.endswith(".log")
                            and not keep_logs
                            and not name.startswith("scenario-")
                        )
                    )
                if should_remove:
                    path.unlink()
                    removed += 1
    except OSError as exc:
        warning(f"Error during cleanup of {case_dir}: {exc}")
        return None
    return removed

def cleanup_cases(cases: list[Path]) -> bool:
    """Run explicit cleanup and show what was removed."""
    ok = True
    for case_dir in cases:
        removed = clean_output(case_dir)
        if removed is None:
            ok = False
        else:
            success(f"Cleaned {case_dir.name}: removed {removed} generated artifact(s)")
    return ok

def count_lines(path: Path) -> int:
    """Count physical lines in a UTF-8 file."""
    with path.open(encoding="utf-8", errors="replace") as source:
        return sum(1 for _ in source)

def is_vm_file(path: Path) -> bool:
    """Recognize root-level Nix VM definitions."""
    return path.suffix == ".nix" and (
        path.name == "vm.nix"
        or path.name.startswith("vm-")
        or path.name.endswith("-vm.nix")
    )

def find_cve_directories(root_dir: Path) -> list[Path]:
    """Find CVE directories under a case, CVE collection, or repository."""
    if root_dir.name.startswith("cve-"):
        return [root_dir]
    direct_children = sorted(
        (path for path in root_dir.glob("cve-*") if path.is_dir()),
        key=lambda path: path.name,
    )
    if direct_children:
        return direct_children
    cves_dir = root_dir / "cves"
    if cves_dir.is_dir():
        return sorted(
            (path for path in cves_dir.glob("cve-*") if path.is_dir()),
            key=lambda path: path.name,
        )
    return []

def count_worktree(directory: Path) -> tuple[int, int, int]:
    """Return VM count, VM lines, and test lines for one CVE directory."""
    files = [path for path in directory.iterdir() if path.is_file()]
    vm_files = [path for path in files if is_vm_file(path)]
    test_files = [path for path in files if path.name in {"test.nix", "test.py"}]
    return (
        len(vm_files),
        sum(count_lines(path) for path in vm_files),
        sum(count_lines(path) for path in test_files),
    )

def print_loc_report(root_dir: Path) -> bool:
    """Print root-level VM and test line counts for CVE directories."""
    root_dir = root_dir.expanduser().resolve()
    if not root_dir.is_dir():
        warning(f"Report directory not found: {root_dir}")
        return False

    directories = find_cve_directories(root_dir)
    print(f"{'CVE':45} | {'VMs':>6} | {'LoC VM':>9} | {'LoC Test':>11}")
    print("-" * 81)
    try:
        for directory in directories:
            vm_count, vm_loc, test_loc = count_worktree(directory)
            print(f"{directory.name:45} | {vm_count:6} | {vm_loc:9} | {test_loc:11}")
    except OSError as exc:
        warning(f"Could not count lines: {exc}")
        return False
    print(f"Total CVEs: {len(directories)}")
    return True

def git_add_case(case_dir: Path):
    """Add a case directory to git."""
    try:
        subprocess.run(["git", "add", str(case_dir)], cwd=USER_DIR, capture_output=True)
    except Exception as e:
        warning(f"Error adding case to git: {e}")

def run_single_test(
    case_dir: Path,
    isVulnerable: bool = True,
    pause: bool = False,
    refresh: bool = False,
    log_mode: str = LOG_FILE,
    log_file: str | None = None,
    system: str = systemStr,
    interactive: bool = False,
) -> bool:
    """Run test for a single case"""
    if log_mode not in LOG_MODES:
        raise ValueError(f"Unsupported test log mode: {log_mode}")
    if log_mode != LOG_FILE and log_file is not None:
        raise ValueError("A custom log filename requires file logging mode")

    test_remaining = start_phase_budget("test")
    if test_remaining is not None and test_remaining <= 0:
        error("The 40-minute automated-test phase is exhausted")

    case_name = case_dir.name
    info(f"Testing: {case_name}")
    print()

    info("Cleaning previous test outputs...")
    if clean_output(case_dir) is None:
        return False

    start_point = get_start_point(case_dir)

    if interactive:
        passed = run_interactive_test(
            case_dir,
            isVulnerable=isVulnerable,
            start_point=start_point,
            refresh=refresh,
            log_path=(
                test_log_path(case_dir, isVulnerable, system, filename=log_file, kind="test-interactive")
                if log_mode == LOG_FILE
                else None
            ),
            system=system,
            timeout=test_remaining,
        )
        if pause:
            wait_for_enter()
        return passed

    vulnerable_str = "true" if isVulnerable else "false"
    log_path = test_log_path(case_dir, isVulnerable, system, filename=log_file)
    log_parts: list[str] = []

    try:
        refresh_args = ["--refresh"] if refresh else []

        if start_point == "flake":
            git_add_case(case_dir)
            command = ["nix", "run", *refresh_args, f".#test-vulnerable-{vulnerable_str}-{system}"]
            result = run_logged_command(
                command,
                cwd=case_dir,
                log_parts=log_parts,
                log_mode=log_mode,
            )

            # To handle legacy test output that have not been updated to use the new nice-archive library. Will be removed in the future.
            if result.returncode != 0:
                retry_message = f"Primary test command failed, retrying with legacy output for {case_name}"
                warning(retry_message)
                if log_mode == LOG_FILE:
                    log_parts.append(f"\n# {retry_message}\n")
                command = ["nix", "run", *refresh_args, f".#testVulnerable{vulnerable_str.capitalize()}"]
                result = run_logged_command(
                    command,
                    cwd=case_dir,
                    log_parts=log_parts,
                    log_mode=log_mode,
                )
        else:
            command = ["nix-build", "default.nix", "-A", f"testVulnerable{vulnerable_str.capitalize()}"]
            result = run_logged_command(
                command,
                cwd=case_dir,
                log_parts=log_parts,
                log_mode=log_mode,
            )

            if result.returncode == 0:
                command = ["./result/bin/nixos-test-driver"]
                result = run_logged_command(
                    command,
                    cwd=case_dir,
                    log_parts=log_parts,
                    log_mode=log_mode,
                )

        log_text = "".join(log_parts)
        if log_mode == LOG_FILE:
            save_test_log(log_path, log_text)
            info(f"Test log saved to: {log_path}")

        if result.returncode == 0:
            success(f"Test passed: {case_name}")
            passed = True
        else:
            warning(f"Test failed: {case_name}")
            passed = False

        if log_mode == LOG_FILE and log_text:
            info(f"Printing last {DEFAULT_TEST_LOG_TAIL_LINES} lines of test output:")
            print_log_tail(log_text)
    except Exception as e:
        if log_mode == LOG_FILE and log_parts:
            try:
                save_test_log(log_path, "".join(log_parts))
                warning(f"Partial test log saved to: {log_path}")
            except Exception as log_error:
                warning(f"Could not save partial test log: {log_error}")
        error(f"Error running test: {e}")
    
    if pause:
        wait_for_enter()

    return passed

def interactive_test_attr(isVulnerable: bool, system: str = systemStr) -> str:
    """Return the Nix output name of a case's interactive test driver."""
    vulnerable_str = "true" if isVulnerable else "false"
    return f"test-interactive-vulnerable-{vulnerable_str}-{system}"

def has_interactive_test(case_dir: Path, isVulnerable: bool, system: str = systemStr) -> bool:
    """Return whether a case provides an interactive test driver.

    The NICE Archive library generates it only for cases with a graphical VM.
    """
    attr = interactive_test_attr(isVulnerable, system)

    if get_start_point(case_dir) == "flake":
        git_add_case(case_dir)
        # --apply ignores the value, so this only resolves the attribute path.
        command = ["nix", "eval", f".#{attr}", "--apply", "_: true"]
    else:
        command = [
            "nix-instantiate", "--eval", "--expr",
            f"builtins.hasAttr {json.dumps(attr)} (import ./default.nix)",
        ]

    result = subprocess.run(command, cwd=case_dir, capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == "true"

class TeeWriter:
    """Write pexpect output to several text streams."""

    def __init__(self, *streams):
        self.streams = [stream for stream in streams if stream is not None]

    def write(self, data: str):
        for stream in self.streams:
            stream.write(data)

    def flush(self):
        for stream in self.streams:
            stream.flush()

def interactive_test_command() -> str:
    """Return one REPL line that runs test_script() and prints a result marker.

    The markers are built by concatenation so that the REPL's echo of this
    line never contains them.
    """
    passed_head, passed_tail = INTERACTIVE_TEST_PASSED[:-8], INTERACTIVE_TEST_PASSED[-8:]
    failed_head, failed_tail = INTERACTIVE_TEST_FAILED[:-8], INTERACTIVE_TEST_FAILED[-8:]
    source = (
        "try:\n"
        "    test_script()\n"
        "except Exception:\n"
        "    import traceback\n"
        "    traceback.print_exc()\n"
        f"    print({failed_head!r} + {failed_tail!r}, flush=True)\n"
        "else:\n"
        f"    print({passed_head!r} + {passed_tail!r}, flush=True)\n"
    )
    return f"exec({source!r})"

def run_interactive_test(
    case_dir: Path,
    isVulnerable: bool,
    start_point: str,
    refresh: bool = False,
    log_path: Path | None = None,
    system: str = systemStr,
    timeout: float | None = None,
) -> bool:
    """Run the case's test script on the interactive driver, then exit its REPL."""
    case_name = case_dir.name
    attr = interactive_test_attr(isVulnerable, system)
    refresh_args = ["--refresh"] if refresh else []

    if start_point == "flake":
        git_add_case(case_dir)
        command = ["nix", "run", *refresh_args, f".#{attr}"]
    else:
        build_command = ["nix-build", "default.nix", "-A", attr]
        info(f"Running command: {format_command(build_command)}")
        if subprocess.run(build_command, cwd=case_dir).returncode != 0:
            warning(f"Could not build the interactive test driver for {case_name}")
            return False
        command = ["./result/bin/nixos-test-driver"]

    transcript = None
    child = None
    passed = False
    try:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            transcript = log_path.open("w", encoding="utf-8", errors="replace", buffering=1)
            info(f"Interactive test transcript: {log_path}")

        info(f"Running command: {format_command(command)}")
        columns, lines = shutil.get_terminal_size()
        child = pexpect.spawn(
            command[0],
            command[1:],
            cwd=str(case_dir),
            encoding="utf-8",
            codec_errors="replace",
            echo=False,
            dimensions=(lines, columns),
        )
        child.logfile_read = TeeWriter(sys.stdout, transcript)

        # Building and booting can take a long time; Ctrl+C aborts.
        if child.expect_exact(
            [TEST_DRIVER_READY_TEXT, pexpect.EOF],
            timeout=None,
            searchwindowsize=4096,
        ) != 0:
            warning(f"The interactive test driver for {case_name} exited before its REPL started")
            return False

        info("Test driver REPL ready; running test_script()...")
        child.sendline(interactive_test_command())
        try:
            outcome = child.expect_exact(
                [INTERACTIVE_TEST_PASSED, INTERACTIVE_TEST_FAILED, pexpect.EOF],
                timeout=timeout,
                searchwindowsize=4096,
            )
        except pexpect.TIMEOUT:
            warning("The automated-test phase ran out while test_script() was running")
            child.sendintr()
            stop_scenario_child(child)
            return False

        # Leave the REPL whatever the result; the driver stops the VMs on exit.
        if outcome != 2:
            print()
            info("test_script() finished; exiting the test driver and stopping the VMs...")
            stop_scenario_child(child)

        print()
        if outcome == 0:
            success(f"Interactive test passed: {case_name}")
            passed = True
        elif outcome == 1:
            warning(f"Interactive test failed: {case_name} (traceback above)")
        else:
            warning(f"The interactive test driver for {case_name} exited during test_script()")
        return passed
    except KeyboardInterrupt:
        warning("Interrupted; stopping the interactive test VMs...")
        if child is not None and child.isalive():
            child.sendintr()
            stop_scenario_child(child)
        return False
    except Exception as e:
        error(f"Error running interactive test: {e}")
    finally:
        if child is not None and child.isalive():
            child.close(force=True)
        if transcript is not None:
            transcript.close()
            info(f"Interactive test log saved to: {log_path}")

def run_all_tests(
    isVulnerable: bool = True,
    pause: bool = False,
    refresh: bool = True,
    log_mode: str = LOG_FILE,
    log_file: str | None = None,
    system: str = systemStr,
) -> bool:
    """Run tests for all cases"""
    info("Running all tests...")
    print()
    
    passed = 0
    failed = 0
    
    cases = list_case_dirs(require_nix_entry=True)
    
    for case_dir in cases:
        if run_single_test(
            case_dir,
            isVulnerable=isVulnerable,
            pause=False,
            refresh=refresh,
            log_mode=log_mode,
            log_file=log_file,
            system=system,
        ):
            passed += 1
        else:
            failed += 1
    
    print()
    print(f"{BLUE}═════════════════════════════════════════{NC}")
    print(f"{GREEN}Passed: {passed}{NC}")
    print(f"{RED}Failed: {failed}{NC}")
    print(f"{BLUE}═════════════════════════════════════════{NC}")

    if pause:
        wait_for_enter()

    return failed == 0

def run_tests():
    """Run tests menu"""
    info("Run report case tests...")
    print()
    
    selected = prompt_case(
        message="Select CVE case to test:",
        include_all=True,
        require_nix_entry=True,
    )

    if selected is None:
        show_main_menu()
        return

    is_vulnerable = prompt_vulnerability()
    
    if is_vulnerable is None:
        show_main_menu()
        return

    interactive = False
    if selected != ALL_CASES:
        info("Checking whether the case has a graphical VM...")
        if has_interactive_test(selected, is_vulnerable):
            interactive = prompt_interactive_test()
            if interactive is None:
                show_main_menu()
                return

    if selected == ALL_CASES:
        run_all_tests(
            isVulnerable=is_vulnerable,
            pause=True,
            log_mode=LOG_NONE,
        )
    else:
        run_single_test(
            selected,
            isVulnerable=is_vulnerable,
            pause=True,
            log_mode=LOG_LIVE,
            interactive=interactive,
        )

    show_main_menu()

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

def strip_ansi(s: str) -> str:
    s = ANSI_RE.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s

def read_until_clean(child, needle: str, timeout: float = 120.0) -> str:
    deadline = time.time() + timeout
    raw_parts = []
    clean_buf = ""

    while time.time() < deadline:
        try:
            chunk = child.read_nonblocking(size=4096, timeout=1)
        except pexpect.TIMEOUT:
            continue

        raw_parts.append(chunk)
        clean_buf += strip_ansi(chunk)

        if needle in clean_buf:
            return clean_buf

    raise TimeoutError(f"Did not see cleaned text: {needle!r}")


def read_until_clean_bounded(
    child,
    needle: str,
    timeout: float,
    max_chars: int = DEFAULT_SCENARIO_RESPONSE_CHARS,
) -> tuple[str, bool]:
    """Read through a marker while retaining only a bounded clean-text tail."""
    deadline = time.time() + timeout
    clean_tail = ""
    truncated = False

    while time.time() < deadline:
        try:
            chunk = child.read_nonblocking(size=4096, timeout=1)
        except pexpect.TIMEOUT:
            continue
        except pexpect.EOF as exc:
            raise RuntimeError("Scenario test driver exited before completing the command") from exc

        clean_tail += strip_ansi(chunk)
        if len(clean_tail) > max_chars:
            clean_tail = clean_tail[-max_chars:]
            truncated = True
        if needle in clean_tail:
            return clean_tail.partition(needle)[0].rstrip(), truncated

    raise TimeoutError(f"Scenario command did not complete within {timeout:g} seconds")


def scenario_artifact_path(case_dir: Path, value: str | Path | None, default_name: str) -> Path:
    path = Path(value).expanduser() if value else Path(default_name)
    return path if path.is_absolute() else case_dir / path


def write_scenario_status(path: Path | None, payload: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def stop_scenario_child(child, timeout: float = 30.0) -> None:
    """Ask the interactive test driver to exit, then bound cleanup."""
    if not child.isalive():
        return
    child.sendline("exit()")
    try:
        child.expect(pexpect.EOF, timeout=timeout)
        return
    except pexpect.TIMEOUT:
        child.sendcontrol("d")
        child.sendline("y")
    try:
        child.expect(pexpect.EOF, timeout=5)
    except pexpect.TIMEOUT:
        child.close(force=True)


def proxy_scenario_commands(
    child,
    *,
    command_timeout: float,
    response_chars: int = DEFAULT_SCENARIO_RESPONSE_CHARS,
    full_output_logged: bool = False,
) -> None:
    """Proxy bounded one-line Python commands to a quiet test-driver REPL."""
    info("Quiet scenario command proxy ready. Enter one-line Python; use :quit to stop the scenario.")
    sequence = 0
    while child.isalive():
        print("scenario> ", end="", flush=True)
        line = None
        while line is None and child.isalive():
            readable, _, _ = select.select([sys.stdin, child], [], [], 1.0)
            if child in readable:
                try:
                    # Drain unsolicited VM/test-driver output into logfile_read
                    # without placing it on the quiet console.
                    child.read_nonblocking(size=4096, timeout=0)
                except pexpect.TIMEOUT:
                    pass
                except pexpect.EOF:
                    break
            if sys.stdin in readable:
                line = sys.stdin.readline()
        if line is None:
            raise RuntimeError("Scenario test driver exited while waiting for a command")
        if line == "":
            print()
            stop_scenario_child(child)
            return
        command = line.rstrip("\r\n")
        if not command:
            continue
        if command == ":quit":
            stop_scenario_child(child)
            return

        sequence += 1
        marker = f"__NICE_SCENARIO_COMMAND_DONE_{os.getpid()}_{sequence}_{time.time_ns()}__"
        child.sendline(command)
        child.sendline(f"print({marker!r})")
        try:
            output, truncated = read_until_clean_bounded(
                child,
                marker,
                timeout=command_timeout,
                max_chars=response_chars,
            )
        except Exception as exc:
            print(f'<scenario-command-output status="error">{exc}</scenario-command-output>', flush=True)
            raise

        truncation = "true" if truncated else "false"
        print(f'<scenario-command-output truncated="{truncation}">')
        if truncated:
            disposition = (
                "full output is in the scenario log"
                if full_output_logged
                else "earlier output was discarded"
            )
            print(f"[output truncated to the last {response_chars} characters; {disposition}]")
        if output:
            print(output)
        print("</scenario-command-output>", flush=True)

# Start interactive scenario section
def verify_ssh_access(name: str, command: str, attempts: int = 5) -> bool:
    """Confirm that the test driver's advertised SSH route reaches the guest."""
    ssh_args = shlex.split(command)
    probe_args = [
        ssh_args[0],
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=3",
        *ssh_args[1:],
        "true",
    ]
    last_error = ""
    for attempt in range(attempts):
        try:
            probe = subprocess.run(
                probe_args,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
        else:
            if probe.returncode == 0:
                success(f"Verified SSH access to {name}.")
                return True
            last_error = probe.stderr.strip() or f"ssh exited with status {probe.returncode}"
        if attempt + 1 < attempts:
            time.sleep(1)
    warning(f"SSH access to {name} failed: {last_error}")
    return False


def launch_ssh_popup(name: str, command: str, case_dir: Path, terminal: str = "terminator") -> bool:
    """Start an independent terminal and report early failures, with a GTK-free fallback."""
    ssh_args = shlex.split(command)
    candidates = [terminal] + (["xterm"] if terminal == "terminator" else [])
    for candidate in candidates:
        if candidate == "terminator":
            # Do not hand the request to an existing desktop Terminator process:
            # it can use a different Nix/GTK closure or disappear after a crash.
            argv = ["terminator", "--no-dbus", "-T", name, "-x", *ssh_args]
            popup_env = os.environ.copy()
            # A terminal from this flake may use a different GTK/GLib closure
            # than the desktop's Fcitx module. Use GTK's built-in input method
            # so that incompatible host modules are not loaded into Terminator.
            popup_env["GTK_IM_MODULE"] = "gtk-im-context-simple"
            popup_env.pop("GTK_PATH", None)
        else:
            # Nix's xterm closure may not include the legacy "fixed" bitmap
            # font. Xft/fontconfig provides this portable monospace face.
            argv = ["xterm", "-fa", "monospace", "-fs", "10", "-T", name, "-e", *ssh_args]
            popup_env = os.environ.copy()
        try:
            process = subprocess.Popen(
                argv,
                cwd=case_dir,
                env=popup_env,
                start_new_session=True,
            )
        except OSError as exc:
            warning(f"Could not start {candidate} for {name}: {exc}")
            continue
        try:
            status = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return True
        warning(f"{candidate} for {name} exited during startup (status {status}).")
    warning(f"No SSH window opened for {name}; use the printed SSH command manually.")
    return False


def start_scenario_case(
    case_dir: Path,
    isVulnerable: bool = True,
    system: str = systemStr,
    popup: bool = True,
    terminal: str = "terminator",
    log_mode: str = LOG_LIVE,
    log_file: str | None = None,
    status_file: str | None = None,
    command_timeout: float = DEFAULT_SCENARIO_COMMAND_TIMEOUT_SECONDS,
) -> bool:
    manual_remaining = start_phase_budget("manual")
    allowed_seconds = (
        min(MAX_SCENARIO_DURATION_SECONDS, manual_remaining)
        if manual_remaining is not None
        else MAX_SCENARIO_DURATION_SECONDS
    )
    if allowed_seconds <= SCENARIO_SHUTDOWN_SECONDS:
        error("The 40-minute manual-validation budget is exhausted; move to the automated test phase")

    def scenario_deadline(_signum, _frame):
        raise ScenarioDeadlineExceeded("Interactive scenario reached its call or manual-phase deadline; stopping its VMs")

    started = time.monotonic()
    previous_handler = signal.signal(signal.SIGALRM, scenario_deadline)
    previous_timer = signal.setitimer(
        signal.ITIMER_REAL, allowed_seconds - SCENARIO_SHUTDOWN_SECONDS
    )
    try:
        with scenario_lock():
            return start_scenario_case_unlocked(
                case_dir,
                isVulnerable=isVulnerable,
                system=system,
                popup=popup,
                terminal=terminal,
                log_mode=log_mode,
                log_file=log_file,
                status_file=status_file,
                command_timeout=command_timeout,
            )
    except ScenarioDeadlineExceeded as exc:
        error(str(exc))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        remaining_previous = previous_timer[0] - (time.monotonic() - started)
        if remaining_previous > 0:
            signal.setitimer(signal.ITIMER_REAL, remaining_previous, previous_timer[1])

def start_scenario_case_unlocked(
    case_dir: Path,
    isVulnerable: bool = True,
    system: str = systemStr,
    popup: bool = True,
    terminal: str = "terminator",
    log_mode: str = LOG_LIVE,
    log_file: str | None = None,
    status_file: str | None = None,
    command_timeout: float = DEFAULT_SCENARIO_COMMAND_TIMEOUT_SECONDS,
) -> bool:
    """Start scenario for a single case."""
    if log_mode not in LOG_MODES:
        raise ValueError(f"Unsupported scenario log mode: {log_mode}")
    if log_mode != LOG_FILE and log_file is not None:
        raise ValueError("A custom scenario log filename requires file logging mode")

    info("Starting scenario for a report case...")
    print()

    if clean_output(case_dir, keep_logs=True) is None:
        return False

    vulnerable_str = "true" if isVulnerable else "false"
    default_log_name = f"scenario-vulnerable-{vulnerable_str}-{system.replace('/', '-')}.log"
    transcript_path = (
        scenario_artifact_path(case_dir, log_file, default_log_name)
        if log_mode == LOG_FILE
        else None
    )
    resolved_status_path = (
        scenario_artifact_path(case_dir, status_file, "scenario-status.json")
        if status_file
        else None
    )
    status = {
        "schema_version": 1,
        "status": "starting",
        "case": case_dir.name,
        "variant": "vulnerable" if isVulnerable else "fixed",
        "system": system,
        "pid": os.getpid(),
        "ssh": {},
        "log": str(transcript_path) if transcript_path else None,
        "interaction": {
            "mode": "direct" if log_mode == LOG_LIVE else "bounded-command-proxy",
            "prompt": "scenario> " if log_mode != LOG_LIVE else None,
            "exit_command": ":quit" if log_mode != LOG_LIVE else "Ctrl+D",
        },
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    info("Extracting VM names from flake...")
    child = None
    transcript = None
    try:
        subprocess.run(["git", "add", str(case_dir)], cwd=USER_DIR, capture_output=True)
        write_scenario_status(resolved_status_path, status)

        if transcript_path:
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript = transcript_path.open(
                "w", encoding="utf-8", errors="replace", buffering=1
            )
            info(f"Scenario transcript: {transcript_path}")
        child = pexpect.spawn(
            f"nix run .#start-scenario-vulnerable-{vulnerable_str}-{system}",
            cwd=str(case_dir),
            encoding="utf-8",
            echo=False
        )

        # In file mode the raw child stream never reaches the LLM-facing
        # console. The command proxy emits only bounded command responses.
        child.logfile_read = sys.stdout if log_mode == LOG_LIVE else transcript
        child.logfile_send = transcript if log_mode == LOG_FILE else None

        clean_text = read_until_clean(
            child,
            "additionally exposed symbols:",
            timeout=120,
        )

        child.sendline("test_script()")

        # The test driver prints the SSH commands at startup; with a nixpkgs
        # older than NixOS 25.05, the scenario script prints them instead.
        clean_text += "\n" + read_until_clean(
            child,
            "INTERACTIVE MODE SETUP COMPLETE. READY FOR INTERACTIVE TESTING.",
            timeout=SCENARIO_BOOT_TIMEOUT,
        )

        ssh_commands = dict(re.findall(
            r"^\s*([A-Za-z0-9._-]+):\s+(ssh\b[^\r\n]+)$",
            clean_text,
            re.MULTILINE,
        ))

        if len(ssh_commands) == 0:
            raise RuntimeError("Did not find any SSH commands in the output. Maybe there is no VM available?")

        time.sleep(2)  # Give the child process time to settle before launching terminals.

        ssh_ready = {
            name: verify_ssh_access(name, cmd)
            for name, cmd in ssh_commands.items()
        }

        if popup:
            for name, cmd in ssh_commands.items():
                if not ssh_ready[name]:
                    warning(f"Skipping the SSH window for {name} because its connection check failed.")
                    continue
                launch_ssh_popup(name, cmd, case_dir, terminal=terminal)

        info(f"{GREEN}To access the machines, use the following SSH commands:{NC}")
        for name, cmd in ssh_commands.items():
            print(f"  - {name}: {cmd}")

        if log_mode == LOG_LIVE:
            info(f"{RED}To exit the scenario, press Ctrl+D in this terminal and choose 'Yes' to kill the VMs.{NC}")
        else:
            info(f"{RED}To exit the scenario and kill its VMs, enter :quit at the scenario> prompt.{NC}")
        status.update({
            "status": "ready",
            "ssh": ssh_commands,
            "ssh_verified": ssh_ready,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        write_scenario_status(resolved_status_path, status)
        if resolved_status_path:
            info(f"Scenario status: {resolved_status_path}")

        if log_mode == LOG_LIVE:
            child.logfile = None
            child.logfile_read = None
            child.logfile_send = None
            child.interact()
        else:
            info("Use one-line Python commands at 'scenario>'; use exec(<quoted string>) for multi-line Python.")
            proxy_scenario_commands(
                child,
                command_timeout=command_timeout,
                full_output_logged=transcript is not None,
            )

        status.update({
            "status": "stopped",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        write_scenario_status(resolved_status_path, status)
        return True

    except KeyboardInterrupt:
        status.update({
            "status": "interrupted",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        write_scenario_status(resolved_status_path, status)
        raise
    except ScenarioDeadlineExceeded as e:
        status.update({
            "status": "timeout",
            "error": str(e),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        write_scenario_status(resolved_status_path, status)
        error(str(e))
    except Exception as e:
        status.update({
            "status": "error",
            "error": str(e),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        write_scenario_status(resolved_status_path, status)
        error(f"Could not start scenario: {e}")
    finally:
        if child is not None and child.isalive():
            try:
                if status["status"] == "timeout":
                    stop_scenario_child(child, timeout=SCENARIO_SHUTDOWN_SECONDS - 5)
            finally:
                child.close(force=True)
        if transcript is not None:
            transcript.close()

def start_scenario():
    """Start scenario for a single case from the interactive menu."""
    selected = prompt_case(
        message="Select CVE case to start:",
        require_nix_entry=True,
    )

    if selected is None:
        show_main_menu()
        return

    is_vulnerable = prompt_vulnerability()

    if is_vulnerable is None:
        show_main_menu()
        return

    start_scenario_case(selected, isVulnerable=is_vulnerable)
    show_main_menu()

def get_standalone_vm_data(case_dir: Path) -> dict:
    """Return standalone VM metadata for a case."""
    print(f"{BLUE}Scanning for available VMs...{NC}")

    if (case_dir / "flake.nix").exists():
        result = subprocess.run(
            ["nix", "eval", "--json", ".#standaloneVMs", "--apply", "builtins.attrNames"],
            cwd=case_dir,
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            vm_names = json.loads(result.stdout)
            if not vm_names:
                error("No standalone VMs found for this case.")
            return {
                "kind": "flake-standalone",
                "names": vm_names,
            }

        if not (case_dir / "default.nix").exists():
            error(f"Failed to get available VMs: {result.stderr}")

    if (case_dir / "default.nix").exists():
        try:
            result = subprocess.run(
                ["nix-instantiate", "--eval", "--json", "--expr", "builtins.attrNames (import ./default.nix)"],
                cwd=case_dir,
                capture_output=True,
                text=True,
            )

            if result.returncode != 0:
                error(f"Failed to get available VMs: {result.stderr}")

            vm_names = [
                name for name in json.loads(result.stdout)
                if name.startswith("vm")
            ]

            if not vm_names:
                error("No standalone VMs found for this case.")

            return {
                "kind": "default-nix",
                "names": vm_names,
            }
        except Exception as e:
            error(f"Error getting available VMs: {e}")

    error("No flake.nix or default.nix found in case directory")

def prompt_standalone_vm(vm_names: list[str]) -> str | None:
    """Prompt for a standalone VM name."""
    choice = questionary.select(
        message="Select a VM to run:",
        choices=vm_names + ["Cancel"],
        qmark="?",
        pointer="→",
    ).ask()

    if choice == "Cancel":
        return None

    return choice

def run_standalone_vm(case_dir: Path, vm_name: str | None = None, allow_prompt: bool = True) -> bool:
    """Run one standalone VM."""
    info("Running standalone VM machine...")
    print()

    info("Cleaning previous VM outputs...")
    if clean_output(case_dir) is None:
        return False

    vm_data = get_standalone_vm_data(case_dir)
    vm_names = vm_data["names"]

    if vm_name is None:
        if not allow_prompt:
            error("--name is required when running a VM without prompts")
        vm_name = prompt_standalone_vm(vm_names)

    if vm_name is None:
        return False

    selected_vm = resolve_named_choice(vm_name, vm_names, "VM")

    info("Press Ctrl + A + X to exit the VM and return to the menu.")
    info(f"Starting VM: {selected_vm}...")
    try:
        if vm_data["kind"] == "flake-standalone":
            result = subprocess.run(
                ["nix", "run", f".#standaloneVMs.{selected_vm}"],
                cwd=case_dir,
            )
        else:
            result = subprocess.run(
                ["nix-build", "default.nix", "-A", selected_vm],
                cwd=case_dir,
            )

            if result.returncode != 0:
                return False

            run_scripts = sorted((case_dir / "result" / "bin").glob("run-*-vm"))
            if not run_scripts:
                error("No VM launcher found under result/bin after nix-build")

            result = subprocess.run(
                [str(run_scripts[0])],
                cwd=case_dir,
            )

        return result.returncode == 0
    except Exception as e:
        error(f"Error starting VM: {e}")

def run_standalone_vms():
    """Run standalone VM machines from the interactive menu."""
    selected = prompt_case(
        message="Select CVE case to test:",
        require_nix_entry=True,
    )

    if selected is None:
        show_main_menu()
        return

    run_standalone_vm(selected)
    show_main_menu()

def update_flake_case(case_dir: Path) -> bool:
    """Update nix flake for a single case"""
    if not (case_dir / "flake.nix").exists():
        warning(f"Cannot update {case_dir.name}: update-flakes supports flake-backed cases only")
        return False

    info(f"Updating nix flake for: {case_dir.name}")
    print()
    
    try:
        result = subprocess.run(
            ["nix", "flake", "update"],
            cwd=case_dir,
            capture_output=True,
            text=True
        )
        
        if result.returncode == 0:
            success(f"Flake updated successfully: {case_dir.name}")
            return True
        else:
            warning(f"Failed to update flake: {case_dir.name}")
            print_command_tail(result)
            return False
    except Exception as e:
        error(f"Error updating flake: {e}")
    

def update_all_flakes(pause: bool = False) -> bool:
    """Update nix flakes for all cases"""
    info("Updating nix flakes for all cases...")
    print()
    
    cases = [
        case_dir
        for case_dir in list_case_dirs(require_nix_entry=True)
        if (case_dir / "flake.nix").exists()
    ]
    failed = 0
    
    for case_dir in cases:
        if not update_flake_case(case_dir):
            failed += 1
    
    if pause:
        wait_for_enter()

    return failed == 0

def update_flakes():
    """Update nix flakes for existing cases"""
    info("Updating nix flakes for existing cases...")
    print()
    
    selected = prompt_case(
        message="Select CVE case to test:",
        include_all=True,
        require_nix_entry=True,
    )
    
    if selected is None:
        show_main_menu()
        return
    
    if selected == ALL_CASES:
        update_all_flakes(pause=True)
    else:
        update_flake_case(selected)
    show_main_menu()

def show_loc_report():
    """Show a line-count report from the interactive menu."""
    selected = prompt_case(
        message="Select CVE case to count:",
        include_all=True,
    )
    if selected is not None:
        print_loc_report(REPORT_DIR if selected == ALL_CASES else selected)
        wait_for_enter()
    show_main_menu()

def clean_cases_from_menu():
    """Clean generated artifacts from the interactive menu."""
    selected = prompt_case(
        message="Select CVE case to clean:",
        include_all=True,
    )
    if selected is not None:
        cases = list_case_dirs() if selected == ALL_CASES else [selected]
        cleanup_cases(cases)
        wait_for_enter()
    show_main_menu()

def show_main_menu():
    """Display main menu"""

# ASCII art generated with https://asciiart.website/figlet.php and snowflake from https://ascii.co.uk/art/snow
    print(r"""
   .      .                                                                                             .      .   
   _\/  \/_    ███╗   ██╗██╗ ██████╗███████╗     █████╗ ██████╗  ██████╗██╗  ██╗██╗██╗   ██╗███████╗    _\/  \/_   
    _\/\/_     ████╗  ██║██║██╔════╝██╔════╝    ██╔══██╗██╔══██╗██╔════╝██║  ██║██║██║   ██║██╔════╝     _\/\/_    
_\_\_\/\/_/_/_ ██╔██╗ ██║██║██║     █████╗      ███████║██████╔╝██║     ███████║██║██║   ██║█████╗   _\_\_\/\/_/_/_
 / /_/\/\_\ \  ██║╚██╗██║██║██║     ██╔══╝      ██╔══██║██╔══██╗██║     ██╔══██║██║╚██╗ ██╔╝██╔══╝    / /_/\/\_\ \ 
    _/\/\_     ██║ ╚████║██║╚██████╗███████╗    ██║  ██║██║  ██║╚██████╗██║  ██║██║ ╚████╔╝ ███████╗     _/\/\_    
    /\  /\     ╚═╝  ╚═══╝╚═╝ ╚═════╝╚══════╝    ╚═╝  ╚═╝╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝╚═╝  ╚═══╝  ╚══════╝     /\  /\    
   '      '                                                                                             '      '   
    """)

    choice = questionary.select(
        message="What would you like to do?",
        choices=[
            "Initialize a recipe",
            "Start interactive scenario",
            "Run tests",
            "Run standalone VM machines",
            "Update flakes for CVE cases",
            "Report CVE line counts",
            "Clean generated case artifacts",
            "Exit"
        ],
        qmark="?",
        pointer="→",
    ).ask()
    
    if choice == "Initialize a recipe":
        initialize_recipe()
        wait_for_enter()
        show_main_menu()
    elif choice == "Start interactive scenario":
        start_scenario()
    elif choice == "Run tests":
        run_tests()
    elif choice == "Run standalone VM machines":
        run_standalone_vms()
    elif choice == "Update flakes for CVE cases":
        update_flakes()
    elif choice == "Report CVE line counts":
        show_loc_report()
    elif choice == "Clean generated case artifacts":
        clean_cases_from_menu()
    elif choice == "Exit":
        print("Goodbye!")
        sys.exit(0)

def parse_bool(value: str) -> bool:
    """Parse a command-line boolean value."""
    normalized = value.strip().casefold()

    if normalized in {"true", "t", "yes", "y", "1"}:
        return True

    if normalized in {"false", "f", "no", "n", "0"}:
        return False

    raise argparse.ArgumentTypeError("expected true or false")


def parse_positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("expected a positive number")
    return parsed

class TestLogAction(argparse.Action):
    """Parse --log MODE [FILE]."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: list[str],
        option_string: str | None = None,
    ):
        mode = values[0].casefold()

        if mode not in LOG_MODES:
            parser.error("--log mode must be one of: live, file, none")

        if mode == LOG_FILE:
            if len(values) > 2:
                parser.error("--log file accepts at most one filename")
            filename = values[1] if len(values) == 2 else None
        else:
            if len(values) != 1:
                parser.error(f"--log {mode} does not accept a filename")
            filename = None

        setattr(namespace, self.dest, (mode, filename))

class TestHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Format the optional test log filename clearly."""

    def _format_args(self, action: argparse.Action, default_metavar: str) -> str:
        if isinstance(action, TestLogAction):
            return "MODE [FILE]"
        return super()._format_args(action, default_metavar)

def add_case_args(
    parser: argparse.ArgumentParser,
    include_all: bool = False,
    case_help: str = "case name or path, for example cve-2016-5195-dirty-cow",
    all_help: str = "apply the command to all valid CVE cases",
):
    """Add case selection options to a command parser."""
    parser.add_argument(
        "--case",
        dest="case_name",
        help=case_help,
    )

    if include_all:
        parser.add_argument(
            "--all",
            action="store_true",
            help=all_help,
        )
    else:
        parser.set_defaults(all=False)

def add_vulnerability_arg(parser: argparse.ArgumentParser):
    """Add vulnerable/non-vulnerable selection to a command parser."""
    parser.add_argument(
        "--vulnerable",
        type=parse_bool,
        default=True,
        metavar="{true,false}",
        help="run the vulnerable variant: true or false (default: true)",
    )

def add_system_arg(parser: argparse.ArgumentParser):
    """Add Nix system selection to a command parser."""
    parser.add_argument(
        "--system",
        default=systemStr,
        help=f"Nix system tag to use for generated outputs (default: {systemStr})",
    )

def add_no_prompt_arg(parser: argparse.ArgumentParser):
    """Add the no-prompt option to a command parser."""
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="fail instead of asking interactively for missing arguments",
    )

def build_parser() -> argparse.ArgumentParser:
    """Build the command-line interface."""
    parser = argparse.ArgumentParser(
        prog="nice-archive",
        description="CLI tool for managing reproducible NICE Archive security reports.",
    )

    commands = parser.add_subparsers(dest="command", metavar="command")

    start_parser = commands.add_parser(
        "start",
        help="open the interactive menu",
        description="Open the interactive NICE Archive menu.",
    )
    start_parser.set_defaults(action="start", print_help_when_empty=False)

    init_parser = commands.add_parser(
        "init",
        aliases=["init-recipe"],
        help="initialize a recipe template interactively",
        description=(
            "Create a new recipe under ./cves/ by choosing a topology, test generator, "
            "and named machines with variants. Existing paths are never overwritten."
        ),
    )
    init_parser.add_argument(
        "--case",
        dest="case_name",
        metavar="NAME",
        help="new directory name: cve-yyyy-nnnn-short-description (prompted if omitted)",
    )
    init_parser.set_defaults(action="init_recipe", print_help_when_empty=False)

    list_cves_parser = commands.add_parser(
        "list-cves",
        help="list available CVE cases",
        description="List valid CVE case directories.",
    )
    list_cves_parser.set_defaults(action="list_cves", print_help_when_empty=False)

    loc_parser = commands.add_parser(
        "loc-report",
        aliases=["cve-loc-report"],
        help="count VM and test lines in CVE cases",
        description="Report root-level VM and test line counts for CVE cases.",
    )
    loc_parser.add_argument(
        "root_dir",
        nargs="?",
        type=Path,
        help="case, CVE collection, or repository directory (default: current directory)",
    )
    add_case_args(
        loc_parser,
        include_all=True,
        all_help="report on all CVE directories in this repository",
    )
    loc_parser.set_defaults(action="loc_report", print_help_when_empty=False)

    cleanup_parser = commands.add_parser(
        "cleanup",
        help="remove generated case artifacts",
        description="Remove generated logs, VM disks, test history, and result links.",
    )
    add_case_args(
        cleanup_parser,
        include_all=True,
        all_help="clean all case directories in this repository",
    )
    add_no_prompt_arg(cleanup_parser)
    cleanup_parser.set_defaults(action="cleanup", print_help_when_empty=True, command_parser=cleanup_parser)

    begin_test_parser = commands.add_parser(
        "begin-test-phase",
        help="start the 40-minute automated-test phase for this attempt",
    )
    begin_test_parser.set_defaults(action="begin_test_phase", print_help_when_empty=False)

    test_parser = commands.add_parser(
        "test",
        help="run CVE tests",
        description="Run one CVE test or all CVE tests.",
        formatter_class=TestHelpFormatter,
        epilog="""logging modes:
  --log live              print test output live; do not create a log file
  --log file              save the full log using the default per-case name
  --log file NAME         save the full log as NAME inside each case directory
  --log none              suppress test output and do not create a log file

CLI test runs default to "--log file". In the interactive menu, single-case
tests use live logging and all-case runs suppress test output. With
--interactive, output is always shown live; "--log file" also saves a
transcript.""",
    )
    add_case_args(test_parser, include_all=True)
    add_vulnerability_arg(test_parser)
    add_system_arg(test_parser)
    add_no_prompt_arg(test_parser)
    test_parser.add_argument(
        "--refresh",
        action="store_true",
        help="pass --refresh to nix run",
    )
    test_parser.add_argument(
        "--interactive",
        action="store_true",
        help=(
            "run the test script on the interactive driver so graphical VMs show their "
            "display; only for cases with a graphical VM"
        ),
    )
    test_parser.add_argument(
        "--log",
        nargs="+",
        action=TestLogAction,
        default=(LOG_FILE, None),
        dest="test_log",
        metavar="MODE [FILE]",
        help=(
            "test logging mode: live, file [FILE], or none "
            "(default: file with an automatic per-case filename)"
        ),
    )
    test_parser.set_defaults(action="test", print_help_when_empty=True, command_parser=test_parser)

    scenario_parser = commands.add_parser(
        "scenario",
        help="start an interactive CVE scenario",
        description="Start a CVE scenario with a 10-minute limit and attach to the interactive test driver.",
        formatter_class=TestHelpFormatter,
        epilog="""quiet proxy workflow:
  1. Wait for the "scenario> " readiness prompt, then read --status-file.
  2. Write one-line test-driver Python to stdin; use exec("...\\n...") for multiple lines.
  3. Read through </scenario-command-output> for the bounded response.
  4. Write :quit to stop the scenario and its VMs, then wait for process exit.""",
    )
    add_case_args(scenario_parser)
    add_vulnerability_arg(scenario_parser)
    add_system_arg(scenario_parser)
    add_no_prompt_arg(scenario_parser)
    scenario_parser.add_argument(
        "--popup",
        type=parse_bool,
        default=True,
        metavar="{true,false}",
        help="open SSH terminal windows after VMs are ready: true or false (default: true)",
    )
    scenario_parser.add_argument(
        "--terminal",
        choices=("terminator", "xterm"),
        default="terminator",
        help="SSH popup terminal (default: terminator, with xterm fallback on startup failure)",
    )
    scenario_parser.add_argument(
        "--log",
        nargs="+",
        action=TestLogAction,
        default=(LOG_LIVE, None),
        dest="scenario_log",
        metavar="MODE [FILE]",
        help=(
            "scenario logging: live keeps direct interactive output; file [FILE] stores the full "
            "transcript and enables the bounded command proxy; none enables the proxy without a transcript"
        ),
    )
    scenario_parser.add_argument(
        "--status-file",
        metavar="FILE",
        help="write atomic scenario lifecycle, SSH, log, and interaction metadata as JSON",
    )
    scenario_parser.add_argument(
        "--command-timeout",
        type=parse_positive_float,
        default=DEFAULT_SCENARIO_COMMAND_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help="maximum time for one command submitted through the quiet scenario proxy",
    )
    scenario_parser.set_defaults(action="scenario", print_help_when_empty=True, command_parser=scenario_parser)

    vm_parser = commands.add_parser(
        "vm",
        help="run a standalone VM",
        description="Run a standalone VM for a CVE case.",
    )
    add_case_args(vm_parser)
    add_no_prompt_arg(vm_parser)
    vm_parser.add_argument(
        "--name",
        "--vm-name",
        dest="vm_name",
        help="standalone VM name to run",
    )
    vm_parser.set_defaults(action="vm", print_help_when_empty=True, command_parser=vm_parser)

    list_vms_parser = commands.add_parser(
        "list-vms",
        help="list standalone VMs for a CVE case",
        description="List standalone VM outputs for a CVE case.",
    )
    add_case_args(list_vms_parser)
    add_no_prompt_arg(list_vms_parser)
    list_vms_parser.set_defaults(action="list_vms", print_help_when_empty=True, command_parser=list_vms_parser)

    update_parser = commands.add_parser(
        "update-flakes",
        aliases=["update"],
        help="update flake.lock files",
        description=(
            "Update flake.lock for one flake-backed CVE case or all "
            "flake-backed cases."
        ),
    )
    add_case_args(
        update_parser,
        include_all=True,
        case_help=(
            "flake-backed case name or path, for example "
            "cve-2020-7247-opensmtpd"
        ),
        all_help="apply the command to all flake-backed CVE cases",
    )
    add_no_prompt_arg(update_parser)
    update_parser.set_defaults(
        action="update_flakes",
        print_help_when_empty=True,
        command_parser=update_parser,
    )

    return parser

def has_cli_action(args: argparse.Namespace) -> bool:
    """Return whether a CLI action flag was selected."""
    return getattr(args, "action", None) is not None

def cli_vulnerability(args: argparse.Namespace) -> bool:
    """Return the selected vulnerability variant, defaulting to vulnerable."""
    return getattr(args, "vulnerable", True)

def cli_case(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    message: str,
    include_all: bool = False,
    require_nix_entry: bool = True,
) -> Path | str:
    """Resolve a case from CLI args, prompting only when needed."""
    case_name = getattr(args, "case_name", None)
    all_cases = getattr(args, "all", False)
    no_prompt = getattr(args, "no_prompt", False)

    if case_name and all_cases:
        parser.error("--case and --all cannot be used together")

    if all_cases:
        if include_all:
            return ALL_CASES
        parser.error("--all is not valid for this action")

    if case_name:
        return resolve_case(case_name, require_nix_entry=require_nix_entry)

    if no_prompt:
        parser.error("--case is required for this action")

    selected = prompt_case(
        message=message,
        include_all=include_all,
        require_nix_entry=require_nix_entry,
    )

    if selected is None:
        sys.exit(0)

    return selected

def list_cases() -> bool:
    """Print valid CVE case names."""
    for case_dir in list_case_dirs(require_nix_entry=True):
        print(case_dir.name)
    return True

def list_standalone_vms(case_dir: Path) -> bool:
    """Print standalone VM names for a case."""
    vm_data = get_standalone_vm_data(case_dir)
    for vm_name in vm_data["names"]:
        print(vm_name)
    return True

def run_cli(args: argparse.Namespace, parser: argparse.ArgumentParser) -> bool:
    """Run a non-menu command-line action."""
    action = getattr(args, "action", None)

    if action == "start":
        show_main_menu()
        return True

    if action == "init_recipe":
        return initialize_recipe(args.case_name)

    if action == "list_cves":
        return list_cases()

    if action == "loc_report":
        if args.root_dir is not None and (args.case_name or args.all):
            parser.error("ROOT_DIR cannot be combined with --case or --all")
        if args.case_name and args.all:
            parser.error("--case and --all cannot be used together")
        if args.case_name:
            root_dir = resolve_case(args.case_name)
        elif args.all:
            root_dir = REPORT_DIR
        else:
            root_dir = args.root_dir or USER_DIR
        return print_loc_report(root_dir)

    if action == "cleanup":
        selected = cli_case(
            args,
            parser,
            message="Select CVE case to clean:",
            include_all=True,
            require_nix_entry=False,
        )
        cases = list_case_dirs() if selected == ALL_CASES else [selected]
        return cleanup_cases(cases)

    if action == "begin_test_phase":
        remaining = start_phase_budget("test")
        if remaining is None:
            warning("Set NICE_ARCHIVE_PHASE_BUDGET_FILE to enforce a shared phase clock")
        elif remaining <= 0:
            error("The 40-minute automated-test phase is exhausted")
        else:
            info(f"Automated-test phase: {int(remaining)} seconds remaining")
        return True

    if action == "list_vms":
        case_dir = cli_case(
            args,
            parser,
            message="Select CVE case to inspect:",
            require_nix_entry=True,
        )
        return list_standalone_vms(case_dir)

    if action == "scenario":
        log_mode, log_file = args.scenario_log
        case_dir = cli_case(
            args,
            parser,
            message="Select CVE case to start:",
            require_nix_entry=True,
        )
        return start_scenario_case(
            case_dir,
            isVulnerable=cli_vulnerability(args),
            system=args.system,
            popup=args.popup,
            terminal=args.terminal,
            log_mode=log_mode,
            log_file=log_file,
            status_file=args.status_file,
            command_timeout=args.command_timeout,
        )

    if action == "test":
        log_mode, log_file = args.test_log
        selected = cli_case(
            args,
            parser,
            message="Select CVE case to test:",
            include_all=True,
            require_nix_entry=True,
        )

        if selected == ALL_CASES:
            if args.interactive:
                parser.error("--interactive runs one case; it cannot be combined with --all")
            return run_all_tests(
                isVulnerable=cli_vulnerability(args),
                refresh=True,
                log_mode=log_mode,
                log_file=log_file,
                system=args.system,
            )

        if args.interactive and not has_interactive_test(selected, cli_vulnerability(args), args.system):
            error(
                f"{selected.name} has no {interactive_test_attr(cli_vulnerability(args), args.system)} "
                "output; interactive tests are generated only for cases with a graphical VM"
            )

        return run_single_test(
            selected,
            isVulnerable=cli_vulnerability(args),
            refresh=args.refresh,
            log_mode=log_mode,
            log_file=log_file,
            system=args.system,
            interactive=args.interactive,
        )

    if action == "vm":
        case_dir = cli_case(
            args,
            parser,
            message="Select CVE case to test:",
            require_nix_entry=True,
        )
        return run_standalone_vm(
            case_dir,
            vm_name=args.vm_name,
            allow_prompt=not args.no_prompt,
        )

    if action == "update_flakes":
        selected = cli_case(
            args,
            parser,
            message="Select CVE case to update:",
            include_all=True,
            require_nix_entry=True,
        )

        if selected == ALL_CASES:
            return update_all_flakes()

        return update_flake_case(selected)

    parser.error("choose a command such as start, init, test, scenario, vm, cleanup, loc-report, update-flakes, list-cves, or list-vms")

def main(argv: list[str] | None = None):
    """Main entry point"""
    cli_args = sys.argv[1:] if argv is None else argv

    if not REPORT_DIR.exists():
        warning(f"Report directory not found, creating: {REPORT_DIR}")
        REPORT_DIR.mkdir(parents=True)

    parser = build_parser()
    args = parser.parse_args(cli_args)

    if not has_cli_action(args):
        parser.print_help()
        return

    if len(cli_args) == 1 and getattr(args, "print_help_when_empty", False):
        args.command_parser.print_help()
        return

    ok = run_cli(args, parser)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
