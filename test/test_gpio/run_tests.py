#!/usr/bin/env python3
"""GPIO loader/provider checks, no hardware required.

Optional: --gpiod-api 2 --gpiod-include /path/to/libgpiod-2/include
uses that release's actual headers for the provider behavior checks.
"""
import argparse
import ctypes
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/hsp3/linux"
TEST = Path(__file__).resolve().parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--gpiod-api", choices=("1", "2"))
parser.add_argument("--gpiod-include", type=Path)
args = parser.parse_args()
CXX = shlex.split(os.environ.get("CXX", "g++"))

# Build selection must work without libgpiod, including cleanup after removal.
for mode, goal, expected in [
    ("auto", "all", 0), ("none", "all", 0), ("sysfs", "all", 0),
    ("gpiod", "all", 2), ("gpiod", "clean", 0), ("gpiod", "uninstall", 0),
    ("invalid", "all", 2),
]:
    check = subprocess.run(
        ["make", "-C", str(ROOT), "-n", f"GPIO={mode}", "PKG_CONFIG=false", goal],
        capture_output=True, text=True,
    )
    assert check.returncode == expected, check.stderr
    if mode in ("auto", "none"):
        assert " -o libhsp3gpio_" not in check.stdout

for goals, expected in [((), 2), (("clean", "uninstall"), 0), (("clean", "all"), 2)]:
    check = subprocess.run(
        ["make", "-C", str(ROOT), "-n", "GPIO=gpiod", "PKG_CONFIG=false", *goals],
        capture_output=True, text=True,
    )
    assert check.returncode == expected, check.stderr


def compile_to(target, *inputs, shared=False, flags=()):
    subprocess.run([
        *CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(SOURCE),
        *(["-fPIC", "-shared", "-Wl,-z,defs"] if shared else []),
        *flags, *map(str, inputs), "-o", str(target), "-ldl",
    ], check=True)


