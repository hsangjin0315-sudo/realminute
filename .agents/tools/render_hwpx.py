"""Unified profile-based HWPX renderer."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Union

# The desktop's embedded Python adds no script folder to sys.path, ignores PYTHONUTF8 and ships in the install folder.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8")

from hwpx_render.executor import apply_profile_plan_to_root
from hwpx_render.package_io import embed_plan_images, render_runtime_first
from hwpx_render.photo_grid import PHOTO_HEADING, append_photo_grid, check_photo_grid
from hwpx_render.planner import build_profile_render_plan
from hwpx_render.prototype_profile import load_profile
from hwpx_render.template_inventory import build_template_inventory
from hwpx_render.validators import verify_output
from render_hwpx_plan import BlockingIssue, RenderPlan, parse_markdown_blocks
from update_hwpx_preview_text import refresh_preview


def _shorten(text: str, limit: int = 700) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _blocked_plan_message(plan: RenderPlan) -> str:
    lines = ["render plan blocked; HWPX was not generated"]
    for issue in plan.blocking_issues:
        lines.append(f"- {issue.problem}: {_shorten(issue.details)}")
        for action in issue.suggested_user_actions:
            lines.append(f"  action: {action}")
    lines.append("--- render plan JSON ---")
    lines.append(plan.to_json())
    return "\n".join(lines)


def _normalize_section(value: str | None) -> str:
    if not value:
        return "Contents/section0.xml"
    text = str(value).strip()
    if text.startswith("Contents/"):
        return text
    if text.startswith("section"):
        return f"Contents/{text}" if text.endswith(".xml") else f"Contents/{text}.xml"
    return f"Contents/section{text}.xml"


def render_file(
    master: Path,
    template: Path,
    output: Path | None,
    *,
    profile: Path,
    plan_out: Path | None = None,
    plan_only: bool = False,
    verify: bool = False,
    section: str = "Contents/section0.xml",
    photos: list[Path] | None = None,
) -> Union[Path, RenderPlan]:
    if output is None and not plan_only:
        raise ValueError("output is required unless plan_only is used")
    try:
        text = master.read_text(encoding="utf-8")
        if photos:
            text = text.rstrip() + f"\n\n## {PHOTO_HEADING}\n"
        blocks = parse_markdown_blocks(text)
    except ValueError as exc:
        plan = RenderPlan(
            status="blocked",
            title=None,
            subtitle=None,
            steps=[],
            blocking_issues=[
                BlockingIssue(
                    severity="fatal",
                    source=str(master),
                    problem="markdown_table_metadata_invalid",
                    details=str(exc),
                    suggested_user_actions=["correct the :::hwpx-table block"],
                )
            ],
        )
        if plan_out:
            plan_out.write_text(plan.to_json() + "\n", encoding="utf-8")
        if plan_only:
            return plan
        raise RuntimeError(_blocked_plan_message(plan)) from exc
    template_profile = load_profile(profile)
    inventory = build_template_inventory(template, section)
    plan = build_profile_render_plan(blocks, inventory, template_profile)

    if plan_out:
        plan_out.write_text(plan.to_json() + "\n", encoding="utf-8")
    if plan.status == "blocked":
        raise RuntimeError(_blocked_plan_message(plan))
    if plan_only:
        return plan

    resolved = template_profile.resolve(inventory)

    def transform(root):
        apply_profile_plan_to_root(root, blocks, plan, resolved)

    render_runtime_first(template, output, transform, section)

    embed_plan_images(output, master, plan, section)

    if verify:
        problems = verify_output(template, output, blocks=blocks, plan=plan, section=section)
        if problems:
            raise RuntimeError("HWPX verification failed:\n- " + "\n- ".join(problems))
    if photos:
        try:
            count = append_photo_grid(output, photos, section)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"HWPX photo grid failed: {exc}") from exc
        refresh_preview(output)
        if verify:
            problems = check_photo_grid(output, count, section)
            if problems:
                raise RuntimeError("HWPX photo grid verification failed:\n- " + "\n- ".join(problems))
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("master", help="Input Markdown file.")
    parser.add_argument("--template", required=True, help="Template HWPX path.")
    parser.add_argument("--profile", required=True, help="Template profile JSON path.")
    parser.add_argument("--output", help="Output HWPX path.")
    parser.add_argument("--plan-out", help="Write render plan JSON.")
    parser.add_argument("--plan-only", action="store_true", help="Build the plan but do not render.")
    parser.add_argument("--verify", action="store_true", help="Run structural verification after rendering.")
    parser.add_argument("--photo", action="append", default=[], help="Photo to append as a 2x2 grid page (repeatable, in order).")
    parser.add_argument("--section", default="Contents/section0.xml", help="Target body section (e.g. 3, section3, Contents/section3.xml). Default section0.")
    args = parser.parse_args(argv)

    template = Path(args.template)
    profile = Path(args.profile)
    section = _normalize_section(args.section)
    if not args.output and not args.plan_only:
        parser.error("--output is required unless --plan-only is used")

    try:
        result = render_file(
            Path(args.master),
            template,
            Path(args.output) if args.output else None,
            profile=profile,
            plan_out=Path(args.plan_out) if args.plan_out else None,
            plan_only=args.plan_only,
            verify=args.verify,
            section=section,
            photos=[Path(p) for p in args.photo] or None,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.plan_only:
        print(result.to_json())
        if result.status == "blocked":
            return 2
    else:
        print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
