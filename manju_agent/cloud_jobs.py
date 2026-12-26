"""Bailian dispatch and recovery. Only the initial claim can reach submit()."""
from __future__ import annotations

import time
from pathlib import Path

from PIL import Image

from .bailian import BailianClient, dispute_fields, failure_detail
from .generation import Generation
from .media import Media, artifact
from .models import MediaSettings
from .production_cost import IMAGE, VIDEO, finish_round, resume_round, valid_cloud_id
from .util import AgentError, UnknownSubmission, WorkspaceLock, digest, read_json, write_json


def check_binding(job, project_id, provider):
    payload = job["payload"]
    spec = getattr(provider, "spec", None)
    if (job["project_id"] != project_id or job["kind"] not in IMAGE | VIDEO
            or payload.get("provider") != "aliyun" or digest(payload) != job["input_hash"]
            or not payload.get("service") or payload["service"] != getattr(provider, "service", None)
            or (isinstance(spec, Generation) and payload.get("generation_spec") != spec.model_dump())
            or payload.get("simulated", False) is not getattr(provider, "simulated", False)):
        raise AgentError("百炼任务与当前项目、服务或模拟模式不一致，未查询或提交。")
    task_id = job["prompt_id"]
    saved_id = (job["result"] or {}).get("task_id")
    if (task_id and not valid_cloud_id(task_id)) or (saved_id and saved_id != task_id):
        raise UnknownSubmission("原百炼任务编号缺失或不匹配，请核对原任务。")


def query_original(provider, job):
    task_id = job["prompt_id"]
    try:
        if isinstance(provider, BailianClient):
            prior = dispute_fields((job["result"] or {}).get("disputed"))
            result = provider.query(task_id, include_disputed=True, prior_disputes=prior)
        else:
            result = provider.query(task_id)
    except Exception as exc:
        # A rejected GET says nothing about whether the original job succeeded.
        detail = failure_detail(exc.problem["evidence"]) if isinstance(exc, AgentError) else ""
        raise UnknownSubmission(f"暂时无法查询原百炼任务{detail}，保留原编号。") from None
    if (not isinstance(result, dict) or result.get("task_id") != task_id
            or result.get("state") not in ("queued", "running", "succeeded", "failed")):
        raise UnknownSubmission("原百炼任务查不到、已过期或回执不匹配，未重新提交。")
    return result


def _private_path(store, job):
    return store.path.parent / ".cloud-receipts" / (job["job_id"] + ".json")


def image_receipt(store, job):
    """A synchronous image has no task ID to query. Its URL never enters the job log."""
    expected = (job["result"] or {}).get("receipt_hash")
    if not expected or job["kind"] not in IMAGE or job["prompt_id"]:
        return None
    try:
        data = read_json(_private_path(store, job))
        if (digest(data) == expected and data["job_id"] == job["job_id"]
                and data["attempt"] == job["attempts"] and data["input_hash"] == job["input_hash"]
                and data["receipt"]["state"] == "succeeded" and isinstance(data["receipt"]["url"], str)
                and data["receipt"]["url"].startswith("https://")):
            return data["receipt"]
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return None


def record_receipt(store, job, receipt):
    """Save confirmed units before download. Never infer billed time from a local clip."""
    previous_result = job["result"] or {}
    if receipt.get("disputed"):
        result = {"task_id": job["prompt_id"], "disputed": receipt["disputed"],
                  "served_model": receipt.get("served_model", previous_result.get("served_model")),
                  "pending_review": previous_result.get("pending_review")}
        store.update(job["job_id"], "unknown", result=result)
        return result
    unit = "outputs" if job["kind"] in IMAGE else "billed_seconds"
    previous = previous_result.get("cloud_usage", {})
    result = {"cloud_usage": {"confirmed": True, unit: previous.get(unit, receipt.get(unit))}}
    if job["prompt_id"]:
        result["task_id"] = job["prompt_id"]
        served = receipt.get("served_model", previous_result.get("served_model"))
        if served:
            result["served_model"] = served
    else:
        request_id = receipt.get("request_id")
        if valid_cloud_id(request_id):
            result["request_id"] = request_id
        data = {"job_id": job["job_id"], "attempt": job["attempts"], "input_hash": job["input_hash"],
                "receipt": {"state": "succeeded", "request_id": result.get("request_id"),
                            "outputs": receipt.get("outputs"), "url": receipt.get("url")}}
        result["receipt_hash"] = digest(data)
    store.update(job["job_id"], "validating", result=result)
    if not job["prompt_id"]:
        path = _private_path(store, job)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(path, data)
    return store.get(job["job_id"])["result"]


