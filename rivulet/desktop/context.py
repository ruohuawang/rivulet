"""Context selected for the standalone desktop conversation."""
from pathlib import Path

from rivulet.knowledge import context_for
from rivulet.paths import resolve_workspace_dir
from rivulet.project_context import project_instructions
from rivulet.skill_loader import skill_context


def desktop_skill_roots(project_directory=None, workspace=None):
    workspace = Path(workspace) if workspace else resolve_workspace_dir()
    roots = [workspace / "skills", workspace / "skill"]
    if project_directory:
        roots.insert(0, Path(project_directory) / ".rivulet" / "skills")
    return tuple(roots)


def desktop_context(task, project_directory=None, workspace=None):
    parts = []
    if project_directory:
        instructions = project_instructions(project_directory)
        if instructions:
            parts.append(instructions)
    records = context_for(task, workspace)
    if records:
        parts.append("本地记录参考资料：\n" + records)
    skills = skill_context(task, roots=desktop_skill_roots(project_directory, workspace),
                           workspace=workspace)
    if skills:
        parts.append(skills)
    return "\n\n".join(parts)
