"""
Assertion blocks for NixOS test framework.

This module provides helper functions for NixOS test assertions.
These functions assume they're running within a NixOS test environment
where machine objects have methods like succeed(), execute(), wait_for_file(), etc.

Most blocks take ``expected``: True (the default) asserts that the effect
happened, False asserts that it did not. The file blocks use ``is_existing``
for the same purpose. Negative checks are taken once, without waiting.
"""

import inspect
import json
import re
import shlex
import time


def _with_timeout(method, *args, timeout):
    """Call a driver method, passing timeout only when this driver supports it.

    Older nixpkgs test drivers (e.g. those pinned by historical vulnerable
    systems) lack the timeout parameter on wait_for_file and wait_for_text.
    """
    if "timeout" in inspect.signature(method).parameters:
        return method(*args, timeout=timeout)
    return method(*args)


def _banner(name, expected):
    print(f"ASSERTION BLOCK: {name} (expected={expected})")


def assert_service_log_contains(
    machine, check_message, unit, failed_message="", expected=True, timeout=60
):
    """Check whether a service's journalctl log contains a specific message."""
    _banner("assert_service_log_contains", expected)
    journal = f"journalctl -u {shlex.quote(unit)} --no-pager"

    if expected:
        stdout = machine.wait_until_succeeds(
            f"{journal} | grep -F -A 10 -B 10 -- {shlex.quote(check_message)}",
            timeout=timeout,
        )
    else:
        stdout = machine.succeed(journal, timeout=timeout)
    print(stdout)

    found = check_message in stdout
    assert found == expected, failed_message or (
        f"{'Did not find' if expected else 'Found unexpected'} "
        f"'{check_message}' in the {unit} log"
    )


def assert_root_privileges(machine, user, expected=True, timeout=60):
    """Check whether a user exists with root privileges.

    The negative check passes when the user does not exist or is not UID 0.
    """
    _banner("assert_root_privileges", expected)
    quoted_user = shlex.quote(user)
    status, _ = machine.execute(f"id {quoted_user}", timeout=timeout)
    if status != 0:
        print(f"User {user} does not exist")
        assert not expected, f"User {user} does not exist"
        return

    stdout = machine.succeed(f"su - {quoted_user} -c id", timeout=timeout)
    print(stdout)

    if expected:
        assert "uid=0(" in stdout and "gid=0(" in stdout, (
            f"User {user} does not have root privileges"
        )
    else:
        assert "uid=0(" not in stdout, f"User {user} has root privileges"


def assert_screen_text(machine, text, expected=True, timeout=60):
    """Check whether OCR can find text on the machine screen."""
    _banner("assert_screen_text", expected)

    if expected:
        _with_timeout(machine.wait_for_text, text, timeout=timeout)
    else:
        screen = machine.get_screen_text()
        print(screen)
        assert text not in screen, f"Found unexpected text on screen: {text}"


def assert_file_exists(machine, file_path, is_existing=True, timeout=90):
    """Check if a file exists or doesn't exist."""
    print(
        f"ASSERTION BLOCK: assert_file_exists (expecting file to be "
        f"{'present' if is_existing else 'absent'})"
    )

    if is_existing:
        _with_timeout(machine.wait_for_file, file_path, timeout=timeout)
    else:
        machine.wait_until_succeeds(
            f"test ! -e {shlex.quote(file_path)}", timeout=timeout
        )


def assert_file_contains(machine, file_path, content, is_existing=True, timeout=90):
    """Check whether an existing file contains or omits specific content."""
    print(
        f"ASSERTION BLOCK: assert_file_contains (expecting content to be "
        f"{'present' if is_existing else 'absent'})"
    )

    _with_timeout(machine.wait_for_file, file_path, timeout=timeout)
    stdout = machine.succeed(f"cat {shlex.quote(file_path)}", timeout=timeout)
    print(stdout)

    found = f"{content}" in stdout
    assert found == is_existing, (
        f"File {file_path} "
        f"{'does not contain expected' if is_existing else 'contains unexpected'} "
        f"content: {content}"
    )


def assert_file_size_equals(
    machine, file_path, expected_size, expected=True, timeout=90
):
    """Check whether a file has the expected size in bytes."""
    _banner("assert_file_size_equals", expected)

    _with_timeout(machine.wait_for_file, file_path, timeout=timeout)
    stdout = machine.succeed(f"stat -c%s {shlex.quote(file_path)}", timeout=timeout)
    print(stdout)

    actual_size = int(stdout.strip())
    assert (actual_size == expected_size) == expected, (
        f"File size of {file_path} is {actual_size}, "
        f"expected {'' if expected else 'anything but '}{expected_size}"
    )


def _assert_command_killed_by_limit(
    machine, limit, command, kill_statuses, expected, timeout
):
    status, output = machine.execute(f"prlimit {limit} {command}", timeout=timeout)
    print((status, output))

    killed = status in kill_statuses
    assert killed == expected, (
        f"Command {'was not' if expected else 'was'} killed by {limit}; "
        f"status {status}: {output}"
    )


