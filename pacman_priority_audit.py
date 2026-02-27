#!/usr/bin/env python3
"""
Audit global packages across npm/pnpm/bun/pip/uv and map them to pacman.

Priority policy:
pacman > uv/bun > npm/pnpm/pip
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import importlib.metadata as metadata
import re
import shutil
import site


PRIORITY_TEXT = "pacman > uv/bun > npm/pnpm/pip"
NPM_PROTECTED_PACKAGES = {"npm", "pnpm", "corepack", "node-gyp"}


def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def normalize_name(name: str) -> str:
    normalized = name.strip().lower()
    if normalized.startswith("@") and "/" in normalized:
        normalized = normalized.split("/", 1)[1]
    return normalized.replace("_", "-").replace(".", "-")


def split_scoped_name(name: str) -> tuple[str | None, str | None]:
    if name.startswith("@") and "/" in name:
        scope, pkg = name[1:].split("/", 1)
        return scope, pkg
    return None, None


def scan_node_modules(root: Path) -> list[str]:
    if not root.exists() or not root.is_dir():
        return []

    names: set[str] = set()
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.startswith("@"):
            for scoped in entry.iterdir():
                if scoped.is_dir():
                    names.add(f"{entry.name}/{scoped.name}")
            continue
        names.add(entry.name)
    return sorted(names)


def collect_npm_packages() -> list[str]:
    rc, out, _ = run_cmd(["npm", "ls", "-g", "--depth=0", "--json"])
    if rc != 0 and not out:
        return []
    try:
        data = json.loads(out) if out else {}
    except json.JSONDecodeError:
        return []
    deps = data.get("dependencies", {})
    if isinstance(deps, dict):
        return sorted(deps.keys())
    return []


def collect_pnpm_packages() -> list[str]:
    rc, out, _ = run_cmd(["pnpm", "root", "-g"])
    if rc != 0 or not out:
        return []
    root = Path(out.splitlines()[-1].strip())
    return scan_node_modules(root)


def collect_bun_packages() -> list[str]:
    global_dir = Path.home() / ".bun" / "install" / "global"
    names: set[str] = set()

    pkg_json = global_dir / "package.json"
    if pkg_json.exists():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
        for key in ("dependencies", "devDependencies", "optionalDependencies"):
            deps = data.get(key, {})
            if isinstance(deps, dict):
                names.update(deps.keys())

    node_modules = global_dir / "node_modules"
    names.update(scan_node_modules(node_modules))

    return sorted(names)


def collect_pip_packages(not_required_only: bool = True) -> list[str]:
    cmd = ["pip", "list", "--format=json"]
    if not_required_only:
        cmd.insert(2, "--not-required")

    rc, out, _ = run_cmd(cmd)
    if rc != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    names = [item.get("name") for item in data if isinstance(item, dict) and item.get("name")]
    return sorted(set(names))


def collect_uv_tools() -> list[str]:
    rc, out, _ = run_cmd(["uv", "tool", "list"])
    if rc != 0 or not out:
        return []

    tools: set[str] = set()
    for raw in out.splitlines():
        line = raw.strip()
        if not line or line.startswith("-"):
            continue
        tools.add(line.split()[0])
    return sorted(tools)


def collect_uv_pip_packages() -> list[str]:
    rc, out, _ = run_cmd(["uv", "pip", "list", "--format", "json"])
    if rc != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    names = [item.get("name") for item in data if isinstance(item, dict) and item.get("name")]
    return sorted(set(names))


def pacman_candidates(pkg: str, manager: str) -> list[str]:
    normalized = normalize_name(pkg)
    candidates: list[str] = []

    if manager in {"npm", "pnpm", "bun"}:
        scope, scoped_pkg = split_scoped_name(pkg)
        if scope and scoped_pkg:
            scope_n = normalize_name(scope)
            pkg_n = normalize_name(scoped_pkg)
            candidates.extend(
                [
                    f"nodejs-{pkg_n}",
                    f"nodejs-{scope_n}-{pkg_n}",
                    pkg_n,
                ]
            )
        else:
            candidates.extend([f"nodejs-{normalized}", normalized])
    elif manager in {"pip", "uv"}:
        candidates.extend([f"python-{normalized}", normalized])
    else:
        candidates.append(normalized)

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return deduped


def canonical_name(pkg: str, manager: str) -> str:
    if manager in {"npm", "pnpm", "bun"} and pkg.startswith("@") and "/" in pkg:
        _, scoped_pkg = pkg[1:].split("/", 1)
        return normalize_name(scoped_pkg)
    return normalize_name(pkg)


def parse_pacman_qo_owner(stdout_text: str) -> str | None:
    # Example: "/path is owned by package 1.2.3-1"
    marker = " is owned by "
    if marker not in stdout_text:
        return None
    tail = stdout_text.split(marker, 1)[1].strip()
    if not tail:
        return None
    return tail.split()[0]


def pacman_owner_for_path(path: str) -> tuple[str | None, str]:
    rc, out, err = run_cmd(["pacman", "-Qo", path])
    raw = out if out else err
    if rc != 0:
        return None, raw
    return parse_pacman_qo_owner(raw), raw


def package_key(name: str) -> str:
    return normalize_name(name)


def metadata_name_key(entry_name: str) -> str:
    base = entry_name
    for suffix in (".dist-info", ".egg-info"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    # Strip version suffix from wheel metadata folder, e.g. "markdown-3.10.1"
    base = re.split(r"-(?=\d)", base, maxsplit=1)[0]
    return normalize_name(base)


def system_site_packages() -> list[Path]:
    paths: list[Path] = []
    for raw in site.getsitepackages():
        p = Path(raw)
        if p.exists() and p.is_dir():
            paths.append(p)
    return paths


def orphaned_metadata_dirs(package_name: str, preferred_pacman_pkg: str | None = None) -> list[Path]:
    key = package_key(package_name)
    results: list[Path] = []
    for sp in system_site_packages():
        for entry in sp.iterdir():
            if not entry.is_dir():
                continue
            if not (entry.name.endswith(".dist-info") or entry.name.endswith(".egg-info")):
                continue
            if metadata_name_key(entry.name) != key:
                continue
            owner_pkg, _ = pacman_owner_for_path(str(entry))
            if owner_pkg is None:
                results.append(entry)
                continue
            if preferred_pacman_pkg and owner_pkg != preferred_pacman_pkg:
                results.append(entry)
    return results


def load_pacman_available() -> set[str]:
    rc, out, _ = run_cmd(["pacman", "-Slq"])
    if rc != 0:
        return set()
    return set(line.strip() for line in out.splitlines() if line.strip())


def load_pacman_installed() -> set[str]:
    rc, out, _ = run_cmd(["pacman", "-Qq"])
    if rc != 0:
        return set()
    return set(line.strip() for line in out.splitlines() if line.strip())


def npm_package_path(package_name: str) -> Path | None:
    rc, out, _ = run_cmd(["npm", "root", "-g"])
    if rc != 0 or not out:
        return None
    root = Path(out.splitlines()[-1].strip())
    pkg_path = root / package_name
    if pkg_path.exists():
        return pkg_path
    return None


def pip_dist_path(package_name: str) -> str | None:
    try:
        dist = metadata.distribution(package_name)
        return str(dist._path)
    except Exception:
        return None


def choose_pacman_match(
    candidates: list[str], pacman_available: set[str], pacman_installed: set[str]
) -> tuple[str | None, list[str], bool]:
    available_matches = [candidate for candidate in candidates if candidate in pacman_available]
    if not available_matches:
        return None, [], False

    installed_matches = [candidate for candidate in available_matches if candidate in pacman_installed]
    if installed_matches:
        return installed_matches[0], available_matches, True

    return available_matches[0], available_matches, False


def make_report(not_required_only: bool = True) -> dict[str, Any]:
    npm_packages = collect_npm_packages()
    pnpm_packages = collect_pnpm_packages()
    bun_packages = collect_bun_packages()
    pip_packages = collect_pip_packages(not_required_only=not_required_only)
    uv_packages = sorted(set(collect_uv_tools() + collect_uv_pip_packages()))

    manager_packages: dict[str, list[str]] = {
        "npm": npm_packages,
        "pnpm": pnpm_packages,
        "bun": bun_packages,
        "pip": pip_packages,
        "uv": uv_packages,
    }

    pacman_available = load_pacman_available()
    pacman_installed = load_pacman_installed()

    records: list[dict[str, Any]] = []
    manageable_by_manager: dict[str, list[dict[str, Any]]] = {manager: [] for manager in manager_packages}

    for manager, packages in manager_packages.items():
        for pkg in packages:
            candidates = pacman_candidates(pkg, manager)
            pacman_pkg, available_matches, pacman_is_installed = choose_pacman_match(
                candidates, pacman_available, pacman_installed
            )

            owner_path = None
            owner_pacman_pkg = None
            owner_raw = None
            pacman_owns_path = None

            if pacman_pkg and pacman_is_installed:
                if manager in {"npm", "pnpm"}:
                    pkg_path = npm_package_path(pkg)
                    if pkg_path:
                        owner_path = str(pkg_path)
                        owner_pacman_pkg, owner_raw = pacman_owner_for_path(owner_path)
                elif manager == "bun":
                    bun_pkg_path = Path.home() / ".bun" / "install" / "global" / "node_modules" / pkg
                    if bun_pkg_path.exists():
                        owner_path = str(bun_pkg_path)
                        owner_pacman_pkg, owner_raw = pacman_owner_for_path(owner_path)
                elif manager in {"pip", "uv"}:
                    dist_path = pip_dist_path(pkg)
                    if dist_path:
                        owner_path = dist_path
                        owner_pacman_pkg, owner_raw = pacman_owner_for_path(owner_path)

                if owner_pacman_pkg is not None:
                    pacman_owns_path = owner_pacman_pkg == pacman_pkg
                elif owner_path is not None:
                    pacman_owns_path = False

            record = {
                "manager": manager,
                "package": pkg,
                "canonical": canonical_name(pkg, manager),
                "pacman_candidates": candidates,
                "pacman_available_matches": available_matches,
                "pacman_match": pacman_pkg,
                "pacman_match_installed": pacman_is_installed,
                "owner_path": owner_path,
                "owner_pacman_package": owner_pacman_pkg,
                "owner_raw": owner_raw,
                "pacman_owns_path": pacman_owns_path,
            }
            records.append(record)
            if pacman_pkg:
                manageable_by_manager[manager].append(record)

    bun_conflicts_installed = [
        record
        for record in manageable_by_manager["bun"]
        if record.get("pacman_match_installed")
    ]
    bun_conflicts_available_not_installed = [
        record
        for record in manageable_by_manager["bun"]
        if not record.get("pacman_match_installed")
    ]

    npm_cleanup_candidates = [
        record
        for record in manageable_by_manager["npm"]
        if record.get("pacman_match_installed")
        and record.get("pacman_owns_path") is False
        and record.get("canonical") not in NPM_PROTECTED_PACKAGES
    ]
    pip_cleanup_candidates = [
        record
        for record in manageable_by_manager["pip"]
        if record.get("pacman_match_installed") and record.get("pacman_owns_path") is False
    ]
    uv_cleanup_candidates = [
        record
        for record in manageable_by_manager["uv"]
        if record.get("pacman_match_installed") and record.get("pacman_owns_path") is False
    ]

    counts = {
        manager: {
            "total_packages": len(packages),
            "pacman_manageable": len(manageable_by_manager[manager]),
        }
        for manager, packages in manager_packages.items()
    }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "priority": PRIORITY_TEXT,
        "collection_scope": "pip --not-required" if not_required_only else "pip --all",
        "counts": counts,
        "manager_packages": manager_packages,
        "manageable_by_manager": manageable_by_manager,
        "bun_conflicts_installed": bun_conflicts_installed,
        "bun_conflicts_available_not_installed": bun_conflicts_available_not_installed,
        "npm_cleanup_candidates": npm_cleanup_candidates,
        "pip_cleanup_candidates": pip_cleanup_candidates,
        "uv_cleanup_candidates": uv_cleanup_candidates,
        "records": records,
    }


def print_report(report: dict[str, Any]) -> None:
    print(f"Priority policy: {report['priority']}")
    print(f"Collection scope: {report['collection_scope']}")
    print("")
    print("Package counts:")
    for manager in ("npm", "pnpm", "bun", "pip", "uv"):
        entry = report["counts"].get(manager, {})
        print(
            f"  - {manager}: total={entry.get('total_packages', 0)}, "
            f"pacman-manageable={entry.get('pacman_manageable', 0)}"
        )

    print("")
    print("Pacman-manageable packages by manager:")
    for manager in ("npm", "pnpm", "bun", "pip", "uv"):
        items = report["manageable_by_manager"].get(manager, [])
        print(f"  - {manager}: {len(items)}")
        for item in items:
            state = "installed" if item.get("pacman_match_installed") else "available"
            print(f"    * {item['package']} -> {item['pacman_match']} ({state})")

    print("")
    installed_conflicts = report["bun_conflicts_installed"]
    missing_conflicts = report["bun_conflicts_available_not_installed"]
    print(f"Bun conflicts with pacman (already installed in pacman): {len(installed_conflicts)}")
    for item in installed_conflicts:
        print(f"  * {item['package']} -> {item['pacman_match']}")
    print(f"Bun conflicts with pacman (available but not installed): {len(missing_conflicts)}")
    for item in missing_conflicts:
        print(f"  * {item['package']} -> {item['pacman_match']}")

    print("")
    print(f"Safe npm cleanup candidates: {len(report['npm_cleanup_candidates'])}")
    for item in report["npm_cleanup_candidates"]:
        print(f"  * {item['package']} -> {item['pacman_match']}")
    print(f"Safe pip cleanup candidates: {len(report['pip_cleanup_candidates'])}")
    for item in report["pip_cleanup_candidates"]:
        print(f"  * {item['package']} -> {item['pacman_match']}")
    print(f"Safe uv cleanup candidates: {len(report['uv_cleanup_candidates'])}")
    for item in report["uv_cleanup_candidates"]:
        print(f"  * {item['package']} -> {item['pacman_match']}")


def apply_bun_cleanup(report: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in report["bun_conflicts_installed"]:
        pkg = item["package"]
        rc, out, err = run_cmd(["bun", "remove", "-g", pkg])
        results.append(
            {
                "package": pkg,
                "pacman_package": item["pacman_match"],
                "command": ["bun", "remove", "-g", pkg],
                "returncode": rc,
                "stdout": out,
                "stderr": err,
            }
        )
    return results


def apply_npm_cleanup(report: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in report["npm_cleanup_candidates"]:
        pkg = item["package"]
        rc, out, err = run_cmd(["npm", "uninstall", "-g", pkg])
        results.append(
            {
                "package": pkg,
                "pacman_package": item["pacman_match"],
                "command": ["npm", "uninstall", "-g", pkg],
                "returncode": rc,
                "stdout": out,
                "stderr": err,
            }
        )
    return results


def apply_uv_cleanup(report: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in report["uv_cleanup_candidates"]:
        pkg = item["package"]
        rc, out, err = run_cmd(["uv", "tool", "uninstall", pkg])
        results.append(
            {
                "package": pkg,
                "pacman_package": item["pacman_match"],
                "command": ["uv", "tool", "uninstall", pkg],
                "returncode": rc,
                "stdout": out,
                "stderr": err,
            }
        )
    return results


def apply_pip_cleanup(report: dict[str, Any]) -> dict[str, Any]:
    targets = report["pip_cleanup_candidates"]
    if not targets:
        return {"targets": [], "pacman_pre": None, "pip_uninstall": None, "pacman_post": None}

    per_target: list[dict[str, Any]] = []
    overall_ok = True
    pacman_touched: set[str] = set()

    for item in targets:
        pkg = item["package"]
        pacman_pkg = item["pacman_match"]
        target_result: dict[str, Any] = {"package": pkg, "pacman_package": pacman_pkg}

        if not pacman_pkg:
            target_result["status"] = "skipped-no-pacman-match"
            per_target.append(target_result)
            continue

        pacman_touched.add(pacman_pkg)
        pre_rc, pre_out, pre_err = run_cmd(["pacman", "-S", "--noconfirm", pacman_pkg])
        target_result["pacman_pre"] = {
            "command": ["pacman", "-S", "--noconfirm", pacman_pkg],
            "returncode": pre_rc,
            "stdout": pre_out,
            "stderr": pre_err,
        }
        if pre_rc != 0:
            overall_ok = False

        pip_rc, pip_out, pip_err = run_cmd(
            ["pip", "uninstall", "-y", "--break-system-packages", pkg]
        )
        target_result["pip_uninstall"] = {
            "command": ["pip", "uninstall", "-y", "--break-system-packages", pkg],
            "returncode": pip_rc,
            "stdout": pip_out,
            "stderr": pip_err,
        }

        manual_removed: list[str] = []
        pip_manual_cleanup = None
        if pip_rc != 0 and "uninstall-no-record-file" in pip_err:
            orphaned = orphaned_metadata_dirs(pkg, preferred_pacman_pkg=pacman_pkg)
            for path in orphaned:
                shutil.rmtree(path, ignore_errors=True)
                manual_removed.append(str(path))
            pip_manual_cleanup = {
                "triggered": True,
                "removed_paths": manual_removed,
            }
            # Consider this recoverable when we removed at least one orphaned metadata directory.
            if manual_removed:
                pip_rc = 0
        if pip_manual_cleanup:
            target_result["manual_metadata_cleanup"] = pip_manual_cleanup

        post_rc, post_out, post_err = run_cmd(["pacman", "-S", "--noconfirm", pacman_pkg])
        target_result["pacman_post"] = {
            "command": ["pacman", "-S", "--noconfirm", pacman_pkg],
            "returncode": post_rc,
            "stdout": post_out,
            "stderr": post_err,
        }
        if post_rc != 0:
            overall_ok = False

        # Final per-package status.
        if pip_rc == 0 and pre_rc == 0 and post_rc == 0:
            target_result["status"] = "ok"
        elif pip_rc == 0:
            target_result["status"] = "partial-pacman-issues"
            overall_ok = False
        else:
            target_result["status"] = "pip-cleanup-failed"
            overall_ok = False

        per_target.append(target_result)

    final_repair = None
    if pacman_touched:
        pkgs = sorted(pacman_touched)
        fin_rc, fin_out, fin_err = run_cmd(["pacman", "-S", "--noconfirm"] + pkgs)
        final_repair = {
            "command": ["pacman", "-S", "--noconfirm"] + pkgs,
            "returncode": fin_rc,
            "stdout": fin_out,
            "stderr": fin_err,
        }
        if fin_rc != 0:
            overall_ok = False

    return {
        "targets": targets,
        "per_target": per_target,
        "final_repair": final_repair,
        "overall_status": "ok" if overall_ok else "has_failures",
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit npm/pnpm/bun/pip/uv packages and prefer pacman where possible."
    )
    parser.add_argument(
        "--pip-all",
        action="store_true",
        help="Use `pip list --format=json` instead of `pip list --not-required --format=json`.",
    )
    parser.add_argument(
        "--apply-bun-cleanup",
        action="store_true",
        help="Remove bun global packages only when matching pacman packages are already installed.",
    )
    parser.add_argument(
        "--apply-npm-cleanup",
        action="store_true",
        help="Remove npm global packages when pacman owns the preferred package and npm path is not pacman-owned.",
    )
    parser.add_argument(
        "--apply-uv-cleanup",
        action="store_true",
        help="Remove uv tools when equivalent pacman package is installed and uv package path is not pacman-owned.",
    )
    parser.add_argument(
        "--apply-pip-cleanup",
        action="store_true",
        help=(
            "For pip packages shadowing an installed pacman package, run pacman install, pip uninstall, "
            "then pacman install again."
        ),
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        help="Write full report JSON to this file.",
    )
    args = parser.parse_args()

    report = make_report(not_required_only=not args.pip_all)
    cleanup_results: list[dict[str, Any]] = []
    npm_cleanup_results: list[dict[str, Any]] = []
    uv_cleanup_results: list[dict[str, Any]] = []
    pip_cleanup_result: dict[str, Any] | None = None
    if args.apply_bun_cleanup:
        cleanup_results = apply_bun_cleanup(report)
        report["bun_cleanup_results"] = cleanup_results
    if args.apply_npm_cleanup:
        npm_cleanup_results = apply_npm_cleanup(report)
        report["npm_cleanup_results"] = npm_cleanup_results
    if args.apply_uv_cleanup:
        uv_cleanup_results = apply_uv_cleanup(report)
        report["uv_cleanup_results"] = uv_cleanup_results
    if args.apply_pip_cleanup:
        pip_cleanup_result = apply_pip_cleanup(report)
        report["pip_cleanup_result"] = pip_cleanup_result

    print_report(report)

    if args.apply_bun_cleanup:
        print("")
        print("Bun cleanup results:")
        if not cleanup_results:
            print("  - Nothing to remove.")
        else:
            for item in cleanup_results:
                status = "ok" if item["returncode"] == 0 else f"failed(rc={item['returncode']})"
                print(f"  - {item['package']}: {status}")

    if args.apply_npm_cleanup:
        print("")
        print("Npm cleanup results:")
        if not npm_cleanup_results:
            print("  - Nothing to remove.")
        else:
            for item in npm_cleanup_results:
                status = "ok" if item["returncode"] == 0 else f"failed(rc={item['returncode']})"
                print(f"  - {item['package']}: {status}")

    if args.apply_uv_cleanup:
        print("")
        print("Uv cleanup results:")
        if not uv_cleanup_results:
            print("  - Nothing to remove.")
        else:
            for item in uv_cleanup_results:
                status = "ok" if item["returncode"] == 0 else f"failed(rc={item['returncode']})"
                print(f"  - {item['package']}: {status}")

    if args.apply_pip_cleanup:
        print("")
        print("Pip cleanup result:")
        if not pip_cleanup_result or not pip_cleanup_result.get("targets"):
            print("  - Nothing to remove.")
        else:
            print(f"  - overall: {pip_cleanup_result.get('overall_status')}")
            for item in pip_cleanup_result.get("per_target", []):
                print(f"  - {item['package']}: {item.get('status')}")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("")
        print(f"JSON report written to: {args.json_out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
