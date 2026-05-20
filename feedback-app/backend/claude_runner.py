"""Claude Code CLI integration for automated code fixes.

Constructs structured prompts from finance team feedback and invokes
`claude -p` to make targeted changes to compare_calls.py (both local
and Lambda copies).
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .models import FeedbackItem, FeedbackSubmission

KG_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..")
)

TARGET_FILES = [
    "compare_calls.py",
    "research-content/compare_calls.py",
]

# Firms typically have these suffixes
_FIRM_SUFFIXES = {
    "bank", "securities", "capital", "markets", "research", "partners",
    "advisors", "group", "financial", "investment", "asset", "management",
}


def _looks_like_firm(name: Optional[str]) -> bool:
    if not name:
        return False
    words = set(name.lower().split())
    return bool(words & _FIRM_SUFFIXES)


def build_prompt(feedback: FeedbackSubmission, report_dir: Optional[str] = None) -> str:
    """Build a Claude prompt from structured feedback items."""
    parts = [
        "You are fixing the compare_calls.py report-generation codebase.",
        "There are TWO copies that must BOTH be updated identically:",
        f"1. {TARGET_FILES[0]} (local version)",
        f"2. {TARGET_FILES[1]} (Lambda version)",
        "",
        "CRITICAL: Every change must be applied to BOTH files.",
        "After making changes, verify both files have the same fix by reading the relevant sections.",
        "",
        "Here is the feedback from the finance team:",
        "",
    ]

    for i, item in enumerate(feedback.items, 1):
        parts.append(f"--- Feedback Item {i} ({item.category}) ---")

        if item.company:
            parts.append(f"Company: {item.company}")

        if item.category == "name_corruption":
            if item.corrupted_value and item.correct_value:
                target_dict = "KNOWN_FIRMS" if _looks_like_firm(item.correct_value) else "KNOWN_ANALYSTS"
                parts.append(
                    f"Add to {target_dict} dictionary in both files:"
                )
                parts.append(
                    f'  "{item.corrupted_value.lower()}": "{item.correct_value}",'
                )
                parts.append(
                    "Place it near similar entries. Add a comment noting the company/context."
                )
            if item.description:
                parts.append(f"Additional context: {item.description}")

        elif item.category == "period_label":
            parts.append(
                "Fix period label handling. The issue is in _validate_period_labels "
                "and/or the PERIOD REFERENCE blocks in generate_report/generate_point4/generate_point6."
            )
            parts.append(f"Issue: {item.description}")

        elif item.category == "missing_table":
            parts.append(
                "A required comparison table is missing from the output. "
                "Fix the prompt template (_P3_GROUP3 or _P4_GROUP3) to ensure "
                "the LLM generates a proper markdown pipe table."
            )
            parts.append(f"Issue: {item.description}")

        elif item.category == "quote_integrity":
            parts.append(
                "Fix quote integrity handling in _verify_quotes or _call_llm."
            )
            parts.append(f"Issue: {item.description}")

        else:
            parts.append(f"Issue: {item.description}")

        parts.append("")

    parts.append(
        "After making all changes, read the modified sections of BOTH files "
        "to confirm they match."
    )

    return "\n".join(parts)


def build_audit_prompt(report_dir: str) -> str:
    """Build a prompt for auto-auditing reports against the codebase."""
    return (
        f"Audit the financial analysis report files in {report_dir}/ "
        "against the current compare_calls.py codebase.\n\n"
        "Check for:\n"
        "1. Analyst or firm names in the reports that are corrupted "
        "(misspelled, garbled by STT) and NOT yet in KNOWN_ANALYSTS or KNOWN_FIRMS\n"
        "2. Period labels (Q_ FY____) that look incorrect — "
        "self-comparisons, wrong fiscal year for the company's FY calendar\n"
        "3. Missing comparison tables (sections that should have pipe tables "
        "but have prose instead)\n"
        "4. Quote integrity issues — quotes attributed to wrong person, "
        "fabricated-sounding quotes\n"
        "5. Name inconsistencies — same person spelled two different ways "
        "within a report\n\n"
        "For each issue found, output a JSON object with these fields:\n"
        '  category: "name_corruption" | "period_label" | "missing_table" | '
        '"quote_integrity" | "other"\n'
        "  description: what's wrong\n"
        "  company: which company report\n"
        "  corrupted_value: the bad text (for name issues)\n"
        "  correct_value: what it should be (if you can determine it)\n\n"
        "Output ONLY a JSON array of issue objects, no other text."
    )


def check_git_clean() -> Tuple[bool, str]:
    """Check if the target files have uncommitted changes."""
    result = subprocess.run(
        ["git", "status", "--porcelain", "--"] + TARGET_FILES,
        cwd=KG_DIR,
        capture_output=True,
        text=True,
    )
    dirty = result.stdout.strip()
    if dirty:
        return False, f"Target files have uncommitted changes:\n{dirty}"
    return True, "Clean"


def get_diff() -> str:
    """Get the git diff for target files."""
    result = subprocess.run(
        ["git", "diff", "--"] + TARGET_FILES,
        cwd=KG_DIR,
        capture_output=True,
        text=True,
    )
    return result.stdout


def run_claude_fix(feedback: FeedbackSubmission) -> Dict:
    """Invoke Claude Code CLI to apply fixes based on feedback.

    Returns a dict with job_id, claude_output, diff, and status.
    """
    job_id = uuid.uuid4().hex[:8]
    prompt = build_prompt(feedback)

    try:
        result = subprocess.run(
            [
                "claude",
                "-p", prompt,
                "--allowedTools", "Edit,Read,Grep,Glob",
            ],
            cwd=KG_DIR,
            capture_output=True,
            text=True,
            timeout=300,
        )

        diff = get_diff()

        return {
            "job_id": job_id,
            "claude_output": result.stdout,
            "diff": diff,
            "status": "completed" if result.returncode == 0 and diff else "failed",
            "error": result.stderr if result.returncode != 0 else None,
        }

    except subprocess.TimeoutExpired:
        return {
            "job_id": job_id,
            "claude_output": None,
            "diff": None,
            "status": "failed",
            "error": "Claude timed out after 5 minutes",
        }
    except FileNotFoundError:
        return {
            "job_id": job_id,
            "claude_output": None,
            "diff": None,
            "status": "failed",
            "error": "Claude CLI not found. Ensure 'claude' is in PATH.",
        }


def run_claude_audit(report_dir: str) -> List[Dict]:
    """Invoke Claude Code CLI to auto-audit reports.

    Returns a list of detected issues as dicts.
    """
    prompt = build_audit_prompt(report_dir)

    try:
        result = subprocess.run(
            [
                "claude",
                "-p", prompt,
                "--allowedTools", "Read,Grep,Glob",
            ],
            cwd=KG_DIR,
            capture_output=True,
            text=True,
            timeout=300,
        )

        output = result.stdout.strip()
        # Try to extract JSON array from the output
        start = output.find("[")
        end = output.rfind("]") + 1
        if start >= 0 and end > start:
            return json.loads(output[start:end])
        return []

    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
        return []


def approve_changes(job_id: str, message: Optional[str] = None) -> Tuple[bool, str]:
    """Commit the current changes to git."""
    commit_msg = message or f"fix: feedback-{job_id} — finance team corrections"

    add_result = subprocess.run(
        ["git", "add", "--"] + TARGET_FILES,
        cwd=KG_DIR,
        capture_output=True,
        text=True,
    )
    if add_result.returncode != 0:
        return False, f"git add failed: {add_result.stderr}"

    commit_result = subprocess.run(
        ["git", "commit", "-m", commit_msg],
        cwd=KG_DIR,
        capture_output=True,
        text=True,
    )
    if commit_result.returncode != 0:
        return False, f"git commit failed: {commit_result.stderr}"

    return True, commit_result.stdout


def reject_changes() -> Tuple[bool, str]:
    """Discard uncommitted changes to target files."""
    result = subprocess.run(
        ["git", "checkout", "--"] + TARGET_FILES,
        cwd=KG_DIR,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False, f"git checkout failed: {result.stderr}"
    return True, "Changes discarded"