class CloudJobs:
    def __init__(self, store, provider, project_id, *, image_yuan_per_output=None,
                 video_yuan_per_second=None, run_id=None, media=None, timeout=900,
                 poll_interval=15, image_postprocess=None, stop_check=None):
        self.store, self.provider, self.project_id = store, provider, project_id
        self.media, self.image_postprocess = media, image_postprocess
        self.timeout, self.poll_interval, self.stop_check = timeout, poll_interval, stop_check
        self._rates = {"image_yuan_per_output": image_yuan_per_output,
                       "video_yuan_per_second": video_yuan_per_second}
        self.run_id = resume_round(store, project_id, run_id, **self._rates)
        self._finished = False

    def resume_round(self, **rates):
        if self._finished:
            self._rates.update(rates)
            self.run_id = resume_round(self.store, self.project_id, **self._rates)
            self._finished = False
        return self.run_id

    def finish_round(self):
        finish_round(self.store, self.project_id, self.run_id)
        self._finished = True

    def execute(self, jid, directory, request, *, repair=False):
        directory = Path(directory)
        # Serialise downloads too. SQLite's conditional claim guards the POST across
        # processes even when callers supply different output directories.
        with WorkspaceLock(directory / "cloud.lock"):
            job = self.store.get(jid)
            check_binding(job, self.project_id, self.provider)
            if self.store.reusable(jid, invalidate=False):
                return job["result"]
            if job["state"] == "failed":
                raise AgentError("原百炼任务已失败，请检查原因后明确重做。", category="external_service")
            first = not job["attempts"] and not job["prompt_id"] and job["state"] == "planned"
            if first:
                body = request() if callable(request) else request
                if not body:
                    raise AgentError("云端任务缺少提交参数。")
                spec = job["payload"].get("generation_spec")
                if spec:
                    model = "image_model" if job["kind"] in IMAGE else "video_model"
                    if body.get("model") != spec[model]:
                        raise AgentError("生成模型与原任务不符，未提交。")
                # Encoding frames can take time. Recheck before claiming the POST.
                if self.stop_check:
                    self.stop_check()
                self.store.begin(jid, cloud_run=self.run_id, repair=repair)
                # A contended SQLite claim can itself outlast the pause request.
                # This is the last point where we know submit() has never run.
                if self.stop_check:
                    try:
                        self.stop_check()
                    except AgentError as exc:
                        if exc.problem["code"] == "director_stopped":
                            self.store.revert_unsubmitted(jid, "planned", 0, cloud_run=self.run_id)
                        raise
            else:
                self.store.require_dependencies(jid)
            try:
                receipt = None
                if first:
                    receipt = self._submit(jid, body)
                    job = self.store.get(jid)
                if job["prompt_id"]:
                    receipt = self._poll(job, receipt)
                elif not receipt:
                    receipt = image_receipt(self.store, job)
                if not receipt or receipt.get("state") != "succeeded":
                    raise UnknownSubmission("百炼受理情况不明或缺少原回执，未重新提交。")
                return self._receive(job, receipt, directory)
            except UnknownSubmission as exc:
                self.store.update(jid, "unknown", error=str(exc))
                raise

    def _submit(self, jid, body):
        try:
            receipt = self.provider.submit(body)
        except UnknownSubmission:
            raise UnknownSubmission("百炼提交后未收到明确回执，请先核对。") from None
        except AgentError as exc:
            self._fail(jid, exc.problem["evidence"])
        except Exception:
            raise UnknownSubmission("百炼提交中断，未重新提交。") from None
        if not isinstance(receipt, dict):
            raise UnknownSubmission("百炼提交回执不完整，请先核对。")
        task_id = receipt.get("task_id")
        if task_id:
            if not valid_cloud_id(task_id):
                raise UnknownSubmission("百炼任务编号无效，未重新提交。")
            self.store.update(jid, "queued", prompt_id=task_id, result={"task_id": task_id})
        if receipt.get("state") == "failed":
            self._fail(jid, receipt)
        if receipt.get("state") == "succeeded" and receipt.get("disputed"):
            current = self.store.get(jid)
            if current["kind"] in VIDEO:
                record_receipt(self.store, current, receipt)
        if not task_id and self.store.get(jid)["kind"] in VIDEO:
            raise UnknownSubmission("百炼视频未返回任务编号，未重新提交。")
        return receipt

    def _fail(self, jid, receipt):
        message = f"百炼明确拒绝请求或返回生成失败{failure_detail(receipt)}，请核对原任务。"
        self.store.update(jid, "failed", error=message)
        raise AgentError(message, code="external_execution_failed", category="external_service") from None

    def _poll(self, job, receipt):
        deadline = time.monotonic() + self.timeout
        state = job["state"]
        while not receipt or receipt.get("state") != "succeeded":
            if self.stop_check:
                self.stop_check()
            receipt = query_original(self.provider, job)
            if receipt["state"] == "failed":
                self._fail(job["job_id"], receipt)
            if receipt["state"] == "succeeded":
                if job["kind"] in VIDEO and receipt.get("disputed"):
                    record_receipt(self.store, job, receipt)
                break
            if receipt["state"] != state:
                state = receipt["state"]
                self.store.update(job["job_id"], state)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UnknownSubmission("百炼任务仍在排队或生成中，继续制作将按原编号查询。")
            # Check local cancellation without increasing the provider query rate.
            delay = min(remaining, self.poll_interval)
            while self.stop_check and delay > 1:
                time.sleep(1)
                self.stop_check()
                delay -= 1
            time.sleep(delay)
        return receipt

    def _receive(self, job, receipt, directory):
        jid = job["job_id"]
        video = job["kind"] in VIDEO
        disputed = video and receipt.get("disputed")
        try:
            summary = record_receipt(self.store, job, receipt)
            if disputed:
                pending = directory / "pending-review.mp4"
                if not pending.is_file() or artifact(pending) != summary["pending_review"]:
                    saved = self._save(directory, self.provider.download(receipt["url"]), video, pending)
                    self.store.update(jid, "unknown", result={**summary, "pending_review": saved["files"][0]})
            else:
                result = self._save(directory, self.provider.download(receipt["url"]), video)
        except Exception:
            raise UnknownSubmission("百炼回片下载或解码失败，请按原回执补取，未重新提交。") from None
        if disputed:
            raise UnknownSubmission(f"百炼已生成视频，回执中的{disputed}与项目不符。"
                                    "原片已保存为 pending-review.mp4，暂未采用，费用待核。请核对原任务。")
        if video and result["duration"] + 2 / self.media.settings.fps < job["payload"].get("duration", 0):
            message = "原视频时长不足，不能完整覆盖本镜对白和动作。"
            self.store.update(jid, "failed", error=message)
            raise AgentError(message, code="video_too_short", category="generation_content")
        if not video and self.image_postprocess:
            result = self.image_postprocess(job, result, directory)
        summary.pop("receipt_hash", None)
        result.update(summary)
        self.store.update(jid, "succeeded", result=result)
        if not job["prompt_id"]:
            _private_path(self.store, job).unlink(missing_ok=True)
        return result

    def _save(self, directory, content, video, path=None):
        partial = directory / "output.part"
        result = {}
        try:
            partial.write_bytes(content)
            if video:
                if content[4:8] != b"ftyp":
                    raise ValueError("回片不是 MP4")
                self.media = self.media or Media(MediaSettings())
                info = self.media.probe_video(partial)
                if not info.get("decoded"):
                    self.media.run(["-v", "error", "-xerror", "-i", partial, "-map", "0:v:0",
                                    "-an", "-f", "null", "-"])
                if not info["duration"] > 0:
                    raise ValueError("视频时长无效")
                result["duration"] = info["duration"]
                suffix = ".mp4"
            else:
                with Image.open(partial, formats=("PNG", "JPEG", "WEBP")) as image:
                    image.load()
                    suffix = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[image.format]
            path = path or directory / ("output" + suffix)
            partial.replace(path)
            return {**result, "path": str(path.resolve()), "files": [artifact(path)]}
        finally:
            partial.unlink(missing_ok=True)
