from dataclasses import dataclass

import gitlab

from app.config import get_settings


@dataclass
class FailedJobInfo:
    job_id: int
    name: str
    stage: str
    trace: str


@dataclass
class PipelineInfo:
    id: int
    status: str  # GitLab statuses: created, waiting_for_resource, preparing,
                 # pending, running, success, failed, canceled, skipped, manual, scheduled


class GitLabClient:
    def __init__(self, token: str) -> None:
        settings = get_settings()
        self._gl = gitlab.Gitlab(settings.gitlab_url, private_token=token)

    def get_pipeline_failed_jobs(self, project_id: int, pipeline_id: int) -> list[FailedJobInfo]:
        project = self._gl.projects.get(project_id)
        pipeline = project.pipelines.get(pipeline_id)
        jobs = pipeline.jobs.list(all=True, scope=["failed"])
        result: list[FailedJobInfo] = []
        for j in jobs:
            full_job = project.jobs.get(j.id, lazy=False)
            trace = full_job.trace().decode("utf-8", errors="replace")
            result.append(
                FailedJobInfo(job_id=j.id, name=j.name, stage=j.stage, trace=trace)
            )
        return result

    def get_branch_head_sha(self, project_id: int, branch: str) -> str:
        project = self._gl.projects.get(project_id)
        return project.branches.get(branch).commit["id"]

    def get_pipeline_status(self, project_id: int, pipeline_id: int) -> str:
        project = self._gl.projects.get(project_id)
        return project.pipelines.get(pipeline_id).status

    def get_latest_pipeline_for_sha(
        self, project_id: int, sha: str
    ) -> PipelineInfo | None:
        """Return the most recent pipeline created for this commit, if any."""
        project = self._gl.projects.get(project_id)
        pipelines = project.pipelines.list(sha=sha, order_by="id", sort="desc", per_page=1)
        if not pipelines:
            return None
        p = pipelines[0]
        return PipelineInfo(id=p.id, status=p.status)

    def get_repo_clone_url(self, project_id: int, token: str) -> str:
        project = self._gl.projects.get(project_id)
        # Use HTTP clone with oauth2 token: https://oauth2:<token>@gitlab.com/<path>.git
        http_url = project.http_url_to_repo  # e.g. https://gitlab.com/group/repo.git
        return http_url.replace("https://", f"https://oauth2:{token}@")