def _read_unit_usage(machine, unit, prop):
    # The value is "[not set]" while the unit is off.
    output = machine.succeed(
        f"systemctl show -p ActiveState -p {prop} {shlex.quote(unit)}", timeout=10
    )
    state = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    value = state.get(prop, "")
    return state.get("ActiveState"), int(value) if value.isdigit() else None


def _assert_unit_usage_above(
    machine, unit, prop, limit, expected, timeout, idle_delta, baseline=0, window=None
):
    # Poll the unit's accounting value, minus the baseline (None: the first
    # value read). Stop when it goes above the limit or the unit is not
    # running. A negative check also stops when the unit is idle (grew by at
    # most idle_delta since the last read) or after window seconds. timeout
    # bounds both.
    if not expected and window is not None:
        timeout = min(timeout, window)
    deadline = time.time() + timeout
    total = usage = None
    while True:
        previous = total
        active_state, total = _read_unit_usage(machine, unit, prop)
        if total is None:
            usage = None
        else:
            if baseline is None:
                baseline = total
            elif total < baseline:
                baseline = 0  # the unit restarted, which resets the counter
            usage = total - baseline
        above = usage is not None and usage > limit
        running = active_state == "active"
        idle = None not in (previous, total) and 0 <= total - previous <= idle_delta
        if above or not running or (not expected and idle):
            break
        if time.time() >= deadline:
            break
        time.sleep(1)
    print(
        f"{unit} {prop}={total}, counted {usage}, limit {limit}, "
        f"ActiveState={active_state}"
    )

    assert expected or running, f"{unit} is not running ({active_state})"
    assert usage is not None, f"{unit} has no {prop} ({active_state})"
    assert above == expected, (
        f"{unit} used {usage} of {prop}, {'not ' if expected else ''}above {limit}"
    )


def get_cpu_usage(machine, unit):
    """Return the CPU time in seconds that a systemd unit has used since it started.

    Read it before the trigger and pass it to assert_cpu_usage_high as since.
    """
    active_state, usage = _read_unit_usage(machine, unit, "CPUUsageNSec")
    assert usage is not None, f"{unit} has no CPUUsageNSec ({active_state})"
    return usage / 1_000_000_000


def assert_cpu_usage_high(
    machine,
    command=None,
    maximum_cpu_time_usage="5",
    expected=True,
    timeout=90,
    *,
    unit=None,
    since=None,
):
    """Check whether a command or a systemd unit exceeds maximum CPU time usage.

    With command, the command runs under prlimit and must be killed by the
    limit (seconds). With unit, the CPU time that the unit uses from now on
    must go above the limit within timeout; with expected=False it must stay
    below the limit until the unit is idle, or for twice the limit in seconds.

    To count from an earlier point, such as before the trigger, pass the value
    that get_cpu_usage returned there as since.
    """
    _banner("assert_cpu_usage_high", expected)
    assert (command is None) != (unit is None), "Pass either command or unit"
    assert since is None or unit is not None, "since needs unit"
    if unit is not None:
        limit_ns = int(float(maximum_cpu_time_usage) * 1_000_000_000)
        _assert_unit_usage_above(
            machine,
            unit,
            "CPUUsageNSec",
            limit_ns,
            expected,
            timeout,
            idle_delta=100_000_000,  # 0.1 s of CPU between reads
            baseline=None if since is None else int(since * 1_000_000_000),
            # A service that stays busy goes above the limit in this time.
            window=2 * float(maximum_cpu_time_usage),
        )
        return
    _assert_command_killed_by_limit(
        machine,
        f"--cpu={maximum_cpu_time_usage}",
        command,
        (152, 137),
        expected,
        timeout,
    )


def assert_memory_usage_high(
    machine,
    command=None,
    maximum_memory_usage=None,
    expected=True,
    timeout=90,
    *,
    unit=None,
):
    """Check whether a command or a systemd unit exceeds maximum memory usage.

    With command, the command runs under prlimit and must be killed by the
    address-space limit (bytes). With unit, the unit's MemoryPeak (bytes,
    systemd 255 or later) must go above the limit within timeout; with
    expected=False it must stay below the limit until the peak stops growing.
    """
    _banner("assert_memory_usage_high", expected)
    assert (command is None) != (unit is None), "Pass either command or unit"
    assert maximum_memory_usage is not None, "Pass maximum_memory_usage"
    if unit is not None:
        _assert_unit_usage_above(
            machine,
            unit,
            "MemoryPeak",
            int(maximum_memory_usage),
            expected,
            timeout,
            idle_delta=0,
        )
        return
    _assert_command_killed_by_limit(
        machine,
        f"--as={maximum_memory_usage}",
        command,
        (27, 139),
        expected,
        timeout,
    )