with tempfile.TemporaryDirectory(prefix="openhsp-gpio-test-") as directory:
    tmp = Path(directory)
    log = tmp / "provider.log"
    environment = {**os.environ, "GPIO_TEST_LOG": str(log), "LC_ALL": "C"}
    environment.pop("OPENHSP_GPIO_PROVIDER", None)
    loader = tmp / "loader"
    compile_to(loader, TEST / "loader.cpp", SOURCE / "devctrl_gpio.cpp")

    def run(mode, selection=None, contains=None, executable=loader):
        env = dict(environment)
        if selection is not None:
            env["OPENHSP_GPIO_PROVIDER"] = str(selection)
        result = subprocess.run([str(executable), mode], env=env, capture_output=True, text=True)
        assert result.returncode == 0, (result.stdout, result.stderr)
        if contains:
            assert contains in result.stdout, result.stdout

    good = tmp / "good.so"
    compile_to(good, TEST / "provider.cpp", shared=True)
    # A usable sysfs provider beside the executable must never be a fallback.
    (tmp / "libhsp3gpio_sysfs.so").symlink_to(good)
    run("unused", good)
    run("range", good)
    assert not log.exists(), "GPIO was initialized before a valid GPIO operation"
    run("failure", contains="libhsp3gpio_gpiod.so")
    run("failure", "none", contains="disabled")
    run("failure", tmp / "missing.so", contains="missing.so")
    assert not log.exists(), "An explicit selection fell back to another provider"
    run("sequence", good)
    assert log.read_text() == "init\nbye\n"
    (tmp / "libhsp3gpio_gpiod.so").symlink_to(good)
    run("sequence")
    run("sequence", "sysfs")
    run("operation_failure", good)
    run("global_port", good)

    # Exercise the real make rules across configuration changes without clean.
    build = tmp / "build"
    build_source = build / "src/hsp3/linux"
    build_source.mkdir(parents=True)
    for name in ("devctrl_gpio.cpp", "devctrl_gpio.h", "devctrl_gpio_provider.h"):
        shutil.copyfile(SOURCE / name, build_source / name)
    (build / "makefile").write_text(
        f"CXX = {shlex.join(CXX)}\nPKG_CONFIG = false\n"
        f"include {ROOT / 'makefile.gpio'}\n"
        "%.o: %.cpp\n\t$(CXX) $(CFLAGS_CL) -std=c++17 -c $< -o $@\n"
        "%.do: %.cpp\n\t$(CXX) $(CFLAGS_DISH) -std=c++17 -c $< -o $@\n"
        "%.gpo: %.cpp\n\t$(CXX) $(CFLAGS_GP) -std=c++17 -c $< -o $@\n"
    )
    objects = [f"src/hsp3/linux/devctrl_gpio.{suffix}" for suffix in ("o", "do", "gpo")]
    previous_times = None
    for selection in ("sysfs", "none", "auto", "sysfs"):
        command = ["make", "-s", f"GPIO={selection}", "CFLAGS_CL=-Wall",
                   "CFLAGS_DISH=-Wall", "CFLAGS_GP=-Wall", *objects]
        subprocess.run(command, cwd=build, check=True)
        times = [(build / name).stat().st_mtime_ns for name in objects]
        if previous_times:
            assert all(a != b for a, b in zip(times, previous_times)), "Selection did not rebuild loaders"
        subprocess.run(command, cwd=build, check=True)
        assert times == [(build / name).stat().st_mtime_ns for name in objects], "Unchanged selection rebuilt loaders"
        previous_times = times
        for name in objects:
            built_loader = tmp / "built-loader"
            compile_to(built_loader, TEST / "loader.cpp", build / name)
            if selection == "none":
                run("failure", executable=built_loader, contains="disabled")
            else:
                default = "sysfs" if selection == "sysfs" else "gpiod"
                other = "gpiod" if default == "sysfs" else "sysfs"
                other_module = tmp / f"libhsp3gpio_{other}.so"
                default_module = tmp / f"libhsp3gpio_{default}.so"
                other_module.unlink()
                run("sequence", executable=built_loader)
                run("sequence", "", executable=built_loader)
                other_module.symlink_to(good)
                default_module.unlink()
                run("failure", executable=built_loader, contains=default_module.name)
                default_module.symlink_to(good)
            # Explicit selections override every compiled default.
            run("sequence", good, executable=built_loader)
            run("failure", "none", contains="disabled", executable=built_loader)
    print("Build defaults, configuration switches, and runtime overrides passed.")

    device = tmp / "device"
    compile_to(device, TEST / "device.cpp", SOURCE / "devctrl_io.cpp", SOURCE / "devctrl_gpio.cpp",
               flags=[*(["-DHSP64"] if ctypes.sizeof(ctypes.c_void_p) == 8 else []),
                      "-DHSPLINUX", "-Wno-write-strings", "-Wno-unused-parameter",
                      "-Wl,--wrap=open", "-Wl,--wrap=ioctl"])
    fixture = tmp / "device-data"
    fixture.write_bytes(b"\x2a\x01")
    subprocess.run([str(device), str(fixture)],
                   env={**environment, "OPENHSP_GPIO_PROVIDER": str(good)}, check=True)
    print("Latest device diagnostics, success clearing, and legacy status codes passed.")

    for name, flag, message in [
        ("incomplete", "INCOMPLETE", "incomplete interface"),
        ("init_failure", "FAIL_INIT", "Permission denied"),
    ]:
        module = tmp / f"{name}.so"
        compile_to(module, TEST / "provider.cpp", shared=True, flags=[f"-D{flag}"])
        run("failure", module, contains=message)
    assert log.read_text().endswith("init\nbye\n"), "Failed initialization was not cleaned up"

    # Test either installed libgpiod headers or an explicitly supplied release.
    if args.gpiod_api:
        api = args.gpiod_api
        flags = ["-I", str(args.gpiod_include)] if args.gpiod_include else []
    else:
        version = subprocess.run(["pkg-config", "--modversion", "libgpiod"], capture_output=True, text=True)
        api = version.stdout.strip().split(".")[0]
        flags = shlex.split(subprocess.check_output(["pkg-config", "--cflags", "libgpiod"], text=True)) if version.returncode == 0 else []
    if api in ("1", "2"):
        module = tmp / "gpiod-test.so"
        compile_to(module, SOURCE / "devctrl_gpio_gpiod.cpp", TEST / "gpiod.cpp", shared=True,
                   flags=[*flags, f"-DHSP_GPIOD_API={api}"])
        environment["OPENHSP_GPIO_CHIP"] = "/dev/gpio-test"
        run("sequence", module)
        run("provider_range", module)
        print(f"libgpiod {api}.x direction changes and request cleanup passed.")

    # Real sysfs code against temporary files, including read/write errors.
    sysfs = tmp / "sysfs"
    sysfs.mkdir()
    (sysfs / "export").write_text("")
    port = sysfs / "gpio5"
    port.mkdir()
    (port / "direction").write_text("in\n")
    (port / "value").write_text("1\n")
    module = tmp / "sysfs-test.so"
    compile_to(module, SOURCE / "devctrl_gpio_sysfs.cpp", shared=True,
               flags=[f'-DHSP_GPIO_SYSFS_ROOT="{sysfs}"'])
    lib = ctypes.CDLL(str(module), use_errno=True)
    assert lib.hsp3_gpio_init() == 0
    value = ctypes.c_int()
    assert lib.hsp3_gpio_dir(5, ctypes.byref(value)) == 0 and value.value == 1
    assert lib.hsp3_gpio_in(5, ctypes.byref(value)) == 0 and value.value == 1
    assert lib.hsp3_gpio_out(5, 1) == 0
    assert (port / "direction").read_bytes() == b"high"
    assert lib.hsp3_gpio_out(-1, 0) < 0
    (port / "value").write_text("")
    assert lib.hsp3_gpio_in(5, ctypes.byref(value)) < 0

    # sysfs global numbers need not fit the gpiod provider's 0..31 offsets.
    high_port = sysfs / "gpio529"
    high_port.mkdir()
    (high_port / "direction").write_text("in\n")
    (high_port / "value").write_text("1\n")
    assert lib.hsp3_gpio_out(529, 1) == 0
    assert (high_port / "direction").read_bytes() == b"high"
    assert lib.hsp3_gpio_in(529, ctypes.byref(value)) == 0 and value.value == 1
    run("global_port", module)

    # Mimic the kernel creating a newly exported GPIO directory, and verify
    # cleanup unexports only the global number owned by this provider.
    (sysfs / "unexport").write_text("")
    assert lib.hsp3_gpio_out(530, 1) < 0  # ordinary files do not create gpio530
    assert (sysfs / "export").read_text() == "530"
    (sysfs / "gpio530").mkdir()
    (sysfs / "gpio530/direction").write_text("in\n")
    assert lib.hsp3_gpio_out(530, 1) == 0
    lib.hsp3_gpio_bye()
    assert (sysfs / "unexport").read_text() == "530"
    (sysfs / "unexport").write_text("")
    lib.hsp3_gpio_bye()
    assert (sysfs / "unexport").read_text() == ""

print("GPIO lazy loading, selection, failures, cleanup, and sysfs checks passed.")