def assert_exact_execution_time(
    machine, command, expected_time, repeats=5, tolerance=0.5, timeout=90
):
    """Check if a command executes within expected time frame."""
    print("ASSERTION BLOCK: assert_exact_execution_time")

    times = []
    for _ in range(repeats):
        start_time = time.time()
        machine.succeed(command, timeout=timeout)
        times.append(time.time() - start_time)

    avg_time = sum(times) / len(times)
    print(f"Average execution time: {avg_time} seconds")
    assert abs(avg_time - expected_time) <= tolerance, (
        f"Execution time {avg_time} not within expected range of "
        f"{expected_time} ± {tolerance} seconds"
    )


def _find_core_dump(machine, unit_name, expected_signal, timeout):
    """Return `coredumpctl info` of a dump matching unit and signal, or None."""
    list_command = "coredumpctl list --no-pager --no-legend --json=short"
    status, output = machine.execute(list_command, timeout=timeout)
    print(output)
    if status != 0:
        # coredumpctl exits non-zero both on errors and when nothing is dumped.
        _, error = machine.execute(f"{list_command} 2>&1", timeout=timeout)
        assert "No coredumps found" in error, f"Error executing coredumpctl: {error}"
        return None

    signal = str(expected_signal).strip()
    for item in json.loads(output):
        if "pid" not in item:
            continue
        _, info = machine.execute(
            f"coredumpctl info {item['pid']} --no-pager 2>/dev/null | head -n 20",
            timeout=timeout,
        )
        print(info)
        signal_matches = expected_signal is None or (
            f"Signal: {signal}" in info or f"({signal})" in info
        )
        if f"Unit: {unit_name}" in info and signal_matches:
            return info
    return None


def assert_core_dump_exists(
    machine,
    unit_name="backdoor.service",
    expected_signal=None,
    repeats=10,
    repeat_command="",
    expected=True,
    timeout=90,
):
    """Check whether a core dump exists for a specific unit with expected signal.

    With repeat_command, the command is run first and, when a dump is
    expected, rerun between up to `repeats` checks.
    """
    _banner("assert_core_dump_exists", expected)

    if repeat_command:
        print(f"Initial command to trigger the core dump: {repeat_command}")
        machine.execute(repeat_command, timeout=timeout)

    attempts = repeats if expected and repeat_command else 1
    for attempt in range(attempts):
        print(f"Checking for core dump, attempt {attempt + 1}/{attempts}...")
        info = _find_core_dump(machine, unit_name, expected_signal, timeout)
        if info is not None or attempt + 1 == attempts:
            break
        print(f"Executing repeat command: {repeat_command}")
        machine.execute(repeat_command, timeout=timeout)
        time.sleep(5)

    if info is not None and "Signal:" in info:
        signal_info = info.split("Signal:")[1].split("\n")[0].strip()
        print(f"Core dump found for unit {unit_name} with signal {signal_info}")

    assert (info is not None) == expected, (
        f"{'No' if expected else 'Unexpected'} core dump found for unit "
        f"{unit_name} with signal {expected_signal or 'any'} "
        f"after {attempts} attempt(s)"
    )



# Lines the kernel prints only when it hits an error: an oops (the x86 die
# header, "Oops:" or, on older kernels, the trap name), a BUG()/BUG_ON(), a
# KASAN report ("BUG: KASAN:") or a panic. WARNING: is left out: a WARN_ON()
# lets the kernel go on, and the kernel also prints "WARNING:" for notices.
#
# The text must come right after the kernel timestamp. The console also carries
# the journal, where a program's line has its name in between:
# "[    8.950499] sh[1026]: BUG: ...".
_KERNEL_ERROR = re.compile(
    r"\[ *\d+\.\d+\](?:\[ *[TC]\d+\])? (?:watchdog: )?"
    r"(?:BUG:|Oops:|kernel BUG at |general protection fault|divide error:"
    r"|invalid opcode:|Kernel panic - not syncing)"
)


def assert_kernel_error(machine, contains=None, expected=True, timeout=120):
    """Check whether the serial console shows a kernel error line.

    contains: text that must also be on the console, e.g. the buggy
    function's name in the call trace.

    The serial console is read, not dmesg, because after a panic the guest
    has no shell, journal or disk left.
    """
    _banner("assert_kernel_error", expected)
    assert hasattr(machine, "get_console_log"), (
        "This test driver has no get_console_log(), which assert_kernel_error needs"
    )

    def errors():
        log = machine.get_console_log()
        if contains and contains not in log:
            return []
        return [
            line.strip()
            for line in log.splitlines()
            if _KERNEL_ERROR.match(line)
        ]

    deadline = time.monotonic() + timeout
    found = errors()
    while expected and not found and time.monotonic() < deadline:
        time.sleep(1)
        found = errors()

    for line in found[:20]:
        print(f"Kernel error: {line}")
    wanted = "kernel error line" + (f" with {contains!r} on the console" if contains else "")
    assert bool(found) == expected, (
        f"{'No' if expected else 'Unexpected'} {wanted}"
        + ("" if expected else f": {found[0]}")
    )
